from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from argparse import Namespace
from contextlib import redirect_stdout
from datetime import datetime
import hashlib
import inspect
from io import StringIO
import json
import math
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from analysis_tools.model_v2 import calibration_data as calibration_data_module
from analysis_tools.model_v2 import evaluate as evaluate_module
from analysis_tools.model_v2 import live_pipeline
from analysis_tools.model_v2 import report as report_module
from analysis_tools.model_v2 import simulation as simulation_module
from analysis_tools.model_v2.calibration_acceptance import (
    COMPONENTS,
    canonical_json_hash,
    compile_repeated_error_replay,
    load_repeated_error_replay_root,
    normalize_live_game_artifact,
)
from analysis_tools.model_v2.cli import _project_slate
from analysis_tools.model_v2.evaluate import (
    _evaluator_revision,
    evaluate_repeated_error_replay_roots,
)
from analysis_tools.model_v2.first_five_calibration import (
    calibration_builder_revision as first_five_calibration_builder_revision,
)
from analysis_tools.model_v2.handoff_residual import (
    calibration_builder_revision as handoff_calibration_builder_revision,
)
from analysis_tools.model_v2.live_pipeline import (
    _canonical_bytes,
    _write_immutable,
    project_live_slate,
)
from analysis_tools.model_v2.identities import IdentityError
from analysis_tools.model_v2.live_input import LiveInputError
from analysis_tools.model_v2.live_priors import LivePriorError
from analysis_tools.model_v2.market import canonical_json_hash as threshold_hash
from analysis_tools.model_v2.live_report import (
    render_live_game_report,
    render_live_slate_report,
    write_live_reports,
)
from analysis_tools.model_v2.run_conversion_support import (
    calibration_builder_revision as run_conversion_calibration_builder_revision,
)
from analysis_tools.model_v2.v1_shadow import ShadowValidationError
from tests.model_v2.live_test_support import (
    bundle as baseball_evidence,
    fitted_artifact,
    game,
)


_HANDOFF_BUILDER_REVISION = handoff_calibration_builder_revision(
    require_clean=False
)
_FIRST_FIVE_BUILDER_REVISION = first_five_calibration_builder_revision(
    require_clean=False
)
_RUN_CONVERSION_BUILDER_REVISION = (
    run_conversion_calibration_builder_revision(require_clean=False)
)


def _json_bytes(value):
    return (
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            default=lambda item: item.isoformat()
            if isinstance(item, datetime)
            else TypeError(type(item).__name__),
        ).encode("utf-8")
        + b"\n"
    )


def _sha256(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _placeholder_expected_lineage():
    return {
        "artifact_sha256": {
            "first_five": None,
            "handoff": None,
            "run_conversion": None,
        },
        "source_sha256": ["sha256:" + "1" * 64],
        "official_result_sha256": [],
        "config_sha256": "sha256:" + "2" * 64,
        "baseline_sha256": "sha256:" + "3" * 64,
        "cohort_sha256": "sha256:" + "4" * 64,
        "compiler_commit": "5" * 40,
        "simulator_commit": "6" * 40,
        "model_revision": "kbo-v2-fit-v1",
        "evaluator_schema_version": "calibration-acceptance.v1",
        "implementation_revision": "7" * 40,
    }


def _cycle_window(traffic, damage, plate_appearances):
    return {
        "traffic": {"rate": traffic, "opportunities": plate_appearances},
        "damage": {"rate": damage, "opportunities": plate_appearances},
    }


def _short_window_cycle(
    team_id,
    *,
    confirm_30day=True,
    confirm_opponent=True,
):
    return {
        "team_id": team_id,
        "overall": {
            "season": _cycle_window(0.350, 0.420, 900),
            "windows": {
                "30day": _cycle_window(
                    0.320 if confirm_30day else 0.370,
                    0.390 if confirm_30day else 0.450,
                    120,
                ),
                "7day": _cycle_window(0.290, 0.350, 48),
                "3day": _cycle_window(0.270, 0.330, 24),
            },
        },
        "opposing_hand": {
            "season": _cycle_window(0.340, 0.410, 420),
            "windows": {
                "30day": _cycle_window(
                    0.300 if confirm_opponent else 0.360,
                    0.370 if confirm_opponent else 0.430,
                    38,
                ),
            },
        },
    }


def _named_contracts(value, fragment, path="$"):
    found = {}
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}"
            if fragment in key:
                found[child] = deepcopy(item)
            found.update(_named_contracts(item, fragment, child))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.update(
                _named_contracts(item, fragment, f"{path}[{index}]")
            )
    return found


def _install_short_window_source_cycles(fixture):
    for source in fixture.manifest["sources"]:
        if source["kind"] != "baseball_evidence":
            continue
        path = fixture.repository_root / source["path"]
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["away"]["batting_cycle"] = _short_window_cycle("AWAY")
        encoded = _json_bytes(payload)
        path.write_bytes(encoded)
        source["sha256"] = _sha256(encoded)
    fixture.write_manifest()


def _seal_payload(value):
    payload = deepcopy(value)
    payload.pop("sha256", None)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    value["sha256"] = _sha256(encoded)
    return value


def _first_five_artifact():
    return _seal_payload(
        {
            "schema_version": "first-five-calibration.v1",
            "created_at": "2026-07-20T12:00:00+09:00",
            "training_start": "2024-03-01",
            "training_end": "2025-12-31",
            "source_sha256": ["sha256:" + "1" * 64],
            "eligible_games": 100,
            "global_first_five_share": 0.52,
            "bootstrap_standard_error": 0.01,
            "calibration_confidence": 0.90,
            "minimum_calibration_confidence": 0.60,
            "park_adjustments": {},
            "starter_entry_band_adjustments": {},
            "shrinkage_strength": 8.0,
            "share_min": 0.40,
            "share_max": 0.65,
            "implementation_revision": _FIRST_FIVE_BUILDER_REVISION,
        }
    )


def _handoff_artifact():
    parameters = {
        "residual_mean_delta_runs": 0.10,
        "residual_sigma_delta": 0.05,
        "residual_upper_tail_probability": 0.10,
        "residual_cluster_increment_runs": 0.20,
    }
    return _seal_payload(
        {
            "schema_version": "bullpen-handoff-residual.v1",
            "created_at": "2026-07-20T12:00:00+09:00",
            "training_start": "2024-03-01",
            "training_end": "2025-12-31",
            "source_sha256": ["sha256:" + "2" * 64],
            "eligible_rows": 24,
            "forward_fold_count": 3,
            "target_definition": (
                "official_bridge_runs_minus_existing_bridge_mean_same_exposure"
            ),
            "training_residual_mean_runs": 0.10,
            "parameter_scale": "per_unit_handoff_exposure",
            "feature_names": [],
            "shrinkage_strength": 8.0,
            "tail_quantile": 0.80,
            **parameters,
            "fitted_bounds": {
                "residual_mean_delta_runs": {"lower": -0.5, "upper": 0.5},
                "residual_sigma_delta": {"lower": 0.0, "upper": 0.10},
                "residual_upper_tail_probability": {
                    "lower": 0.0,
                    "upper": 0.2,
                },
                "residual_cluster_increment_runs": {
                    "lower": 0.0,
                    "upper": 0.5,
                },
            },
            "implementation_revision": _HANDOFF_BUILDER_REVISION,
            "seed": 20260714,
        }
    )


def _run_conversion_artifact():
    components = (
        "traffic_lift",
        "damage_lift",
        "conversion_lift",
        "top_six_extra_base_hit_density",
        "top_six_adjacency",
        "ground_ball_double_play_exposure",
        "runner_advancement",
    )
    return _seal_payload({
        "schema_version": "run-conversion-support.v1",
        "created_at": "2026-07-20T12:00:00+09:00",
        "training_start": "2024-03-01",
        "training_end": "2025-12-31",
        "source_sha256": ["sha256:" + "3" * 64],
        "eligible_rows": 90,
        "forward_fold_count": 3,
        "target_definition": "realized_run_conversion_above_pregame_baseline",
        "feature_names": list(components),
        "component_weights": {
            "traffic_lift": 0.28,
            "damage_lift": 0.18,
            "conversion_lift": 0.20,
            "top_six_extra_base_hit_density": 0.14,
            "top_six_adjacency": 0.10,
            "ground_ball_double_play_exposure": -0.10,
            "runner_advancement": 0.0,
        },
        "confidence_weights": {
            **{
                name: (0.0 if name == "runner_advancement" else 0.10)
                for name in components
            },
            "visual_coverage": 0.20,
            "effective_plate_appearances": 0.20,
        },
        "opportunity_scales": {
            **{name: 100.0 for name in components},
            "top_six_adjacency": 5.0,
            "visual_coverage": 7.0,
            "effective_plate_appearances": 100.0,
        },
        "activation_threshold": 0.01,
        "support_threshold": -0.25,
        "minimum_confidence": 0.45,
        "implementation_revision": _RUN_CONVERSION_BUILDER_REVISION,
        "seed": 20260714,
    })


def _install_replay_frozen_root(fixture):
    context = _json_bytes({
        "schema_version": "game-context.v1",
        "game_id": "20260721-AWAY-HOME-01",
        "away_team_id": "AWAY",
        "home_team_id": "HOME",
        "game_date": "2026-07-21",
        "captured_at": "2026-07-21T17:10:00+09:00",
        "context": {
            "venue_id": "SEOUL",
            "roof_state": "open",
            "scheduled_first_pitch": "2026-07-21T18:30:00+09:00",
        },
    })
    context_path = fixture.repository_root / "sources" / "context.json"
    context_path.write_bytes(context)
    fixture.manifest["sources"].append(fixture._source_row(
        "context",
        "game_context",
        "sources/context.json",
        context,
        "2026-07-21T17:10:00+09:00",
        "20260721-AWAY-HOME-01",
    ))
    final_path = fixture.repository_root / "sources" / "final.json"
    final_payload = json.loads(final_path.read_text())
    for game_row in final_payload["games"]:
        game_row["referenced_source_ids"].append("context")
    final_bytes = _json_bytes(final_payload)
    final_path.write_bytes(final_bytes)
    next(
        row for row in fixture.manifest["sources"] if row["source_id"] == "final"
    )["sha256"] = _sha256(final_bytes)
    fixture.write_manifest()
    frozen_root = fixture.repository_root / "data" / "pregame"
    manifest_path = (
        frozen_root / "2026-07-21" / "final" / "v2-input" / "manifest.json"
    )
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_bytes(fixture.manifest_path.read_bytes())
    return frozen_root


def _write_component_artifacts(fixture):
    values = {
        "first_five": _first_five_artifact(),
        "handoff": _handoff_artifact(),
        "run_conversion": _run_conversion_artifact(),
    }
    paths = {}
    for name, value in values.items():
        path = fixture.root / f"{name}.json"
        path.write_bytes(_json_bytes(value))
        paths[name] = path
    return values, paths


def _reseal_replay_root(root, mutate):
    row_path = root / "rows.jsonl"
    manifest_path = root / "manifest.json"
    rows = [json.loads(line) for line in row_path.read_text().splitlines() if line]
    manifest = json.loads(manifest_path.read_text())
    mutate(rows, manifest)
    for row in rows:
        row["sha256"] = canonical_json_hash({
            key: value for key, value in row.items() if key != "sha256"
        })
    rows.sort(key=lambda row: (row["game_date"], row["game_id"]))
    rows_bytes = b"".join(_json_bytes(row) for row in rows)
    manifest["eligible_n"] = len(rows)
    manifest["excluded_n"] = len(manifest["exclusions"])
    manifest["candidate_n"] = manifest["eligible_n"] + manifest["excluded_n"]
    manifest["snapshot_identity_sha256"] = canonical_json_hash({
        "identities": [row["identity"] for row in rows]
    })
    manifest["rows_file_sha256"] = _sha256(rows_bytes)
    manifest["rows"] = [
        {
            **entry,
            "sha256": row["sha256"],
            "score_array_sha256": row["score_array_sha256"],
            "late_draws_sha256": row["late_draws_sha256"],
            "product_ids": sorted(
                product["product_id"] for product in row["market_products"]
            ),
        }
        for entry, row in zip(manifest["rows"], rows)
    ]
    manifest["sha256"] = canonical_json_hash({
        key: value for key, value in manifest.items() if key != "sha256"
    })
    row_path.write_bytes(rows_bytes)
    manifest_path.write_bytes(_json_bytes(manifest))


def _acceptance_feature_lineage(game_date, authoritative_sources):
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
        families[name] = {
            "material": material,
            "input_sha256": canonical_json_hash(material),
            "fields": _acceptance_leaf_paths(material),
            "sources": [
                {
                    **source,
                    "evidence_class": "immutable_pregame",
                }
                for source in authoritative_sources
                if source["source_kind"] in source_kinds
            ],
        }
    lineage = {
        "schema_version": "calibration-feature-lineage.v1",
        "families": families,
        "sha256": None,
    }
    lineage["sha256"] = canonical_json_hash({
        key: value for key, value in lineage.items() if key != "sha256"
    })
    return lineage


def _acceptance_leaf_paths(value, prefix=""):
    if isinstance(value, dict):
        return [
            path
            for key in sorted(value)
            for path in _acceptance_leaf_paths(
                value[key], f"{prefix}.{key}" if prefix else key
            )
        ]
    return [prefix]


def _write_handoff_frozen_root(repository_root):
    pregame_root = repository_root / "data" / "pregame"
    snapshots = {}
    for game_date in ("2026-03-01", "2026-07-01"):
        manifest_root = pregame_root / game_date / "final" / "v2-input"
        manifest_root.mkdir(parents=True)
        manifest_sources = []
        authoritative_sources = []
        for source_id, source_kind in (
            ("opaque-final", "final_snapshot"),
            ("opaque-baseball", "baseball_evidence"),
            ("opaque-visual", "visual_response"),
            ("opaque-context", "game_context"),
            ("opaque-market", "market_thresholds"),
        ):
            relative = (
                f"acceptance-frozen-sources/{game_date}/{source_id}.json"
            )
            payload = _json_bytes({
                "source_id": source_id,
                "source_kind": source_kind,
                "game_date": game_date,
            })
            target = repository_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            source_hash = _sha256(payload)
            as_of = f"{game_date}T12:00:00+09:00"
            manifest_sources.append({
                "source_id": source_id,
                "kind": source_kind,
                "path": relative,
                "sha256": source_hash,
                "captured_at": as_of,
            })
            authoritative_sources.append({
                "source_id": source_id,
                "source_kind": source_kind,
                "source_sha256": source_hash,
                "as_of": as_of,
            })
        manifest = {
            "schema_version": "live-source-manifest.v1",
            "game_date": game_date,
            "generated_at": f"{game_date}T17:00:00+09:00",
            "phase": "FINAL",
            "final_snapshot_source_id": "opaque-final",
            "fitted_contract": {
                "feature_schema_hash": "sha256:" + "5" * 64,
                "parameter_hash": "sha256:" + "6" * 64,
                "fitted_artifact_hash": "sha256:" + "2" * 64,
            },
            "sources": manifest_sources,
        }
        manifest_bytes = _json_bytes(manifest)
        (manifest_root / "manifest.json").write_bytes(manifest_bytes)
        snapshots[game_date] = {
            "snapshot_sha256": _sha256(manifest_bytes),
            "authoritative_sources": sorted(
                authoritative_sources,
                key=lambda source: source["source_id"],
            ),
        }
    return pregame_root, snapshots


def _write_handoff_replay_root(
    root,
    *,
    variant,
    artifact,
    config_sha256,
    compiler_commit,
    simulator_commit,
    frozen_snapshots,
    baseline=None,
):
    fitted_sha256 = "sha256:" + "2" * 64
    model_revision = "kbo-v2-fit-v1"
    rows = []
    baseline_rows = {} if baseline is None else {
        row["game_id"]: row for row in baseline["rows"]
    }
    game_specs = [
        ("2026-03-01", index) for index in range(40)
    ] + [
        ("2026-07-01", index) for index in range(20)
    ]
    for ordinal, (game_date, index) in enumerate(game_specs):
        game_id = f"{game_date.replace('-', '')}-T{index % 5}-U{index % 5}-{index:03d}"
        scheduled = f"{game_date}T18:30:00+09:00"
        frozen_snapshot = frozen_snapshots[game_date]
        authoritative_sources = frozen_snapshot["authoritative_sources"]
        source_hashes = sorted({
            source["source_sha256"] for source in authoritative_sources
        })
        lineage = _acceptance_feature_lineage(
            game_date, authoritative_sources
        )
        identity = {
            "snapshot_sha256": frozen_snapshot["snapshot_sha256"],
            "source_sha256": source_hashes,
            "feature_lineage_sha256": lineage["sha256"],
            "source_reference_map_sha256": canonical_json_hash({
                "references": authoritative_sources
            }),
            "config_sha256": config_sha256,
            "fitted_sha256": fitted_sha256,
            "game_id": game_id,
            "game_date": game_date,
            "scheduled_first_pitch": scheduled,
            "home_team": f"T{index % 5}",
            "away_team": f"U{index % 5}",
            "model_revision": model_revision,
            "seed": 20260714,
        }
        teams = (f"T{index % 5}", f"U{index % 5}")
        handoff = [
            {
                "team_id": team,
                "expected_starter_outs": 14.0,
                "bridge_mean": 1.0 if variant == "baseline" else 0.0,
                "bridge_q90": 3.0 if variant == "baseline" else 1.0,
                "bridge_draw_count": 10000,
                "bridge_draws_sha256": canonical_json_hash({
                    "variant": variant, "game_id": game_id, "team": team
                }),
            }
            for team in teams
        ]
        row = {
            "schema_version": "calibration-replay-row.v1",
            "variant": variant,
            "active_components": [] if variant == "baseline" else ["handoff"],
            "game_id": game_id,
            "game_date": game_date,
            "scheduled_first_pitch": scheduled,
            "identity": identity,
            "source_sha256": source_hashes,
            "artifact_sha256": {
                "first_five": None,
                "handoff": None if variant == "baseline" else artifact["sha256"],
                "run_conversion": None,
            },
            "feature_lineage": lineage,
            "scores": {"first_five_total_mean": 4.0, "full_game_total_mean": 8.0},
            "score_array_sha256": "sha256:" + "3" * 64,
            "late_draws_sha256": "sha256:" + "4" * 64,
            "market_products": [{
                "product_id": "first_five_total",
                "selected_event": "over",
                "selected_probability": 0.6,
                "probabilities": {"over": 0.6, "under": 0.4, "push": 0.0},
                "line": 4.5,
                "response_active": False,
                "priority_eligible_without_conversion": True,
                "retained": True,
            }],
            "handoff": handoff,
            "provenance": {
                "compiler_commit": compiler_commit,
                "simulator_commit": simulator_commit,
                "model_revision": model_revision,
                "fitted_provenance": {
                    "feature_schema_hash": "sha256:" + "5" * 64,
                    "fitted_artifact_hash": fitted_sha256,
                    "model_version": model_revision,
                    "parameter_hash": "sha256:" + "6" * 64,
                    "pitcher_only_ratio_bounds_sample_size": "0",
                    "pitcher_only_ratio_bounds_status": "legacy_neutral",
                },
                "authoritative_source_references": authoritative_sources,
            },
            "paired_baseline_row_sha256": (
                None if variant == "baseline" else baseline_rows[game_id]["sha256"]
            ),
            "sha256": None,
        }
        row["sha256"] = canonical_json_hash({
            key: value for key, value in row.items() if key != "sha256"
        })
        rows.append(row)
    rows_bytes = b"".join(
        json.dumps(
            row, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8") + b"\n"
        for row in rows
    )
    components = [] if variant == "baseline" else ["handoff"]
    manifest = {
        "schema_version": "calibration-replay-manifest.v1",
        "variant": variant,
        "active_components": components,
        "created_at": "2026-07-21T17:00:00+09:00",
        "config_sha256": config_sha256,
        "fitted_sha256": fitted_sha256,
        "compiler_commit": compiler_commit,
        "simulator_commit": simulator_commit,
        "model_revision": model_revision,
        "seed": 20260714,
        "artifact_lineage": {
            "first_five": None,
            "handoff": (
                None if variant == "baseline" else {
                    "sha256": artifact["sha256"],
                    "implementation_revision": artifact["implementation_revision"],
                    "source_sha256": artifact["source_sha256"],
                }
            ),
            "run_conversion": None,
        },
        "paired_baseline_sha256": (
            None if baseline is None else baseline["manifest"]["sha256"]
        ),
        "snapshot_identity_sha256": canonical_json_hash({
            "identities": [
                row["identity"]
                for row in sorted(
                    rows, key=lambda item: (item["game_date"], item["game_id"])
                )
            ]
        }),
        "candidate_n": len(rows),
        "eligible_n": len(rows),
        "excluded_n": 0,
        "exclusions": [],
        "rows": [
            {
                "game_id": row["game_id"],
                "game_date": row["game_date"],
                "scheduled_first_pitch": row["scheduled_first_pitch"],
                "sha256": row["sha256"],
                "home_team": row["identity"]["home_team"],
                "away_team": row["identity"]["away_team"],
                "product_ids": ["first_five_total"],
                "late_draws_sha256": row["late_draws_sha256"],
                "score_array_sha256": row["score_array_sha256"],
            }
            for row in rows
        ],
        "rows_file_sha256": _sha256(rows_bytes),
        "sha256": None,
    }
    manifest["sha256"] = canonical_json_hash({
        key: value for key, value in manifest.items() if key != "sha256"
    })
    root.mkdir(parents=True)
    (root / "rows.jsonl").write_bytes(rows_bytes)
    (root / "manifest.json").write_bytes(_json_bytes(manifest))
    return {"manifest": manifest, "rows": rows}


def _write_handoff_official_root(root):
    for game_date, count in (("2026-03-01", 40), ("2026-07-01", 20)):
        games = []
        for index in range(count):
            teams = (f"T{index % 5}", f"U{index % 5}")
            games.append({
                "game_id": f"{game_date.replace('-', '')}-T{index % 5}-U{index % 5}-{index:03d}",
                "official_status": "FINAL",
                "home_team": teams[0],
                "away_team": teams[1],
                "final_score": {"home": 4, "away": 4},
                "first_five_score": {"home": 2, "away": 2},
                "handoff": [
                    {
                        "team_id": team,
                        "actual_starter_outs": 14,
                        "actual_bridge_runs": 2 if (2 * index + side) % 10 == 0 else 0,
                    }
                    for side, team in enumerate(teams)
                ],
            })
        payload = {
            "schema_version": "kbo-postgame-review.v1",
            "game_date": game_date,
            "audit_record_status": "FINAL",
            "repeated_error_candidates": [],
            "games": games,
        }
        directory = root / game_date
        directory.mkdir(parents=True)
        summary = json.dumps(
            payload, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        (directory / "summary.json").write_bytes(summary)
        (directory / "SHA256SUMS").write_text(
            f"{hashlib.sha256(summary).hexdigest()}  ./summary.json\n",
            encoding="ascii",
        )


def _generated_handoff_acceptance(fixture, handoff):
    root = fixture.repository_root / "acceptance-fixtures"
    frozen_pregame_root, frozen_snapshots = _write_handoff_frozen_root(
        fixture.repository_root
    )
    compiler_commit = live_pipeline._source_revision(Path(live_pipeline.__file__))
    simulator_commit = live_pipeline._source_revision(
        Path(live_pipeline.__file__).with_name("simulation.py")
    )
    config_sha256 = _sha256(fixture.config_path.read_bytes())
    baseline = _write_handoff_replay_root(
        root / "baseline",
        variant="baseline",
        artifact=handoff,
        config_sha256=config_sha256,
        compiler_commit=compiler_commit,
        simulator_commit=simulator_commit,
        frozen_snapshots=frozen_snapshots,
    )
    handoff_replay = _write_handoff_replay_root(
        root / "handoff",
        variant="handoff",
        artifact=handoff,
        config_sha256=config_sha256,
        compiler_commit=compiler_commit,
        simulator_commit=simulator_commit,
        frozen_snapshots=frozen_snapshots,
        baseline=baseline,
    )
    official = root / "official"
    _write_handoff_official_root(official)
    output = root / "acceptance.json"
    artifact_path = root / "handoff-artifact.json"
    artifact_path.write_bytes(_json_bytes(handoff))
    loaded_roots = {
        "first_five": None,
        "handoff": handoff_replay,
        "run_conversion": None,
        "combined": None,
    }
    with patch(
        "analysis_tools.model_v2.evaluate._independently_recompile_replay_roots",
        return_value=(
            baseline,
            loaded_roots,
            {"config_sha256": config_sha256},
        ),
    ):
        report = evaluate_repeated_error_replay_roots(
            config=fixture.config_path,
            fitted=fixture.fitted_path,
            baseline_root=root / "baseline",
            frozen_pregame_root=frozen_pregame_root,
            official_postgame_root=official,
            implementation_revision=_evaluator_revision(),
            candidate_roots={
                "first_five": None,
                "handoff": root / "handoff",
                "run_conversion": None,
                "combined": None,
            },
            active_artifacts={
                "first_five": None,
                "handoff": artifact_path,
                "run_conversion": None,
            },
            bootstrap_seed=20260714,
            bootstrap_resamples=2000,
            output=output,
        )
    expected = {
        "artifact_sha256": {
            "first_five": None,
            "handoff": handoff["sha256"],
            "run_conversion": None,
        },
        "source_sha256": sorted(
            {row["sha256"] for row in fixture.manifest["sources"]}
        ),
        "official_result_sha256": report["official_result_sha256"],
        "config_sha256": report["config_sha256"],
        "baseline_sha256": report["baseline_sha256"],
        "cohort_sha256": report["cohort_sha256"],
        "compiler_commit": report["compiler_commit"],
        "simulator_commit": report["simulator_commit"],
        "model_revision": report["model_revision"],
        "evaluator_schema_version": report["evaluator_schema_version"],
        "implementation_revision": report["implementation_revision"],
    }
    return output, expected, report


class _SlateFixture:
    def __init__(
        self,
        *,
        invalid_game=False,
        all_invalid=False,
        second_game=False,
        total=8.5,
        odds=None,
        with_thresholds=True,
        mode="prospective",
        with_shadow_start=False,
        with_v1_root=False,
        synthetic_evidence=False,
        nested_synthetic_marker_only=False,
        visual_nested_synthetic_marker_only=False,
    ):
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name).resolve()
        self.repository_root = self.root / "repository"
        self.repository_root.mkdir()
        self.output_root = self.root / "outputs"
        self.output_root.mkdir()
        self.report_root = self.root / "reports"
        self.report_root.mkdir()
        self.mode = mode
        self.thresholds = (
            {
                "full_game_total": total,
                "moneyline": deepcopy(odds or {"away": 1.95, "home": 1.85}),
            }
            if with_thresholds
            else None
        )

        artifact = fitted_artifact()
        self.fitted_path = self.repository_root / "fitted.json"
        fitted_bytes = _json_bytes(artifact)
        self.fitted_path.write_bytes(fitted_bytes)
        config_source = Path(__file__).resolve().parents[2] / "config" / "model_v2.yaml"
        self.config_path = self.repository_root / "model_v2.yaml"
        self.config_path.write_bytes(config_source.read_bytes())

        games = [game(unknown_hitter=all_invalid, total=total, odds=odds)]
        if invalid_game:
            bad = game(unknown_hitter=True, total=total, odds=odds)
            bad["game_id"] = "20260721-AWAY-HOME-02"
            games.append(bad)
        elif second_game:
            other = game(total=total, odds=odds)
            other["game_id"] = "20260721-AWAY-HOME-02"
            games.append(other)

        source_rows = []
        source_bytes = {}
        final_games = []
        captured_at = "2026-07-21T17:15:00+09:00"
        for index, snapshot in enumerate(games, 1):
            evidence = baseball_evidence()
            evidence_id = f"evidence-{index:02d}"
            market_id = f"market-{index:02d}"
            snapshot = deepcopy(snapshot)
            snapshot["away_starter"] = deepcopy(evidence["away"]["starter"]["identity"])
            snapshot["home_starter"] = deepcopy(evidence["home"]["starter"]["identity"])
            snapshot["referenced_source_ids"] = [evidence_id]

            evidence_payload = {
                "schema_version": "baseball-evidence.v1",
                "game_id": snapshot["game_id"],
                "away_team_id": snapshot["away_team_id"],
                "home_team_id": snapshot["home_team_id"],
                "away": deepcopy(evidence["away"]),
                "home": deepcopy(evidence["home"]),
            }
            if synthetic_evidence:
                evidence_payload.update(
                    {
                        "data_classification": "synthetic-minimum-v1",
                        "fixture_profile_contract": {
                            "name": "synthetic-minimum-v1",
                            "historical_player_rates": False,
                        },
                        "provenance": {
                            "data_classification": "synthetic-minimum-v1",
                            "original_source_hashes": {
                                "final_snapshot": "sha256:" + "1" * 64,
                                "visual_response": "sha256:" + "2" * 64,
                            },
                        },
                    }
                )
            if nested_synthetic_marker_only:
                evidence_payload["away"]["hitters"]["players"][0][
                    "fixture_profile"
                ] = "synthetic-minimum-v1"
            if visual_nested_synthetic_marker_only:
                visual_id = f"visual-{index:02d}"
                snapshot["referenced_source_ids"].append(visual_id)
                visual_payload = {
                    "schema_version": "visual-response.v1",
                    "game_id": snapshot["game_id"],
                    "away_team_id": snapshot["away_team_id"],
                    "home_team_id": snapshot["home_team_id"],
                    "away": evidence_payload["away"].pop("visual"),
                    "home": evidence_payload["home"].pop("visual"),
                }
                visual_payload["away"]["players"][0][
                    "fixture_profile"
                ] = "synthetic-minimum-v1"
                visual_path = f"sources/{visual_id}.json"
                source_bytes[visual_path] = _json_bytes(visual_payload)
                source_rows.append(
                    self._source_row(
                        visual_id,
                        "visual_response",
                        visual_path,
                        source_bytes[visual_path],
                        captured_at,
                        snapshot["game_id"],
                    )
                )

            evidence_path = f"sources/{evidence_id}.json"
            source_bytes[evidence_path] = _json_bytes(evidence_payload)
            source_rows.append(
                self._source_row(
                    evidence_id,
                    "baseball_evidence",
                    evidence_path,
                    source_bytes[evidence_path],
                    captured_at,
                    snapshot["game_id"],
                )
            )

            if with_thresholds:
                snapshot["referenced_source_ids"].append(market_id)
                market_payload = {
                    "schema_version": "market-thresholds.v1",
                    "game_id": snapshot["game_id"],
                    "thresholds": deepcopy(self.thresholds),
                }
                market_path = f"sources/{market_id}.json"
                source_bytes[market_path] = _json_bytes(market_payload)
                source_rows.append(
                    self._source_row(
                        market_id,
                        "market_thresholds",
                        market_path,
                        source_bytes[market_path],
                        captured_at,
                        snapshot["game_id"],
                    )
                )
            final_games.append(snapshot)

        final_payload = {
            "schema_version": "kbo-pregame-snapshot.v1",
            "games": final_games,
        }
        final_path = "sources/final.json"
        source_bytes[final_path] = _json_bytes(final_payload)
        source_rows.insert(
            0,
            self._source_row(
                "final",
                "final_snapshot",
                final_path,
                source_bytes[final_path],
                "2026-07-21T17:30:00+09:00",
                None,
            ),
        )
        for relative, encoded in source_bytes.items():
            target = self.repository_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)

        self.manifest_path = self.repository_root / "live-source-manifest.json"
        self.manifest = {
            "schema_version": "live-source-manifest.v1",
            "game_date": "2026-07-21",
            "generated_at": "2026-07-21T17:30:00+09:00",
            "phase": "FINAL",
            "final_snapshot_source_id": "final",
            "fitted_contract": {
                "feature_schema_hash": artifact["feature_schema_hash"],
                "parameter_hash": artifact["parameter_hash"],
                "fitted_artifact_hash": _sha256(fitted_bytes),
            },
            "sources": source_rows,
        }
        self.write_manifest()

        self.v1_root = None
        self.shadow_start_path = None
        if with_v1_root or with_shadow_start:
            self.v1_root = self.root / "v1"
            self.v1_root.mkdir()
        if with_shadow_start:
            shadow_root = self.root / "shadow"
            shadow_root.mkdir()
            self.shadow_start_path = shadow_root / "shadow-start.json"
            self.shadow_start_path.write_bytes(
                _json_bytes(
                    {
                        "schema_version": "shadow-start.v1",
                        "shadow_start": "2026-07-21T00:00:00+09:00",
                        "created_at": "2026-07-20T23:59:00+09:00",
                        "implementation_commit": "a" * 40,
                        "config_hash": _sha256(self.config_path.read_bytes()),
                        "feature_schema_hash": artifact["feature_schema_hash"],
                        "fitted_artifact_revision": _sha256(fitted_bytes),
                        "parameter_hash": artifact["parameter_hash"],
                        "v1_freeze_hash": "sha256:" + "c" * 64,
                        "artifact_store_revision": "sha256:" + "d" * 64,
                    }
                )
            )

    @staticmethod
    def _source_row(source_id, kind, path, encoded, captured_at, game_id):
        return {
            "source_id": source_id,
            "kind": kind,
            "path": path,
            "sha256": _sha256(encoded),
            "captured_at": captured_at,
            "game_id": game_id,
        }

    def write_manifest(self):
        self.manifest_path.write_bytes(_json_bytes(self.manifest))

    def replace_final_game_ids(self, game_ids):
        final_path = self.repository_root / "sources" / "final.json"
        payload = json.loads(final_path.read_text(encoding="utf-8"))
        template = payload["games"][0]
        payload["games"] = []
        for game_id in game_ids:
            row = deepcopy(template)
            row["game_id"] = game_id
            payload["games"].append(row)
        encoded = _json_bytes(payload)
        final_path.write_bytes(encoded)
        final_source = next(
            row for row in self.manifest["sources"] if row["source_id"] == "final"
        )
        final_source["sha256"] = _sha256(encoded)
        self.write_manifest()

    def arguments(self, **changes):
        values = {
            "manifest_path": self.manifest_path,
            "fitted_path": self.fitted_path,
            "config_path": self.config_path,
            "repository_root": self.repository_root,
            "mode": self.mode,
            "output_root": self.output_root,
            "report_root": self.report_root,
            "v1_root": self.v1_root,
            "shadow_start_path": self.shadow_start_path,
        }
        values.update(changes)
        return values

    def cleanup(self):
        self._temporary.cleanup()

    def write_v1_input(
        self,
        *,
        game_id="20260721-AWAY-HOME-01",
        scheduled_first_pitch="2026-07-21T18:30:00+09:00",
        generated_at="2026-07-21T17:20:00+09:00",
        stored_at="2026-07-21T17:20:05+09:00",
        freeze_hash=None,
        snapshot_hash=None,
        side="HOME",
        numeric=None,
    ):
        target = self.v1_root / "2026-07-21" / f"{game_id}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            _json_bytes(
                {
                    "schema_version": "v1-shadow-input.v1",
                    "game_id": game_id,
                    "away_team_id": "AWAY",
                    "home_team_id": "HOME",
                    "scheduled_first_pitch": scheduled_first_pitch,
                    "generated_at": generated_at,
                    "artifact_store": {
                        "revision": "sha256:" + "d" * 64,
                        "stored_at": stored_at,
                    },
                    "v1_freeze_hash": freeze_hash or "sha256:" + "c" * 64,
                    "threshold_snapshot_hash": snapshot_hash
                    or threshold_hash(self.thresholds),
                    "categorical": {
                        "side": side,
                        "run_line": {"team_id": side, "line": -1.5},
                        "first_five": side,
                        "totals": {"full_game": "over", "first_five": "over"},
                        "explicit_score": [3, 4],
                        "score_range": {"home": [3, 5], "away": [2, 4]},
                    },
                    "numeric": deepcopy(numeric or {}),
                    "narrative": {
                        "text": "HOME is the frozen V1 selection.",
                        "source_claims": ["HOME side"],
                        "source_hash": "sha256:" + "f" * 64,
                    },
                }
            )
        )
        return target


class LivePipelineTest(unittest.TestCase):
    def test_component_fixtures_track_their_committed_builder_revisions(self):
        self.assertEqual(
            _first_five_artifact()["implementation_revision"],
            first_five_calibration_builder_revision(require_clean=False),
        )
        self.assertEqual(
            _handoff_artifact()["implementation_revision"],
            handoff_calibration_builder_revision(require_clean=False),
        )
        self.assertEqual(
            _run_conversion_artifact()["implementation_revision"],
            run_conversion_calibration_builder_revision(require_clean=False),
        )

    def test_replay_projection_and_evaluation_trace_use_one_simulation_pass(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        frozen_root = _install_replay_frozen_root(fixture)

        with patch.object(
            simulation_module,
            "_simulate_game",
            wraps=simulation_module._simulate_game,
        ) as simulate:
            compile_repeated_error_replay(
                variant="baseline",
                config=fixture.config_path,
                fitted=fixture.fitted_path,
                frozen_pregame_root=frozen_root,
                active_artifacts={name: None for name in COMPONENTS},
                seed=20260714,
                output_root=fixture.root / "single-pass-replay",
            )

        self.assertEqual(simulate.call_count, 1)
        self.assertTrue(simulate.call_args.kwargs["include_evaluation_trace"])

    def test_replay_compiler_pairs_all_component_variants_without_mutating_inputs(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        frozen_root = _install_replay_frozen_root(fixture)
        artifacts, artifact_paths = _write_component_artifacts(fixture)
        roots = {}
        for variant in ("baseline", "handoff", "run-conversion", "combined"):
            active = set(() if variant == "baseline" else (
                COMPONENTS if variant == "combined" else (
                    "run_conversion" if variant == "run-conversion" else variant,
                )
            ))
            root = fixture.root / f"replay-{variant}"
            compile_repeated_error_replay(
                variant=variant,
                config=fixture.config_path,
                fitted=fixture.fitted_path,
                frozen_pregame_root=frozen_root,
                active_artifacts={
                    name: artifact_paths[name] if name in active else None
                    for name in COMPONENTS
                },
                seed=20260714,
                output_root=root,
            )
            roots[variant] = load_repeated_error_replay_root(
                root, frozen_pregame_root=frozen_root
            )

        baseline = roots["baseline"]
        self.assertEqual(len(baseline["rows"]), 1)
        baseline_row = baseline["rows"][0]
        for variant in ("handoff", "run-conversion", "combined"):
            with self.subTest(variant=variant):
                candidate = roots[variant]
                row = candidate["rows"][0]
                self.assertEqual(row["identity"], baseline_row["identity"])
                self.assertEqual(
                    row["feature_lineage"], baseline_row["feature_lineage"]
                )
                self.assertEqual(
                    row["paired_baseline_row_sha256"], baseline_row["sha256"]
                )
                for component in COMPONENTS:
                    expected = (
                        artifacts[component]["sha256"]
                        if component in candidate["manifest"]["active_components"]
                        else None
                    )
                    self.assertEqual(row["artifact_sha256"][component], expected)

        official = fixture.root / "empty-official"
        official.mkdir()
        report = evaluate_repeated_error_replay_roots(
            config=fixture.config_path,
            fitted=fixture.fitted_path,
            baseline_root=fixture.root / "replay-baseline",
            candidate_roots={
                "first_five": None,
                "handoff": fixture.root / "replay-handoff",
                "run_conversion": fixture.root / "replay-run-conversion",
                "combined": fixture.root / "replay-combined",
            },
            active_artifacts=artifact_paths,
            frozen_pregame_root=frozen_root,
            official_postgame_root=official,
            implementation_revision=_evaluator_revision(),
            bootstrap_seed=20260714,
            bootstrap_resamples=2000,
            output=fixture.root / "recompilation-acceptance.json",
        )
        self.assertEqual(
            {decision["status"] for decision in report["decisions"].values()},
            {"deferred"},
        )

    def test_evaluator_rejects_every_noncurrent_builder_revision_before_recompile(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        frozen_root = _install_replay_frozen_root(fixture)
        artifacts, artifact_paths = _write_component_artifacts(fixture)
        baseline_root = fixture.root / "builder-baseline"
        compile_repeated_error_replay(
            variant="baseline",
            config=fixture.config_path,
            fitted=fixture.fitted_path,
            frozen_pregame_root=frozen_root,
            active_artifacts={name: None for name in COMPONENTS},
            seed=20260714,
            output_root=baseline_root,
        )
        variants = {
            "first_five": "first-five",
            "handoff": "handoff",
            "run_conversion": "run-conversion",
        }
        invalid_revisions = {
            "first_five": "b8e3b8af781169bd731245a46d67e9c69812fa36",
            "handoff": "f" * 40,
            "run_conversion": "b8e3b8af781169bd731245a46d67e9c69812fa36",
        }
        candidate_roots = {}
        for component, variant in variants.items():
            candidate_root = fixture.root / f"builder-{component}"
            compile_repeated_error_replay(
                variant=variant,
                config=fixture.config_path,
                fitted=fixture.fitted_path,
                frozen_pregame_root=frozen_root,
                active_artifacts={
                    name: artifact_paths[name] if name == component else None
                    for name in COMPONENTS
                },
                seed=20260714,
                output_root=candidate_root,
            )
            candidate_roots[component] = candidate_root

        for component in COMPONENTS:
            with self.subTest(component=component):
                stale = deepcopy(artifacts[component])
                stale["implementation_revision"] = invalid_revisions[component]
                _seal_payload(stale)
                stale_path = fixture.root / f"stale-{component}.json"
                stale_path.write_bytes(_json_bytes(stale))
                selected_roots = {
                    name: candidate_roots[name] if name == component else None
                    for name in COMPONENTS
                }
                selected_roots["combined"] = None
                selected_artifacts = {
                    name: stale_path if name == component else None
                    for name in COMPONENTS
                }

                with patch.object(
                    evaluate_module,
                    "compile_repeated_error_replay",
                    wraps=compile_repeated_error_replay,
                ) as authoritative_compile, self.assertRaises(
                    ValueError
                ) as caught:
                    evaluate_repeated_error_replay_roots(
                        config=fixture.config_path,
                        fitted=fixture.fitted_path,
                        baseline_root=baseline_root,
                        candidate_roots=selected_roots,
                        active_artifacts=selected_artifacts,
                        frozen_pregame_root=frozen_root,
                        official_postgame_root=fixture.root / "unused-official",
                        implementation_revision=_evaluator_revision(),
                        bootstrap_seed=20260714,
                        bootstrap_resamples=2000,
                        output=fixture.root / f"unused-{component}.json",
                    )

                self.assertIn(
                    "does not match current builder revision",
                    str(caught.exception),
                )
                authoritative_compile.assert_not_called()

    def test_evaluator_recompilation_rejects_resealed_replay_forgeries(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        frozen_root = _install_replay_frozen_root(fixture)
        baseline = fixture.root / "replay-baseline"
        compile_repeated_error_replay(
            variant="baseline",
            config=fixture.config_path,
            fitted=fixture.fitted_path,
            frozen_pregame_root=frozen_root,
            active_artifacts={name: None for name in COMPONENTS},
            seed=20260714,
            output_root=baseline,
        )
        official = fixture.root / "official"
        official.mkdir()
        def force_probability(rows, _manifest):
            product = rows[0]["market_products"][0]
            selected = product["selected_event"]
            product["probabilities"] = {
                event: 1.0 if event == selected else 0.0
                for event in product["probabilities"]
            }
            product["selected_probability"] = 1.0

        attacks = {
            "score": lambda rows, _manifest: rows[0]["scores"].update(
                {"first_five_total_mean": 9999.0}
            ),
            "probability": force_probability,
            "invented exclusion": lambda rows, manifest: (
                rows.clear(),
                manifest["exclusions"].append({
                    "game_id": "20260721-AWAY-HOME-01",
                    "reason": "baseline_compile_failed:ValueError",
                }),
            ),
        }
        for name, attack in attacks.items():
            with self.subTest(name=name):
                forged = fixture.root / f"forged-{name.replace(' ', '-')}"
                shutil.copytree(baseline, forged)
                _reseal_replay_root(forged, attack)
                with self.assertRaises(ValueError):
                    evaluate_repeated_error_replay_roots(
                        config=fixture.config_path,
                        fitted=fixture.fitted_path,
                        baseline_root=forged,
                        candidate_roots={
                            "first_five": None,
                            "handoff": None,
                            "run_conversion": None,
                            "combined": None,
                        },
                        active_artifacts={name: None for name in COMPONENTS},
                        frozen_pregame_root=frozen_root,
                        official_postgame_root=official,
                        implementation_revision=_evaluator_revision(),
                        bootstrap_seed=20260714,
                        bootstrap_resamples=2000,
                        output=fixture.root / f"{name}.json",
                    )

    def test_live_writer_has_no_unverified_promotion_input(self):
        self.assertNotIn(
            "promotion_eligible", inspect.signature(project_live_slate).parameters
        )

    def test_acceptance_requires_independent_expected_lineage(self):
        acceptance = _json_bytes({"baseline_sha256": "sha256:" + "3" * 64})

        with self.assertRaisesRegex(
            LiveInputError, "expected lineage is required"
        ):
            live_pipeline._live_acceptance_expected(
                acceptance_bytes=acceptance,
                supplied=None,
                artifact_hashes={
                    "first_five": None,
                    "handoff": "sha256:" + "2" * 64,
                    "run_conversion": None,
                },
                config_hash="sha256:" + "1" * 64,
                model_revision="kbo-v2-fit-v1",
                source_hashes=("sha256:" + "5" * 64,),
            )

    def test_acceptance_compares_shape_valid_lineage_to_current_inputs(self):
        inputs = {
            "artifact_hashes": {
                "first_five": None,
                "handoff": "sha256:" + "2" * 64,
                "run_conversion": None,
            },
            "config_hash": "sha256:" + "1" * 64,
            "model_revision": "kbo-v2-fit-v1",
            "source_hashes": ("sha256:" + "5" * 64,),
        }
        expected = live_pipeline._live_acceptance_expected(
            acceptance_bytes=None,
            supplied=None,
            **inputs,
        )
        expected["config_sha256"] = "sha256:" + "9" * 64

        with self.assertRaisesRegex(
            LiveInputError,
            "acceptance expected lineage mismatch: config_sha256",
        ):
            live_pipeline._live_acceptance_expected(
                acceptance_bytes=b"{}\n",
                supplied=expected,
                **inputs,
            )

    def test_v2_missing_first_five_is_local_diagnostic_fallback(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        market_path = fixture.repository_root / "sources" / "market-01.json"
        market_payload = json.loads(market_path.read_text(encoding="utf-8"))
        market_payload["thresholds"]["first_five_total"] = 4.5
        market_bytes = _json_bytes(market_payload)
        market_path.write_bytes(market_bytes)
        fixture.thresholds["first_five_total"] = 4.5
        market_source = next(
            row
            for row in fixture.manifest["sources"]
            if row["source_id"] == "market-01"
        )
        market_source["sha256"] = _sha256(market_bytes)
        fixture.write_manifest()

        fitted_root = fixture.repository_root / "data" / "fitted"
        fitted_root.mkdir(parents=True)
        handoff = _handoff_artifact()
        (fitted_root / "bullpen-handoff-residual-v1.json").write_bytes(
            _json_bytes(handoff)
        )
        acceptance_path, expected, acceptance = _generated_handoff_acceptance(
            fixture, handoff
        )
        self.assertEqual(acceptance["decisions"]["handoff"]["status"], "passed")
        self.assertNotEqual(
            expected["official_result_sha256"], expected["source_sha256"]
        )

        slate = project_live_slate(
            **fixture.arguments(
                live_artifact_version="v2",
                acceptance_manifest_path=acceptance_path,
                acceptance_expected_lineage=expected,
            )
        )

        self.assertEqual(slate["counts"]["projected"], 1)
        artifact = json.loads(
            Path(
                slate["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text()
        )
        self.assertEqual(artifact["market_status"], "partial")
        first_five = artifact["market_evaluation"]["products"][
            "first_five_total"
        ]
        self.assertEqual(first_five["status"], "diagnostic_only")
        self.assertEqual(
            first_five["probabilities"],
            {"under": None, "over": None, "push": None},
        )
        self.assertIn(
            "legacy_first_five_total", artifact["diagnostics"]
        )
        self.assertIsNone(
            artifact["comparison"]["products"]["first_five_total"][
                "selection_probability"
            ]
        )
        self.assertEqual(
            artifact["calibration_evidence"]["run_conversion"]["status"],
            "artifact_unavailable",
        )

    def test_v2_writer_applies_only_independently_passing_components(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        fitted_root = fixture.repository_root / "data" / "fitted"
        fitted_root.mkdir(parents=True)
        handoff = _handoff_artifact()
        (fitted_root / "bullpen-handoff-residual-v1.json").write_bytes(
            _json_bytes(handoff)
        )
        acceptance_path, expected, _acceptance = _generated_handoff_acceptance(
            fixture, handoff
        )

        slate = project_live_slate(
            **fixture.arguments(
                live_artifact_version="v2",
                acceptance_manifest_path=acceptance_path,
                acceptance_expected_lineage=expected,
            )
        )

        self.assertEqual(slate["counts"], {
            "projected": 1,
            "blocked": 0,
            "market_partial": 0,
        })
        row = slate["games"]["20260721-AWAY-HOME-01"]
        artifact = json.loads(Path(row["artifact_path"]).read_text())
        self.assertEqual(artifact["schema_version"], "v2-live-game.v2")
        self.assertEqual(
            sorted(artifact["provenance"]["source_timestamps"]["sources"]),
            expected["source_sha256"],
        )
        self.assertEqual(artifact["calibration_lifecycle"]["states"], {
            "first_five": "legacy_uncalibrated",
            "handoff": "replay_accepted",
            "run_conversion": "legacy_uncalibrated",
        })
        self.assertEqual(
            artifact["calibration_evidence"]["run_conversion"]["status"],
            "artifact_unavailable",
        )
        self.assertIsNone(
            artifact["calibration_lineage"]["artifact_sha256"][
                "run_conversion"
            ]
        )
        self.assertEqual(
            artifact["calibration_evidence"]["handoff"]["home"][
                "residual_mean_delta_runs"
            ],
            0.10,
        )
        self.assertIsNone(
            artifact["calibration_lineage"]["approval_sha256"]
        )
        self.assertEqual(
            artifact["calibration_lineage"]["source_sha256"],
            artifact["provenance"]["source_hashes"],
        )
        reports = write_live_reports(
            slate,
            fixture.report_root,
            expected_calibration_lineage=expected,
            calibration_max_age_days=30,
        )
        self.assertTrue(Path(reports["report_path"]).is_file())

    def test_v2_writer_rejects_resealed_stale_handoff_builder_artifact(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        fitted_root = fixture.repository_root / "data" / "fitted"
        fitted_root.mkdir(parents=True)
        handoff = _handoff_artifact()
        handoff["implementation_revision"] = (
            "0" * 40
            if _HANDOFF_BUILDER_REVISION != "0" * 40
            else "1" * 40
        )
        _seal_payload(handoff)
        (fitted_root / "bullpen-handoff-residual-v1.json").write_bytes(
            _json_bytes(handoff)
        )
        with patch.object(
            evaluate_module,
            "_require_current_calibration_builder_revisions",
        ):
            acceptance_path, expected, acceptance = _generated_handoff_acceptance(
                fixture, handoff
            )
        self.assertEqual(acceptance["decisions"]["handoff"]["status"], "passed")
        self.assertEqual(expected["artifact_sha256"]["handoff"], handoff["sha256"])
        for field in (
            "compiler_commit",
            "simulator_commit",
            "evaluator_schema_version",
            "implementation_revision",
        ):
            self.assertEqual(acceptance[field], expected[field])

        slate = project_live_slate(
            **fixture.arguments(
                live_artifact_version="v2",
                acceptance_manifest_path=acceptance_path,
                acceptance_expected_lineage=expected,
            )
        )

        self.assertEqual(slate["counts"]["blocked"], 1)
        row = slate["games"]["20260721-AWAY-HOME-01"]
        self.assertIn(
            "current handoff residual builder revision", row["error"]["message"]
        )

    def test_checked_in_v1_replay_bytes_remain_exact_and_are_not_upgraded(self):
        fixture_root = (
            Path(__file__).resolve().parents[1]
            / "fixtures"
            / "model_v2"
            / "live_slate"
        )
        expected_game_hashes = {
            "20260719-KIA-SSG": "9a8a7468f49ce04bbbf95f5cababe19fb87df10b2dc652bcb8d26c2a1e51d705",
            "20260719-KT-LG": "b5a83e76588b56dd60e4492fce270d22c71e3acf3ca19522645b797710c878ef",
            "20260719-LT-SS": "a2f1ed7fdc7808d952320d064ec9c2f06ffc5af26694870209bcfce6a4778722",
            "20260719-OB-NC": "4b98519d520aac1b0c9d5b7817d7afd19c3b2aab7f6f7e2f2456627d5aa6e9ac",
            "20260719-WO-HH": "89a7101eb69b4fb86932fb16e0b8b488ade017ac2b7c283050abbd67c6271698",
        }
        expected_report_hashes = {
            "20260719-KIA-SSG": "ee9d8f330d8c189742fbf0017f607d3b15c2509c6fcc6ebccb539853c8dfae1d",
            "20260719-KT-LG": "eb0fbbc2918c18136f0458695b02cc458c12883969e96272ac6da79536a43e82",
            "20260719-LT-SS": "13f795efbb2a69d13049cc8301d86c6cdead4ddf0f24f777ed7d8ab6aff0416d",
            "20260719-OB-NC": "1bcee7eb84ab8845ba8ce2ddd0af6ce7f43b131e4a1fe8cf504c135614026dcf",
            "20260719-WO-HH": "6058bdfc9867198f779ecc3209600a87e0f2e3650975605391b64dd055f456b5",
        }
        v1_sources = {
            path: path.read_bytes()
            for path in sorted((fixture_root / "v1").rglob("*.json"))
        }
        self.assertFalse(
            any(
                (fixture_root / "data" / "fitted" / name).exists()
                for name in (
                    "first-five-calibration-v1.json",
                    "bullpen-handoff-residual-v1.json",
                    "run-conversion-support-v1.json",
                )
            )
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            slate = project_live_slate(
                manifest_path=fixture_root / "manifest.json",
                fitted_path=fixture_root / "fitted.json",
                config_path=Path(__file__).resolve().parents[2]
                / "config"
                / "model_v2.yaml",
                repository_root=fixture_root,
                mode="replay",
                output_root=root / "predictions",
                report_root=root / "reports",
                v1_root=fixture_root / "v1",
            )
            reports = write_live_reports(slate, root / "reports")

            self.assertEqual(slate["schema_version"], "v2-live-slate.v1")
            actual_game_hashes = {}
            actual_report_hashes = {}
            artifacts = {}
            for game_id, row in slate["games"].items():
                artifact = Path(row["artifact_path"])
                actual_game_hashes[game_id] = hashlib.sha256(
                    artifact.read_bytes()
                ).hexdigest()
                artifacts[game_id] = json.loads(
                    artifact.read_text(encoding="utf-8")
                )
                self.assertEqual(
                    artifacts[game_id]["schema_version"], "v2-live-game.v1"
                )
                actual_report_hashes[game_id] = hashlib.sha256(
                    Path(reports["game_report_paths"][game_id]).read_bytes()
                ).hexdigest()

            self.assertEqual(actual_game_hashes, expected_game_hashes)
            self.assertEqual(actual_report_hashes, expected_report_hashes)
            self.assertEqual(
                hashlib.sha256(Path(reports["report_path"]).read_bytes()).hexdigest(),
                "ec2de5b6ba1c8d05ca2c1edad4a6bb462e86d38f1b56b342e4727f4ee3727bbf",
            )
            self.assertEqual(
                {path: path.read_bytes() for path in v1_sources}, v1_sources
            )

            representative = artifacts["20260719-KIA-SSG"]
            self.assertEqual(
                representative["baseball_projection"]["first_five"],
                {
                    "away": {
                        "mean": 2.7369,
                        "p10": 0.0,
                        "p25": 0.0,
                        "p50": 2.0,
                        "p75": 3.0,
                        "p90": 7.0,
                        "stddev": 4.238358,
                    },
                    "away_team": "KIA",
                    "away_win_probability": 0.4205,
                    "home": {
                        "mean": 2.7505,
                        "p10": 0.0,
                        "p25": 0.0,
                        "p50": 1.0,
                        "p75": 3.0,
                        "p90": 7.0,
                        "stddev": 4.179145,
                    },
                    "home_team": "SSG",
                    "home_win_probability": 0.4083,
                    "tie_probability": 0.1712,
                    "total": {
                        "mean": 5.4874,
                        "p10": 1.0,
                        "p25": 2.0,
                        "p50": 4.0,
                        "p75": 7.0,
                        "p90": 12.0,
                        "stddev": 5.924765,
                    },
                },
            )
            self.assertEqual(
                representative["market_evaluation"]["products"][
                    "first_five_total"
                ],
                {
                    "available": True,
                    "line": 6.5,
                    "probabilities": {
                        "over": 0.432147,
                        "push": 0.0,
                        "under": 0.567853,
                    },
                },
            )
            self.assertEqual(
                representative["comparison"]["v1_final_priority"],
                [
                    {
                        "product": "first_five_side",
                        "selection": "KIA 5이닝 승",
                    },
                    {
                        "product": "full_game_handicap",
                        "selection": "KIA -1.5",
                    },
                    {"product": "full_game_side", "selection": "KIA 승"},
                    {
                        "product": "first_five_total",
                        "selection": "언더",
                    },
                    {"product": "full_game_total", "selection": "언더"},
                ],
            )
            self.assertEqual(
                {
                    name: representative[name]
                    for name in (
                        "baseball_hash",
                        "baseball_input_hash",
                        "draw_hash",
                        "simulation_hash",
                    )
                },
                {
                    "baseball_hash": "sha256:7e58fcfdd89a1b4fdcca04bfa58ac5be3916bc92675bbf9be5472ae50488917c",
                    "baseball_input_hash": "sha256:03c48d72ed0750f8753b88dee67eea226b648e8b661970521c31c346cfcc34ba",
                    "draw_hash": "sha256:47a7c77024817c53dc5f1bc6543785299d2646ed984106be5c0600a2353a7cda",
                    "simulation_hash": "sha256:7e58fcfdd89a1b4fdcca04bfa58ac5be3916bc92675bbf9be5472ae50488917c",
                },
            )

            normalized = normalize_live_game_artifact(representative)
            self.assertEqual(normalized["source_schema_version"], "v2-live-game.v1")
            self.assertEqual(
                {
                    key: value
                    for key, value in normalized.items()
                    if key != "source_schema_version"
                },
                representative,
            )
            for v2_only in (
                "calibration_lineage",
                "calibration_lifecycle",
                "calibration_evidence",
                "diagnostics",
            ):
                self.assertNotIn(v2_only, normalized)

            rendered = Path(
                reports["game_report_paths"]["20260719-KIA-SSG"]
            ).read_text(encoding="utf-8")
            for exact_line in (
                "- **20260719-KIA-SSG**: 예상 득점 KIA 3.8점, SSG 3.9점. 시장 상태는 available입니다.",
                "| 4 | 20260719&#45;KIA&#45;SSG | 5이닝 언더오버 | 언더 |",
                "| 2 | 20260719&#45;KIA&#45;SSG | 5이닝 언더오버 | 6.5 언더 | 56.8% |",
            ):
                self.assertIn(exact_line, rendered.splitlines())

    def test_v1_writer_ignores_installed_calibration_artifacts_byte_for_byte(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        baseline_output = fixture.root / "baseline-output"
        baseline_reports = fixture.root / "baseline-reports"
        candidate_output = fixture.root / "candidate-output"
        candidate_reports = fixture.root / "candidate-reports"

        baseline = project_live_slate(
            **fixture.arguments(
                output_root=baseline_output,
                report_root=baseline_reports,
            )
        )
        game_id = "20260721-AWAY-HOME-01"
        baseline_game = Path(
            baseline["games"][game_id]["artifact_path"]
        ).read_bytes()

        fitted_root = fixture.repository_root / "data" / "fitted"
        fitted_root.mkdir(parents=True)
        installed = {
            "first-five-calibration-v1.json": _first_five_artifact(),
            "bullpen-handoff-residual-v1.json": _handoff_artifact(),
            "run-conversion-support-v1.json": _run_conversion_artifact(),
        }
        for name, artifact in installed.items():
            (fitted_root / name).write_bytes(_json_bytes(artifact))

        candidate = project_live_slate(
            **fixture.arguments(
                output_root=candidate_output,
                report_root=candidate_reports,
            )
        )
        candidate_game = Path(
            candidate["games"][game_id]["artifact_path"]
        ).read_bytes()

        self.assertEqual(baseline["schema_version"], "v2-live-slate.v1")
        self.assertEqual(candidate["schema_version"], "v2-live-slate.v1")
        self.assertEqual(candidate_game, baseline_game)
        baseline_row = baseline["games"][game_id]
        candidate_row = candidate["games"][game_id]
        for key in (
            "artifact_hash",
            "baseball_hash",
            "draw_hash",
            "market_status",
            "prospective_eligible",
        ):
            self.assertEqual(candidate_row[key], baseline_row[key])

    def test_lifecycle_options_fail_before_publication_without_exact_v2_request(self):
        cases = (
            (
                "v1 acceptance",
                {"acceptance_manifest_path": "acceptance"},
                "only valid for v2",
            ),
            (
                "v1 approval",
                {"approval_manifest_path": "approval"},
                "only valid for v2",
            ),
            (
                "v1 expected lineage",
                {"acceptance_expected_lineage": {"independent": True}},
                "only valid for v2",
            ),
            (
                "v2 acceptance without expected lineage",
                {
                    "live_artifact_version": "v2",
                    "acceptance_manifest_path": "acceptance",
                },
                "expected lineage is required",
            ),
            (
                "v2 expected lineage without acceptance",
                {
                    "live_artifact_version": "v2",
                    "acceptance_expected_lineage": {"independent": True},
                },
                "acceptance manifest is required",
            ),
            (
                "v2 approval without acceptance",
                {
                    "live_artifact_version": "v2",
                    "approval_manifest_path": "approval",
                },
                "acceptance manifest is required",
            ),
        )
        for name, changes, message in cases:
            with self.subTest(name=name):
                fixture = _SlateFixture(mode="replay")
                self.addCleanup(fixture.cleanup)
                (fixture.root / "acceptance").write_bytes(b"{}\n")
                (fixture.root / "approval").write_bytes(b"{}\n")
                resolved = {
                    key: fixture.root / value
                    if key.endswith("_path")
                    else value
                    for key, value in changes.items()
                }

                with self.assertRaisesRegex(ValueError, message):
                    project_live_slate(**fixture.arguments(**resolved))

                self.assertEqual(list(fixture.output_root.iterdir()), [])
                self.assertEqual(list(fixture.report_root.iterdir()), [])

    def test_lifecycle_authority_symlinks_fail_before_output_roots(self):
        for option in (
            "acceptance_manifest_path",
            "approval_manifest_path",
        ):
            with self.subTest(option=option):
                fixture = _SlateFixture(mode="replay")
                self.addCleanup(fixture.cleanup)
                target = fixture.root / "authority-target.json"
                target.write_bytes(b"{}\n")
                authority = fixture.root / "authority.json"
                authority.symlink_to(target)
                acceptance = fixture.root / "acceptance.json"
                acceptance.write_bytes(b"{}\n")
                output_root = fixture.root / "uncreated-output"
                report_root = fixture.root / "uncreated-reports"
                lifecycle = {
                    "acceptance_manifest_path": acceptance,
                    option: authority,
                }

                with self.assertRaisesRegex(ValueError, "regular file|safely"):
                    project_live_slate(
                        **fixture.arguments(
                            output_root=output_root,
                            report_root=report_root,
                            live_artifact_version="v2",
                            acceptance_expected_lineage=(
                                _placeholder_expected_lineage()
                            ),
                            **lifecycle,
                        )
                    )

                self.assertFalse(output_root.exists())
                self.assertFalse(report_root.exists())

    def test_lifecycle_authority_oversize_fails_before_output_roots(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        acceptance = fixture.root / "acceptance.json"
        acceptance.write_bytes(b"{}\n")
        output_root = fixture.root / "uncreated-output"
        report_root = fixture.root / "uncreated-reports"

        with patch.object(
            calibration_data_module,
            "MAX_JSON_BYTES",
            2,
        ), self.assertRaisesRegex(ValueError, "size limit"):
            project_live_slate(
                **fixture.arguments(
                    output_root=output_root,
                    report_root=report_root,
                    live_artifact_version="v2",
                    acceptance_manifest_path=acceptance,
                    acceptance_expected_lineage=_placeholder_expected_lineage(),
                )
            )

        self.assertFalse(output_root.exists())
        self.assertFalse(report_root.exists())

    def test_lifecycle_authority_same_size_mutation_fails_before_output_roots(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        acceptance = fixture.root / "acceptance.json"
        acceptance.write_bytes(b'{"value":0}\n')
        output_root = fixture.root / "uncreated-output"
        report_root = fixture.root / "uncreated-reports"
        real_read = os.read
        mutated = False

        def mutate_after_read(descriptor, size):
            nonlocal mutated
            raw = real_read(descriptor, size)
            if raw and not mutated:
                mutated = True
                acceptance.write_bytes(b'{"value":1}\n')
            return raw

        with patch.object(
            live_pipeline.os,
            "read",
            side_effect=mutate_after_read,
        ), self.assertRaisesRegex(ValueError, "changed while reading"):
            project_live_slate(
                **fixture.arguments(
                    output_root=output_root,
                    report_root=report_root,
                    live_artifact_version="v2",
                    acceptance_manifest_path=acceptance,
                    acceptance_expected_lineage=_placeholder_expected_lineage(),
                )
            )

        self.assertFalse(output_root.exists())
        self.assertFalse(report_root.exists())

    def test_lifecycle_authority_rejects_fifo_and_device_before_output_roots(self):
        cases = []
        if hasattr(os, "mkfifo"):
            cases.append("fifo")
        if Path("/dev/null").exists():
            cases.append("device")
        for kind in cases:
            with self.subTest(kind=kind):
                fixture = _SlateFixture(mode="replay")
                self.addCleanup(fixture.cleanup)
                authority = fixture.root / "authority"
                if kind == "fifo":
                    os.mkfifo(authority)
                else:
                    authority = Path("/dev/null")
                output_root = fixture.root / "uncreated-output"
                report_root = fixture.root / "uncreated-reports"
                original_read_bytes = Path.read_bytes

                def read_bytes(path):
                    if kind == "fifo" and path == authority:
                        return b"{}\n"
                    return original_read_bytes(path)

                with patch.object(
                    Path,
                    "read_bytes",
                    read_bytes,
                ), self.assertRaisesRegex(ValueError, "regular file"):
                    project_live_slate(
                        **fixture.arguments(
                            output_root=output_root,
                            report_root=report_root,
                            live_artifact_version="v2",
                            acceptance_manifest_path=authority,
                            acceptance_expected_lineage=(
                                _placeholder_expected_lineage()
                            ),
                        )
                    )

                self.assertFalse(output_root.exists())
                self.assertFalse(report_root.exists())

    def test_v2_writer_treats_missing_handoff_artifact_as_game_fatal(self):
        import inspect

        if "live_artifact_version" not in inspect.signature(
            project_live_slate
        ).parameters:
            self.fail("v2 live writer selection is not implemented")
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)

        slate = project_live_slate(
            **fixture.arguments(live_artifact_version="v2")
        )

        self.assertEqual(slate["schema_version"], "v2-live-slate.v2")
        self.assertEqual(slate["counts"]["blocked"], 1)
        row = slate["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual(row["artifact_schema_version"], "v2-live-game.v2")
        self.assertIn("handoff", row["error"]["message"])

    def test_v2_malformed_first_pitch_is_game_local_and_bound(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        final_path = fixture.repository_root / "sources" / "final.json"
        final = json.loads(final_path.read_text(encoding="utf-8"))
        final["games"][0]["scheduled_first_pitch"] = "not-a-timestamp"
        encoded = _json_bytes(final)
        final_path.write_bytes(encoded)
        final_source = next(
            row
            for row in fixture.manifest["sources"]
            if row["source_id"] == "final"
        )
        final_source["sha256"] = _sha256(encoded)
        fixture.write_manifest()

        slate = project_live_slate(
            **fixture.arguments(live_artifact_version="v2")
        )

        row = slate["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["artifact_schema_version"], "v2-live-game.v2")
        self.assertTrue(row["artifact_path"])
        artifact = json.loads(Path(row["artifact_path"]).read_text())
        self.assertIsNone(artifact["scheduled_first_pitch"])

    def test_v2_malformed_identity_uses_canonical_bound_blocked_artifact(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        fixture.replace_final_game_ids([[]])

        slate = project_live_slate(
            **fixture.arguments(live_artifact_version="v2")
        )

        row = slate["games"]["BLOCKED-GAME-0001"]
        self.assertEqual(row["game_id"], "BLOCKED-GAME-0001")
        self.assertEqual(row["artifact_schema_version"], "v2-live-game.v2")
        self.assertTrue(row["artifact_path"])
        self.assertTrue(row["artifact_hash"].startswith("sha256:"))

    def test_malformed_game_ids_use_unique_json_safe_ordinal_keys(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        raw_ids = ["BLOCKED-GAME-0002", [], {}, None, None, 7]
        fixture.replace_final_game_ids(raw_ids)

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(**fixture.arguments())

        expected_keys = [
            "BLOCKED-GAME-0002",
            "BLOCKED-GAME-0002-1",
            "BLOCKED-GAME-0003",
            "BLOCKED-GAME-0004",
            "BLOCKED-GAME-0005",
            "BLOCKED-GAME-0006",
        ]
        self.assertEqual(list(first["games"]), expected_keys)
        self.assertEqual(list(second["games"]), expected_keys)
        self.assertTrue(all(type(key) is str for key in first["games"]))
        self.assertEqual(first["games"], second["games"])
        self.assertEqual(
            [first["games"][key]["game_id"] for key in expected_keys],
            raw_ids,
        )
        self.assertEqual(first["counts"]["blocked"], len(first["games"]))
        self.assertEqual(first["blocked"], len(first["games"]))
        self.assertEqual(
            first["counts"],
            {
                "projected": 0,
                "blocked": len(raw_ids),
                "market_partial": 0,
            },
        )
        self.assertEqual(
            json.loads(json.dumps(first, allow_nan=False))["games"],
            first["games"],
        )

    def test_immutable_writer_handles_concurrent_identical_and_different_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            identical = {"schema_version": "test.v1", "value": 1}
            with ThreadPoolExecutor(max_workers=8) as executor:
                paths = list(
                    executor.map(
                        lambda _index: _write_immutable(
                            root, "2026-07-21", "same.json", identical
                        ),
                        range(8),
                    )
                )
            self.assertEqual(len(set(paths)), 1)
            self.assertEqual(paths[0].read_bytes(), _canonical_bytes(identical))

            barrier = threading.Barrier(2)

            def publish(value):
                barrier.wait()
                return _write_immutable(
                    root, "2026-07-21", "different.json", {"value": value}
                )

            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(publish, value) for value in (1, 2)]
                outcomes = []
                for future in futures:
                    try:
                        outcomes.append(future.result())
                    except FileExistsError as error:
                        outcomes.append(error)
            self.assertEqual(sum(isinstance(item, Path) for item in outcomes), 1)
            self.assertEqual(
                sum(isinstance(item, FileExistsError) for item in outcomes), 1
            )

    def test_immutable_writer_never_exposes_partial_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            first_write = threading.Event()
            release = threading.Event()
            real_write = __import__("os").write
            calls = 0

            def stalled_write(file_descriptor, value):
                nonlocal calls
                calls += 1
                if calls == 1:
                    size = max(1, len(value) // 2)
                    written = real_write(file_descriptor, value[:size])
                    first_write.set()
                    release.wait(5)
                    return written
                return real_write(file_descriptor, value)

            with patch("analysis_tools.model_v2.live_pipeline.os.write", stalled_write):
                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(
                        _write_immutable,
                        root,
                        "2026-07-21",
                        "artifact.json",
                        {"payload": "x" * 4096},
                    )
                    self.assertTrue(first_write.wait(5))
                    try:
                        self.assertFalse(target.exists())
                    finally:
                        release.set()
                    future.result()
            self.assertTrue(target.is_file())

    def test_immutable_writer_cleanup_never_unlinks_replacement_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            sentinel = b"outside-writer\n"

            def replace_then_fail(_file_descriptor, _value):
                if target.exists():
                    target.unlink()
                target.write_bytes(sentinel)
                raise OSError("injected write failure")

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.write",
                replace_then_fail,
            ):
                with self.assertRaisesRegex(OSError, "injected"):
                    _write_immutable(
                        root, "2026-07-21", "artifact.json", {"value": 1}
                    )
            self.assertEqual(target.read_bytes(), sentinel)

    def test_immutable_writer_never_accepts_a_substituted_temp_inode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            attacker = b"attacker-controlled\n"
            real_link = os.link
            substituted = False

            def substitute_before_publish(
                source,
                destination,
                *,
                src_dir_fd=None,
                dst_dir_fd=None,
                follow_symlinks=True,
            ):
                nonlocal substituted
                substituted = True
                os.unlink(source, dir_fd=src_dir_fd)
                attacker_fd = os.open(
                    source,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=src_dir_fd,
                )
                try:
                    os.write(attacker_fd, attacker)
                    os.fsync(attacker_fd)
                finally:
                    os.close(attacker_fd)
                return real_link(
                    source,
                    destination,
                    src_dir_fd=src_dir_fd,
                    dst_dir_fd=dst_dir_fd,
                    follow_symlinks=follow_symlinks,
                )

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.link",
                substitute_before_publish,
            ):
                with self.assertRaisesRegex(OSError, "trusted temp inode"):
                    _write_immutable(
                        root, "2026-07-21", "artifact.json", {"value": 1}
                    )

            self.assertTrue(substituted)
            self.assertEqual(target.read_bytes(), attacker)

    def test_immutable_writer_rejects_same_content_existing_file_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            value = {"schema_version": "test.v1", "value": 1}
            target = _write_immutable(
                root, "2026-07-21", "artifact.json", value
            )
            attacker = b"attacker-controlled\n"
            real_read = live_pipeline._read_fd
            swapped = False

            def replace_after_read(descriptor):
                nonlocal swapped
                encoded = real_read(descriptor)
                if not swapped:
                    swapped = True
                    target.unlink()
                    target.write_bytes(attacker)
                return encoded

            with patch(
                "analysis_tools.model_v2.live_pipeline._read_fd",
                replace_after_read,
            ):
                with self.assertRaisesRegex(OSError, "replaced"):
                    _write_immutable(
                        root, "2026-07-21", "artifact.json", value
                    )

            self.assertTrue(swapped)
            self.assertEqual(target.read_bytes(), attacker)

    def test_immutable_writer_rechecks_destination_after_directory_fsync(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            attacker = b"attacker-controlled\n"
            real_fsync = os.fsync
            swapped = False

            def swap_after_directory_fsync(descriptor):
                nonlocal swapped
                result = real_fsync(descriptor)
                if (
                    not swapped
                    and stat.S_ISDIR(os.fstat(descriptor).st_mode)
                    and target.exists()
                ):
                    swapped = True
                    target.unlink()
                    target.write_bytes(attacker)
                return result

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.fsync",
                swap_after_directory_fsync,
            ):
                with self.assertRaisesRegex(OSError, "replaced"):
                    _write_immutable(
                        root,
                        "2026-07-21",
                        "artifact.json",
                        {"value": 1},
                    )

            self.assertTrue(swapped)
            self.assertEqual(target.read_bytes(), attacker)

    def test_immutable_writer_closes_owned_root_on_component_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            real_open = os.open
            root_descriptor = None

            def record_root(path, flags, *args, dir_fd=None, **kwargs):
                nonlocal root_descriptor
                descriptor = real_open(
                    path, flags, *args, dir_fd=dir_fd, **kwargs
                )
                if dir_fd is None and Path(path) == root:
                    root_descriptor = descriptor
                return descriptor

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.open", record_root
            ):
                with self.assertRaises(IdentityError):
                    _write_immutable(root, "..", "artifact.json", {"value": 1})

            if root_descriptor is not None:
                with self.assertRaises(OSError):
                    os.fstat(root_descriptor)

    def test_immutable_writer_cleanup_failures_close_every_descriptor(self):
        for failure in ("stat", "unlink", "fsync"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                opened = []
                unlinked = False
                real_open = os.open
                real_stat = os.stat
                real_unlink = os.unlink
                real_fsync = os.fsync

                def record_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                def fail_stat(path, *args, **kwargs):
                    if failure == "stat" and str(path).endswith(".tmp"):
                        raise OSError("injected cleanup stat failure")
                    return real_stat(path, *args, **kwargs)

                def fail_unlink(path, *args, **kwargs):
                    nonlocal unlinked
                    if str(path).endswith(".tmp"):
                        if failure == "unlink":
                            raise OSError("injected cleanup unlink failure")
                        result = real_unlink(path, *args, **kwargs)
                        unlinked = True
                        return result
                    return real_unlink(path, *args, **kwargs)

                def fail_fsync(descriptor):
                    if failure == "fsync" and unlinked:
                        raise OSError("injected cleanup fsync failure")
                    return real_fsync(descriptor)

                with patch(
                    "analysis_tools.model_v2.live_pipeline.os.open", record_open
                ), patch(
                    "analysis_tools.model_v2.live_pipeline.os.stat", fail_stat
                ), patch(
                    "analysis_tools.model_v2.live_pipeline.os.unlink", fail_unlink
                ), patch(
                    "analysis_tools.model_v2.live_pipeline.os.fsync", fail_fsync
                ):
                    with self.assertRaisesRegex(OSError, "cleanup"):
                        _write_immutable(
                            root,
                            "2026-07-21",
                            "artifact.json",
                            {"value": failure},
                        )

                self.assertGreaterEqual(len(opened), 3)
                for descriptor in set(opened):
                    with self.assertRaises(OSError):
                        os.fstat(descriptor)

    def test_one_invalid_game_is_blocked_without_discarding_good_game(self):
        fixture = _SlateFixture(invalid_game=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(
            (result["projected"], result["blocked"], result["market_partial"]),
            (1, 1, 0),
        )
        self.assertEqual(
            result["counts"],
            {"projected": 1, "blocked": 1, "market_partial": 0},
        )
        games = result["games"]
        self.assertEqual(
            list(games),
            ["20260721-AWAY-HOME-01", "20260721-AWAY-HOME-02"],
        )
        serialized = json.loads(json.dumps(result, allow_nan=False))
        self.assertEqual(list(serialized["games"]), list(games))
        self.assertEqual(games["20260721-AWAY-HOME-02"]["status"], "blocked")
        self.assertTrue(Path(games["20260721-AWAY-HOME-01"]["artifact_path"]).is_file())

    def test_all_blocked_slate_preserves_validated_manifest_game_date(self):
        fixture = _SlateFixture(all_invalid=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertIn("game_date", result)
        self.assertEqual(result["game_date"], "2026-07-21")

    def test_output_root_does_not_change_baseball_or_draw_hashes(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        second_output = fixture.root / "outputs-copy"
        second_output.mkdir()

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(
            **fixture.arguments(
                output_root=second_output,
                report_root=fixture.root / "reports-copy",
            )
        )

        first_game = first["games"]["20260721-AWAY-HOME-01"]
        second_game = second["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual(first_game["baseball_hash"], second_game["baseball_hash"])
        self.assertEqual(first_game["draw_hash"], second_game["draw_hash"])

    def test_short_window_reporting_annotation_preserves_projection_bytes(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        artifact_path = Path(
            slate["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
        )
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        before = deepcopy(artifact)
        probabilities_before = _named_contracts(artifact, "probab")
        confidence_before = _named_contracts(artifact, "confidence")
        protected = {
            "baseball_input": artifact["baseball_input_hash"],
            "baseball": artifact["baseball_hash"],
            "draw": artifact["draw_hash"],
            "score": _sha256(_json_bytes(artifact["baseball_projection"])),
            "market": _sha256(_json_bytes(artifact["market_evaluation"])),
            "probabilities": _sha256(_json_bytes(artifact["comparison"])),
            "confidence": _sha256(_json_bytes(artifact["quality"])),
        }
        cycle = {
            "team_id": "AWAY",
            "overall": {
                "season": {
                    "traffic": {"rate": 0.350, "opportunities": 900},
                    "damage": {"rate": 0.420, "opportunities": 900},
                },
                "windows": {
                    "30day": {
                        "traffic": {"rate": 0.320, "opportunities": 120},
                        "damage": {"rate": 0.390, "opportunities": 120},
                    },
                    "7day": {
                        "traffic": {"rate": 0.290, "opportunities": 48},
                        "damage": {"rate": 0.350, "opportunities": 48},
                    },
                    "3day": {
                        "traffic": {"rate": 0.270, "opportunities": 24},
                        "damage": {"rate": 0.330, "opportunities": 24},
                    },
                },
            },
            "opposing_hand": {
                "season": {
                    "traffic": {"rate": 0.340, "opportunities": 420},
                    "damage": {"rate": 0.410, "opportunities": 420},
                },
                "windows": {
                    "30day": {
                        "traffic": {"rate": 0.300, "opportunities": 38},
                        "damage": {"rate": 0.370, "opportunities": 38},
                    }
                },
            },
        }
        if not hasattr(report_module, "short_window_signal"):
            self.fail("short_window_signal reporting helper is missing")
        annotation = report_module.short_window_signal(
            cycle,
            minimum_plate_appearances=20,
        )

        plain = render_live_game_report(artifact)
        annotated = render_live_game_report(
            artifact,
            short_window_signals={artifact["game_id"]: [annotation]},
        )

        self.assertNotEqual(plain, annotated)
        self.assertIn("short_window_signal", annotated)
        self.assertEqual(artifact, before)
        self.assertEqual(
            _named_contracts(artifact, "probab"), probabilities_before
        )
        self.assertEqual(
            _named_contracts(artifact, "confidence"), confidence_before
        )
        self.assertEqual(
            protected,
            {
                "baseball_input": artifact["baseball_input_hash"],
                "baseball": artifact["baseball_hash"],
                "draw": artifact["draw_hash"],
                "score": _sha256(_json_bytes(artifact["baseball_projection"])),
                "market": _sha256(_json_bytes(artifact["market_evaluation"])),
                "probabilities": _sha256(_json_bytes(artifact["comparison"])),
                "confidence": _sha256(_json_bytes(artifact["quality"])),
            },
        )

    def test_short_window_signal_routes_are_game_keyed_and_team_bound(self):
        fixture = _SlateFixture(second_game=True)
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_ids = tuple(sorted(slate["games"]))
        away = report_module.short_window_signal(
            _short_window_cycle("AWAY"),
            minimum_plate_appearances=20,
        )
        home = report_module.short_window_signal(
            _short_window_cycle("HOME"),
            minimum_plate_appearances=20,
        )

        with self.assertRaisesRegex(LiveInputError, "game-id keyed"):
            render_live_slate_report(
                slate,
                short_window_signals=[away],
            )

        with self.assertRaisesRegex(LiveInputError, "unknown game"):
            render_live_slate_report(
                slate,
                short_window_signals={"20260721-OTHER-GAME": [away]},
            )

        wrong_team = deepcopy(away)
        wrong_team["team_id"] = "OTHER"
        with self.assertRaisesRegex(LiveInputError, "team"):
            render_live_slate_report(
                slate,
                short_window_signals={game_ids[0]: [wrong_team]},
            )

        report_root = fixture.root / "routed-reports"
        report_root.mkdir()
        reports = write_live_reports(
            slate,
            report_root,
            short_window_signals={
                game_ids[0]: [away],
                game_ids[1]: [home],
            },
        )
        first = Path(reports["game_report_paths"][game_ids[0]]).read_text(
            encoding="utf-8"
        )
        second = Path(reports["game_report_paths"][game_ids[1]]).read_text(
            encoding="utf-8"
        )
        slate_report = Path(reports["report_path"]).read_text(
            encoding="utf-8"
        )

        self.assertEqual(first.count("AWAY: short_window_signal"), 1)
        self.assertNotIn("HOME: short_window_signal", first)
        self.assertEqual(second.count("HOME: short_window_signal"), 1)
        self.assertNotIn("AWAY: short_window_signal", second)
        self.assertEqual(slate_report.count("AWAY: short_window_signal"), 1)
        self.assertEqual(slate_report.count("HOME: short_window_signal"), 1)

    def test_slate_signal_lines_keep_game_ids_for_same_team_doubleheader(self):
        fixture = _SlateFixture(second_game=True)
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_ids = tuple(sorted(slate["games"]))
        confirmed = report_module.short_window_signal(
            _short_window_cycle("AWAY"),
            minimum_plate_appearances=20,
        )
        suppressed = report_module.short_window_signal(
            _short_window_cycle("AWAY", confirm_30day=False),
            minimum_plate_appearances=20,
        )

        rendered = render_live_slate_report(
            slate,
            short_window_signals={
                game_ids[0]: [confirmed],
                game_ids[1]: [suppressed],
            },
        )

        signal_lines = [
            line for line in rendered.splitlines()
            if "AWAY: short_window_signal" in line
        ]
        self.assertEqual(len(signal_lines), 2)
        self.assertIn(game_ids[0], signal_lines[0])
        self.assertIn("suppressed=false", signal_lines[0])
        self.assertIn(game_ids[1], signal_lines[1])
        self.assertIn("suppressed=true", signal_lines[1])

    def test_project_slate_cli_writes_authenticated_short_window_evidence(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        _install_short_window_source_cycles(fixture)
        args = Namespace(
            manifest=fixture.manifest_path,
            fitted=fixture.fitted_path,
            config=fixture.config_path,
            repository_root=fixture.repository_root,
            mode=fixture.mode,
            output_root=fixture.output_root,
            report_root=fixture.report_root,
            v1_root=fixture.v1_root,
            shadow_start=fixture.shadow_start_path,
        )

        with redirect_stdout(StringIO()):
            status = _project_slate(args)

        report = (
            fixture.report_root
            / "2026-07-21"
            / "20260721-AWAY-HOME-01.md"
        ).read_text(encoding="utf-8")
        self.assertEqual(status, 0)
        self.assertIn("AWAY: short_window_signal", report)
        self.assertIn("suppressed=false", report)

    def test_fitted_contract_mismatch_is_fatal_before_any_output(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.manifest["fitted_contract"]["parameter_hash"] = "sha256:" + "f" * 64
        fixture.write_manifest()

        with self.assertRaisesRegex(LivePriorError, "fitted contract mismatch"):
            project_live_slate(**fixture.arguments())

        self.assertEqual(list(fixture.output_root.iterdir()), [])
        self.assertFalse((fixture.shadow_start_path.parent / "enrollment.jsonl").exists())

    def test_market_changes_do_not_change_baseball_projection(self):
        first_fixture = _SlateFixture(total=8.5, odds={"away": 1.95, "home": 1.85})
        second_fixture = _SlateFixture(total=9.5, odds={"away": 2.15, "home": 1.65})
        self.addCleanup(first_fixture.cleanup)
        self.addCleanup(second_fixture.cleanup)

        first = project_live_slate(**first_fixture.arguments())
        second = project_live_slate(**second_fixture.arguments())
        first_artifact = json.loads(
            Path(first["games"]["20260721-AWAY-HOME-01"]["artifact_path"]).read_text()
        )
        second_artifact = json.loads(
            Path(second["games"]["20260721-AWAY-HOME-01"]["artifact_path"]).read_text()
        )

        self.assertEqual(
            first_artifact["baseball_projection"],
            second_artifact["baseball_projection"],
        )
        self.assertNotEqual(
            first_artifact["market_evaluation"],
            second_artifact["market_evaluation"],
        )

    def test_artifact_preserves_priority_context_for_postgame_audit(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())
        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )

        self.assertEqual(
            artifact["data_quality"]["classification"], "source-backed"
        )
        self.assertIsNot(artifact["data_quality"].get("synthetic"), True)
        self.assertEqual(
            set(artifact["priority_context"]),
            {
                "priority_guardrails",
                "run_conversion_gate",
                "bullpen_tail_risk",
                "bullpen_confidence",
                "starter_survival",
                "starter_sample",
                "starter_collapse",
            },
        )
        self.assertEqual(
            set(artifact["priority_context"]["run_conversion_gate"]),
            {
                "schema_version",
                "status",
                "reason",
                "home",
                "away",
                "aggregation_policy",
            },
        )
        bullpen_tail_risk = artifact["priority_context"]["bullpen_tail_risk"]
        self.assertEqual(set(bullpen_tail_risk), {"home", "away"})
        for side in ("home", "away"):
            evidence = bullpen_tail_risk[side]
            self.assertEqual(
                set(evidence),
                {"risk", "variance_weight", "effective_sigma"},
            )
            self.assertTrue(
                all(math.isfinite(value) for value in evidence.values())
            )
            self.assertGreaterEqual(evidence["risk"], 0.0)
            self.assertLessEqual(evidence["risk"], 1.0)
            self.assertGreaterEqual(evidence["variance_weight"], 0.0)
            self.assertLessEqual(evidence["variance_weight"], 1.0)
            self.assertGreaterEqual(evidence["effective_sigma"], 0.0)
            self.assertLessEqual(evidence["effective_sigma"], 1.0)
            self.assertAlmostEqual(evidence["risk"], 0.21278323083333336)
            self.assertAlmostEqual(evidence["variance_weight"], 0.45)
            self.assertAlmostEqual(
                evidence["effective_sigma"], 0.09575245387500002
            )
            self.assertAlmostEqual(
                evidence["effective_sigma"],
                evidence["variance_weight"] * evidence["risk"],
            )
        starter_survival = artifact["priority_context"]["starter_survival"]
        self.assertEqual(set(starter_survival), {"home", "away"})
        for side in ("home", "away"):
            evidence = starter_survival[side]
            self.assertEqual(
                set(evidence),
                {"expected_outs", "exit_before_5", "uncertainty"},
            )
            self.assertTrue(
                all(
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                    for value in evidence.values()
                )
            )
            self.assertGreaterEqual(evidence["expected_outs"], 0.0)
            self.assertLessEqual(evidence["expected_outs"], 27.0)
            self.assertGreaterEqual(evidence["exit_before_5"], 0.0)
            self.assertLessEqual(evidence["exit_before_5"], 1.0)
            self.assertGreaterEqual(evidence["uncertainty"], 0.0)
            self.assertAlmostEqual(
                evidence["expected_outs"], 15.346153846153847
            )
            self.assertAlmostEqual(evidence["exit_before_5"], 0.25)
            self.assertAlmostEqual(evidence["uncertainty"], 0.7805269706572074)

    def test_replay_never_writes_shadow_enrollment(self):
        fixture = _SlateFixture(mode="replay", with_shadow_start=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(
            result["shadow"],
            {
                "eligible": False,
                "enrolled": False,
                "reason": "retrospective_replay",
            },
        )
        self.assertFalse((fixture.shadow_start_path.parent / "enrollment.jsonl").exists())

    def test_replay_uses_available_v1_for_comparison_without_shadow_epoch(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(artifact["comparison"]["authority"]["production"], "V1")
        self.assertEqual(result["shadow"]["reason"], "retrospective_replay")

    def test_prospective_without_shadow_epoch_still_compares_available_v1(self):
        fixture = _SlateFixture(with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(artifact["comparison"]["authority"]["production"], "V1")
        self.assertEqual(result["shadow"]["reason"], "shadow_start_unavailable")

    def test_missing_v1_keeps_comparison_authority_unavailable(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            artifact["comparison"]["authority"]["production"], "unavailable"
        )

    def test_prospective_shadow_enrollment_is_validated_and_idempotent(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(**fixture.arguments())

        self.assertEqual(first["shadow"]["reason"], "enrolled")
        self.assertEqual(second["shadow"], first["shadow"])
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_synthetic_prospective_compares_v1_without_shadow_writes(self):
        fixture = _SlateFixture(
            with_shadow_start=True,
            synthetic_evidence=True,
        )
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        game_result = result["games"]["20260721-AWAY-HOME-01"]
        artifact = json.loads(
            Path(game_result["artifact_path"]).read_text(encoding="utf-8")
        )
        expected_status = {
            "eligible": False,
            "enrolled": False,
            "reason": "input_not_prospective_eligible",
        }
        self.assertFalse(game_result["prospective_eligible"])
        self.assertEqual(game_result["shadow"], expected_status)
        self.assertEqual(result["shadow"], expected_status)
        self.assertEqual(
            artifact["comparison"]["authority"]["production"], "V1"
        )
        self.assertFalse(tuple(fixture.output_root.rglob("*.shadow.json")))
        self.assertFalse(
            (fixture.shadow_start_path.parent / "enrollment.jsonl").exists()
        )

    def test_nested_synthetic_marker_attack_creates_no_shadow_files(self):
        fixture = _SlateFixture(
            with_shadow_start=True,
            nested_synthetic_marker_only=True,
        )
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        game_result = result["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(game_result["status"], "blocked")
        self.assertEqual(game_result["error"]["type"], "LiveInputError")
        self.assertIn(
            "nested synthetic marker conflicts with top-level classification",
            game_result["error"]["message"],
        )
        self.assertFalse(game_result["prospective_eligible"])
        self.assertFalse(tuple(fixture.output_root.rglob("*.shadow.json")))
        self.assertFalse(
            (fixture.shadow_start_path.parent / "enrollment.jsonl").exists()
        )

    def test_visual_synthetic_marker_attack_creates_no_shadow_files(self):
        fixture = _SlateFixture(
            with_shadow_start=True,
            visual_nested_synthetic_marker_only=True,
        )
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        game_result = result["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(game_result["status"], "blocked")
        self.assertEqual(game_result["error"]["type"], "LiveInputError")
        self.assertIn("source_id=visual-01", game_result["error"]["message"])
        self.assertIn(
            "nested synthetic marker conflicts with top-level classification",
            game_result["error"]["message"],
        )
        self.assertFalse(tuple(fixture.output_root.rglob("*.shadow.json")))
        self.assertFalse(
            (fixture.shadow_start_path.parent / "enrollment.jsonl").exists()
        )

    def test_shadow_artifact_hash_is_reproducible_across_output_roots(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()
        second_output = fixture.root / "outputs-copy"
        second_report = fixture.root / "reports-copy"

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(
            **fixture.arguments(
                output_root=second_output,
                report_root=second_report,
            )
        )

        first_shadow = first["games"]["20260721-AWAY-HOME-01"]["shadow"]
        second_shadow = second["games"]["20260721-AWAY-HOME-01"]["shadow"]
        self.assertEqual(first_shadow["artifact_hash"], second_shadow["artifact_hash"])
        self.assertNotEqual(
            first_shadow["v2_artifact_path"], second_shadow["v2_artifact_path"]
        )
        for result, status in ((first, first_shadow), (second, second_shadow)):
            artifact = json.loads(
                Path(status["v2_artifact_path"]).read_text(encoding="utf-8")
            )
            self.assertNotIn("projection_artifact_path", artifact)
            self.assertEqual(
                artifact["projection_artifact_id"],
                "2026-07-21/20260721-AWAY-HOME-01.json",
            )
            projection_path = Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            )
            self.assertEqual(
                artifact["projection_artifact_hash"],
                _sha256(projection_path.read_bytes()),
            )
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_shadow_uses_canonical_compiled_threshold_hash(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        shadow = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["shadow"][
                    "v2_artifact_path"
                ]
            ).read_text()
        )
        self.assertEqual(
            shadow["threshold_snapshot_hash"], threshold_hash(fixture.thresholds)
        )

    def test_shadow_rejects_v1_threshold_hash_that_does_not_match_compiled(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(snapshot_hash="sha256:" + "9" * 64)

        with self.assertRaisesRegex(ShadowValidationError, "threshold snapshot"):
            project_live_slate(**fixture.arguments())

        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertFalse(ledger.exists())

    def test_shadow_hashes_empty_compiled_thresholds(self):
        fixture = _SlateFixture(with_shadow_start=True, with_thresholds=False)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        shadow = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["shadow"][
                    "v2_artifact_path"
                ]
            ).read_text()
        )
        self.assertEqual(shadow["threshold_snapshot_hash"], threshold_hash(None))
        self.assertTrue(result["shadow"]["enrolled"])

    def test_replay_blocks_post_pitch_v1_before_comparison(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(
            generated_at="2026-07-21T18:30:00+09:00",
            stored_at="2026-07-21T18:30:01+09:00",
        )

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(
            result["games"]["20260721-AWAY-HOME-01"]["error"]["type"],
            "LiveInputError",
        )

    def test_all_v1_freshness_timestamps_are_strictly_pregame_kst(self):
        cases = (
            ("replay", False, "captured_at", "2026-07-21T18:30:00+09:00"),
            ("prospective", False, "generated_at", "2026-07-21T09:00:00Z"),
            ("prospective", True, "stored_at", "2026-07-21T18:30:00+09:00"),
        )
        for mode, with_epoch, field, value in cases:
            with self.subTest(mode=mode, with_epoch=with_epoch, field=field):
                fixture = _SlateFixture(
                    mode=mode,
                    with_shadow_start=with_epoch,
                    with_v1_root=True,
                )
                self.addCleanup(fixture.cleanup)
                path = fixture.write_v1_input()
                payload = json.loads(path.read_text(encoding="utf-8"))
                if field == "stored_at":
                    payload["artifact_store"][field] = value
                else:
                    payload.setdefault("freshness", {})[field] = value
                path.write_bytes(_json_bytes(payload))

                result = project_live_slate(**fixture.arguments())

                self.assertEqual(
                    (result["projected"], result["blocked"]),
                    (0, 1),
                )
                self.assertEqual(
                    result["games"]["20260721-AWAY-HOME-01"]["error"]["type"],
                    "LiveInputError",
                )

    def test_replay_strictly_rejects_nonfinite_and_duplicate_v1_json(self):
        for corruption in ("nonfinite", "duplicate"):
            with self.subTest(corruption=corruption):
                fixture = _SlateFixture(mode="replay", with_v1_root=True)
                self.addCleanup(fixture.cleanup)
                path = fixture.write_v1_input(
                    numeric={"win_probability": float("nan")}
                    if corruption == "nonfinite"
                    else None
                )
                if corruption == "duplicate":
                    marker = '"game_id":"20260721-AWAY-HOME-01"'
                    body = path.read_text(encoding="utf-8")
                    path.write_text(
                        body.replace(marker, marker + "," + marker, 1),
                        encoding="utf-8",
                    )

                result = project_live_slate(**fixture.arguments())

                self.assertEqual((result["projected"], result["blocked"]), (0, 1))

    def test_v1_team_identity_mismatch_is_a_game_local_block(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(side="OTHER")

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(
            result["games"]["20260721-AWAY-HOME-01"]["error"]["type"],
            "IdentityError",
        )

    def test_bad_v1_capture_blocks_one_game_while_good_game_enrolls(self):
        fixture = _SlateFixture(second_game=True, with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(game_id="20260721-AWAY-HOME-01")
        fixture.write_v1_input(
            game_id="20260721-AWAY-HOME-02",
            freeze_hash="sha256:" + "9" * 64,
        )

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (1, 1))
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_corrupt_enrollment_ledger_remains_slate_fatal(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        ledger.write_text("not-json\n", encoding="utf-8")

        with self.assertRaisesRegex(ShadowValidationError, "ledger"):
            project_live_slate(**fixture.arguments())

    def test_fitted_file_is_read_once_as_one_immutable_snapshot(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        original_read_bytes = Path.read_bytes
        first = fixture.fitted_path.read_bytes()
        replacement = _json_bytes(fitted_artifact(starter_outs=16.0))
        reads = 0

        def replace_after_first(path):
            nonlocal reads
            if path == fixture.fitted_path:
                reads += 1
                return first if reads == 1 else replacement
            return original_read_bytes(path)

        with patch.object(Path, "read_bytes", replace_after_first):
            result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text()
        )
        self.assertEqual(reads, 1)
        self.assertEqual(
            artifact["provenance"]["fitted_artifact_revision"], _sha256(first)
        )

    def test_manifest_and_config_each_use_one_bytes_snapshot_for_parse_and_hash(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        original_read_bytes = Path.read_bytes
        original_read_text = Path.read_text
        snapshots = {
            fixture.manifest_path: fixture.manifest_path.read_bytes(),
            fixture.config_path: fixture.config_path.read_bytes(),
        }
        reads = {path: 0 for path in snapshots}

        def snapshot_once(path):
            if path in snapshots:
                reads[path] += 1
                if reads[path] > 1:
                    return b"not valid after replacement"
                return snapshots[path]
            return original_read_bytes(path)

        def forbid_text_reread(path, *args, **kwargs):
            if path == fixture.config_path:
                raise AssertionError("config must load from its bytes snapshot")
            return original_read_text(path, *args, **kwargs)

        with patch.object(Path, "read_bytes", snapshot_once), patch.object(
            Path, "read_text", forbid_text_reread
        ):
            result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text()
        )
        self.assertEqual(reads, {path: 1 for path in snapshots})
        self.assertEqual(
            artifact["provenance"]["manifest_hash"],
            _sha256(snapshots[fixture.manifest_path]),
        )
        self.assertEqual(
            artifact["provenance"]["config_hash"],
            _sha256(snapshots[fixture.config_path]),
        )

    def test_output_and_report_roots_must_not_overlap(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)

        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(
                **fixture.arguments(report_root=fixture.output_root / "reports")
            )
        self.assertEqual(list(fixture.output_root.iterdir()), [])

    def test_output_shadow_and_v1_roots_are_pairwise_separate_before_writes(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        shadow_root = fixture.shadow_start_path.parent

        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(
                **fixture.arguments(output_root=shadow_root)
            )
        self.assertFalse((shadow_root / "2026-07-21").exists())

        nested_v1 = fixture.output_root / "v1"
        nested_v1.mkdir()
        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(**fixture.arguments(v1_root=nested_v1))
        self.assertFalse((fixture.output_root / "2026-07-21").exists())

    def test_symlink_alias_between_input_and_output_roots_is_rejected(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        alias = fixture.root / "v1-output-alias"
        alias.symlink_to(fixture.output_root, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(**fixture.arguments(v1_root=alias))

        self.assertEqual(list(fixture.output_root.iterdir()), [])

    def test_writable_lexical_roots_reject_symlinks(self):
        for root_name in ("output", "report", "shadow"):
            with self.subTest(root=root_name):
                fixture = _SlateFixture(with_shadow_start=root_name == "shadow")
                self.addCleanup(fixture.cleanup)
                arguments = fixture.arguments()
                if root_name == "shadow":
                    real_root = fixture.shadow_start_path.parent
                    alias = fixture.root / "shadow-alias"
                    alias.symlink_to(real_root, target_is_directory=True)
                    arguments["shadow_start_path"] = alias / "shadow-start.json"
                else:
                    real_root = (
                        fixture.output_root
                        if root_name == "output"
                        else fixture.report_root
                    )
                    alias = fixture.root / f"{root_name}-alias"
                    alias.symlink_to(real_root, target_is_directory=True)
                    arguments[f"{root_name}_root"] = alias

                with self.assertRaisesRegex(ValueError, "symlink"):
                    project_live_slate(**arguments)

    def test_output_root_replacement_after_pin_cannot_redirect_artifacts(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        pinned_output = fixture.root / "pinned-output"
        outside = fixture.root / "outside-output"
        real_write = live_pipeline._write_immutable
        swapped = False

        def swap_then_write(root, directory, filename, value):
            nonlocal swapped
            if not swapped:
                swapped = True
                fixture.output_root.rename(pinned_output)
                outside.mkdir()
                fixture.output_root.symlink_to(outside, target_is_directory=True)
            return real_write(root, directory, filename, value)

        with patch(
            "analysis_tools.model_v2.live_pipeline._write_immutable",
            swap_then_write,
        ):
            with self.assertRaisesRegex(OSError, "root.*replaced"):
                project_live_slate(**fixture.arguments())

        self.assertTrue(swapped)
        self.assertFalse((outside / "2026-07-21").exists())

    def test_shadow_root_replacement_after_pin_cannot_redirect_epoch_or_ledger(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()
        shadow_root = fixture.shadow_start_path.parent
        pinned_shadow = fixture.root / "pinned-shadow"
        outside = fixture.root / "outside-shadow"
        epoch_bytes = fixture.shadow_start_path.read_bytes()
        real_load = live_pipeline.load_shadow_start
        swapped = False

        def swap_then_load(path, **kwargs):
            nonlocal swapped
            if not swapped:
                swapped = True
                shadow_root.rename(pinned_shadow)
                outside.mkdir()
                (outside / "shadow-start.json").write_bytes(epoch_bytes)
                shadow_root.symlink_to(outside, target_is_directory=True)
            return real_load(path, **kwargs)

        with patch(
            "analysis_tools.model_v2.live_pipeline.load_shadow_start",
            swap_then_load,
        ):
            with self.assertRaisesRegex(OSError, "root.*replaced"):
                project_live_slate(**fixture.arguments())

        self.assertFalse((outside / "enrollment.jsonl").exists())
        self.assertFalse(list(outside.glob("*.shadow.json")))

    def test_symlinked_output_descendant_is_rejected_without_outside_write(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        outside = fixture.root / "outside-descendant"
        outside.mkdir()
        (fixture.output_root / "2026-07-21").symlink_to(
            outside, target_is_directory=True
        )

        with self.assertRaises(OSError):
            project_live_slate(**fixture.arguments())

        self.assertEqual(list(outside.iterdir()), [])

    def test_pinned_root_descriptors_close_on_success_and_error(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                fixture = _SlateFixture(with_shadow_start=True)
                self.addCleanup(fixture.cleanup)
                fixture.write_v1_input()
                roots = {
                    fixture.output_root.resolve(): "output",
                    fixture.report_root.resolve(): "report",
                    fixture.shadow_start_path.parent.resolve(): "shadow",
                }
                opened = {}
                real_open = os.open

                if fail:
                    outside = fixture.root / "fd-error-outside"
                    outside.mkdir()
                    (fixture.output_root / "2026-07-21").symlink_to(
                        outside, target_is_directory=True
                    )

                def record_root_open(path, flags, *args, dir_fd=None, **kwargs):
                    descriptor = real_open(
                        path, flags, *args, dir_fd=dir_fd, **kwargs
                    )
                    if dir_fd is None and flags & os.O_DIRECTORY:
                        candidate = Path(path)
                        if candidate in roots:
                            opened[roots[candidate]] = descriptor
                    return descriptor

                with patch(
                    "analysis_tools.model_v2.live_pipeline.os.open",
                    record_root_open,
                ):
                    if fail:
                        with self.assertRaises(OSError):
                            project_live_slate(**fixture.arguments())
                    else:
                        project_live_slate(**fixture.arguments())

                self.assertEqual(set(opened), {"output", "report", "shadow"})
                for descriptor in opened.values():
                    with self.assertRaises(OSError):
                        os.fstat(descriptor)

    def test_shadow_identity_failure_blocks_before_projection_publication(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(
            scheduled_first_pitch="2026-07-21T19:30:00+09:00"
        )

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(artifact["status"], "blocked")
        self.assertFalse((fixture.shadow_start_path.parent / "enrollment.jsonl").exists())

    def test_missing_thresholds_preserves_baseball_as_market_partial(self):
        fixture = _SlateFixture(with_thresholds=False)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(
            (result["projected"], result["blocked"], result["market_partial"]),
            (1, 0, 1),
        )
        self.assertEqual(
            result["games"]["20260721-AWAY-HOME-01"]["market_status"],
            "unavailable",
        )
        self.assertTrue(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).is_file()
        )


if __name__ == "__main__":
    unittest.main()
