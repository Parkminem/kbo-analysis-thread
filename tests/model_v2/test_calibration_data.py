from concurrent.futures import ThreadPoolExecutor
import base64
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import stat
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from io import StringIO
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

import analysis_tools.model_v2.calibration_data as calibration_data_module
import analysis_tools.model_v2.training_data as training_data_module
from analysis_tools.model_v2.cli import main as model_v2_main
from analysis_tools.model_v2.first_five_calibration import (
    calibration_builder_revision as first_five_calibration_builder_revision,
)
from analysis_tools.model_v2.calibration_data import (
    CALIBRATION_LOGICAL_SCHEMA_VERSION,
    LEGACY_CALIBRATION_LOGICAL_SCHEMA_HASH,
    LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION,
    RUN_CONVERSION_MINIMUM_TRAINING_ROWS,
    INITIAL_TRAINING_WINDOW,
    INITIAL_VALIDATION_WINDOW,
    CalibrationCohort,
    CalibrationCoverage,
    CalibrationGeneration,
    ConversionSupportTrainingRow,
    ConversionSupportTrainingRowV1,
    FirstFiveTrainingRow,
    HandoffTrainingRow,
    HistoricalConversionEvidence,
    build_calibration_cohort,
    build_calibration_generation,
    calibration_row_from_dict,
    inspect_calibration_coverage,
    _load_handoff_labels,
    _load_frozen_publication_evidence,
    _read_official_handoff_result,
    publish_calibration_generation as _publish_calibration_generation,
    resolve_training_pointer,
    _run_calibration_preflight,
    validate_calibration_generation,
)
from analysis_tools.model_v2.training_data import (
    NormalizedHandoffLabel,
    build_training_rows,
    load_normalized_history,
    write_training_dataset,
)
from analysis_tools.model_v2.training_store import TrainingStoreError
from analysis_tools.model_v2.sources import SourceSnapshotCache
from analysis_tools.model_v2.schemas import PostgameArtifact
from analysis_tools.model_v2.snapshots import ArtifactStore
from analysis_tools.pregame_pipeline.bundle import build_frozen_bundle
from tests.model_v2.live_test_support import fitted_artifact, write_artifact
from tests.pregame_pipeline.support import make_minimal_bundle_inputs


KST = timezone(timedelta(hours=9))
SOURCE_HASH = "sha256:" + "1" * 64
FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "historical_games.jsonl"
_UNSET_PARK_ANCHORS = object()
FIRST_FIVE_REVISION = first_five_calibration_builder_revision(require_clean=False)


def publish_calibration_generation(
    generation,
    output_root,
    *,
    builder_revision,
    first_five_park_anchors=_UNSET_PARK_ANCHORS,
    update_current=False,
):
    if first_five_park_anchors is _UNSET_PARK_ANCHORS:
        if generation.verified_first_five_park_anchors:
            raise AssertionError(
                "park-bearing publication test must supply an independent anchor"
            )
        first_five_park_anchors = {}
    return _publish_calibration_generation(
        generation,
        output_root,
        builder_revision=builder_revision,
        first_five_park_anchors=first_five_park_anchors,
        update_current=update_current,
    )


def _json_bytes(value):
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        + "\n"
    ).encode()


def _transaction_blob(value):
    if value is None:
        return None
    return {
        "content_base64": base64.b64encode(value).decode("ascii"),
        "sha256": "sha256:" + hashlib.sha256(value).hexdigest(),
    }


def _reseal_frozen_publication(final: Path):
    bundle = final / "v2-input"
    nested = tuple(
        line.split("  ", 1)[1]
        for line in (bundle / "SHA256SUMS").read_text(
            encoding="ascii"
        ).splitlines()
        if line and line.split("  ", 1)[1] != "SHA256SUMS"
    )
    (bundle / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256((bundle / name).read_bytes()).hexdigest()}  {name}\n"
            for name in sorted(nested)
        ),
        encoding="ascii",
    )
    build_path = final / "PUBLICATION-BUILD.json"
    build = json.loads(build_path.read_text(encoding="utf-8"))
    artifact_files = [
        path
        for path in final.rglob("*")
        if path.is_file()
        and path.parent != final
        or path.name == "pipeline-run.json"
    ]
    build["artifact_checksums"] = {
        path.relative_to(final).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(artifact_files)
    }
    build_path.write_bytes(_json_bytes(build))
    checksum_files = [
        path
        for path in final.rglob("*")
        if path.is_file()
        and not (path.parent == final and path.name in {"FINALIZED", "SHA256SUMS"})
    ]
    (final / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  "
            f"{path.relative_to(final).as_posix()}\n"
            for path in sorted(checksum_files)
        ),
        encoding="ascii",
    )


def _reidentify_calibration_after_base_tamper(
    output_root: Path,
    generation_path: Path,
    filename: str,
) -> Path:
    base_manifest_path = generation_path / "base-training-manifest-v3.json"
    base_manifest = json.loads(base_manifest_path.read_text(encoding="utf-8"))
    digest = "sha256:" + hashlib.sha256(
        (generation_path / filename).read_bytes()
    ).hexdigest()
    base_manifest["file_hashes"][filename] = digest
    base_bytes = _json_bytes(base_manifest)
    base_manifest_path.write_bytes(base_bytes)

    manifest_path = generation_path / "calibration-training-manifest-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["file_hashes"][filename] = digest
    manifest["file_hashes"][base_manifest_path.name] = (
        "sha256:" + hashlib.sha256(base_bytes).hexdigest()
    )
    manifest["rebuilt_training_manifest_hash"] = manifest["file_hashes"][
        base_manifest_path.name
    ]
    identity = {key: value for key, value in manifest.items() if key != "generation_id"}
    manifest["generation_id"] = "g-" + hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    manifest_bytes = _json_bytes(manifest)
    manifest_path.write_bytes(manifest_bytes)
    replacement = generation_path.with_name(manifest["generation_id"])
    generation_path.rename(replacement)
    (output_root / "current").write_bytes(_json_bytes({
        "generation_id": manifest["generation_id"],
        "manifest_hash": "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
    }))
    return output_root / "current"


def _reidentify_calibration_after_table_tamper(
    output_root: Path,
    generation_path: Path,
    filename: str,
) -> Path:
    manifest_path = generation_path / "calibration-training-manifest-v1.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["file_hashes"][filename] = (
        "sha256:" + hashlib.sha256((generation_path / filename).read_bytes()).hexdigest()
    )
    if "file_row_groups" in manifest:
        manifest["file_row_groups"][filename] = pq.ParquetFile(
            generation_path / filename
        ).num_row_groups
    family_by_file = {
        value: key for key, value in calibration_data_module._CALIBRATION_FILES.items()
    }
    family = family_by_file[filename]
    manifest["row_counts"][family] = pq.read_table(
        generation_path / filename
    ).num_rows
    rows = []
    for table_path in calibration_data_module._CALIBRATION_FILES.values():
        rows.extend(
            calibration_data_module.calibration_row_from_dict(value)
            for value in pq.read_table(generation_path / table_path).to_pylist()
        )
    coverage_generation = CalibrationGeneration(
        manifest["source_generation_id"],
        manifest["source_manifest_hash"],
        manifest["source_logical_schema_hash"],
        None,
        tuple(sorted(
            (row for row in rows if isinstance(row, FirstFiveTrainingRow)),
            key=calibration_data_module._row_sort_key,
        )),
        tuple(sorted(
            (row for row in rows if isinstance(row, HandoffTrainingRow)),
            key=calibration_data_module._row_sort_key,
        )),
        tuple(sorted(
            (row for row in rows if isinstance(row, ConversionSupportTrainingRow)),
            key=calibration_data_module._row_sort_key,
        )),
    )
    coverage = inspect_calibration_coverage(coverage_generation)
    manifest["exclusions"] = coverage.exclusions
    manifest["family_statuses"] = coverage.family_statuses
    manifest["coverage_hash"] = calibration_data_module.canonical_json_hash(
        coverage.to_dict()
    )
    base_manifest = json.loads(
        (generation_path / "base-training-manifest-v3.json").read_text(
            encoding="utf-8"
        )
    )
    manifest["source_sha256"] = sorted({
        *base_manifest["source_hashes"],
        *(source for row in rows for source in row.source_sha256),
    })
    identity = {key: value for key, value in manifest.items() if key != "generation_id"}
    manifest["generation_id"] = "g-" + hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    manifest_bytes = _json_bytes(manifest)
    manifest_path.write_bytes(manifest_bytes)
    replacement = generation_path.with_name(manifest["generation_id"])
    generation_path.rename(replacement)
    (output_root / "current").write_bytes(_json_bytes({
        "generation_id": manifest["generation_id"],
        "manifest_hash": "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
    }))
    return output_root / "current"


def _downgrade_calibration_publication_to_v1(publication):
    generation_path = publication.manifest_path.parent
    current_name = calibration_data_module._CALIBRATION_FILES[
        "conversion-support-training"
    ]
    legacy_name = calibration_data_module._LEGACY_CALIBRATION_FILES[
        "conversion-support-training"
    ]
    current_path = generation_path / current_name
    exact_fields = {
        "traffic_lift",
        "traffic_lift_opportunities",
        "damage_lift",
        "damage_lift_opportunities",
        "conversion_lift",
        "conversion_lift_opportunities",
        "top_six_extra_base_hit_prior",
        "top_six_adjacency_prior",
        "ground_ball_double_play_prior",
        "runner_advancement_prior",
    }
    legacy_values = []
    for value in pq.read_table(current_path).to_pylist():
        legacy = {key: item for key, item in value.items() if key not in exact_fields}
        legacy["schema_version"] = "conversion-support-training-row.v1"
        legacy_values.append(legacy)
    legacy_schema = calibration_data_module._calibration_arrow_schemas(
        LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION
    )["conversion-support-training"]
    pq.write_table(
        pa.Table.from_pylist(legacy_values, schema=legacy_schema),
        generation_path / legacy_name,
        version="2.6",
        compression="zstd",
        use_dictionary=False,
        write_statistics=False,
        data_page_version="1.0",
    )
    current_path.unlink()

    manifest_path = publication.manifest_path
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["logical_schema_version"] = LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION
    manifest["logical_schema_hash"] = LEGACY_CALIBRATION_LOGICAL_SCHEMA_HASH
    manifest["file_hashes"].pop(current_name)
    manifest["file_hashes"][legacy_name] = (
        "sha256:"
        + hashlib.sha256((generation_path / legacy_name).read_bytes()).hexdigest()
    )
    manifest["file_row_groups"].pop(current_name)
    manifest["file_row_groups"][legacy_name] = pq.ParquetFile(
        generation_path / legacy_name
    ).num_row_groups
    manifest["table_schema_hashes"].pop(current_name)
    manifest["table_schema_hashes"][legacy_name] = (
        calibration_data_module._schema_hash(legacy_schema)
    )

    rows = []
    for table_path in calibration_data_module._LEGACY_CALIBRATION_FILES.values():
        rows.extend(
            calibration_row_from_dict(value)
            for value in pq.read_table(generation_path / table_path).to_pylist()
        )
    coverage_generation = CalibrationGeneration(
        manifest["source_generation_id"],
        manifest["source_manifest_hash"],
        manifest["source_logical_schema_hash"],
        None,
        tuple(row for row in rows if type(row) is FirstFiveTrainingRow),
        tuple(row for row in rows if type(row) is HandoffTrainingRow),
        tuple(row for row in rows if type(row) is ConversionSupportTrainingRowV1),
        logical_schema_version=LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION,
    )
    coverage = inspect_calibration_coverage(coverage_generation)
    manifest["exclusions"] = coverage.exclusions
    manifest["family_statuses"] = coverage.family_statuses
    manifest["coverage_hash"] = calibration_data_module.canonical_json_hash(
        coverage.to_dict()
    )
    identity = {key: value for key, value in manifest.items() if key != "generation_id"}
    manifest["generation_id"] = "g-" + hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    manifest_bytes = _json_bytes(manifest)
    manifest_path.write_bytes(manifest_bytes)
    replacement = generation_path.with_name(manifest["generation_id"])
    generation_path.rename(replacement)
    return replacement / manifest_path.name, replacement / legacy_name


def _reidentify_calibration_manifest(
    output_root: Path,
    generation_path: Path,
    manifest: dict,
) -> Path:
    manifest_path = generation_path / "calibration-training-manifest-v1.json"
    identity = {key: value for key, value in manifest.items() if key != "generation_id"}
    manifest["generation_id"] = "g-" + hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    manifest_bytes = _json_bytes(manifest)
    manifest_path.write_bytes(manifest_bytes)
    replacement = generation_path.with_name(manifest["generation_id"])
    generation_path.rename(replacement)
    (output_root / "current").write_bytes(_json_bytes({
        "generation_id": manifest["generation_id"],
        "manifest_hash": "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
    }))
    return output_root / "current"


def _rebind_live_bundle(bundle_root: Path) -> str:
    checksum_names = [
        line.split("  ", 1)[1]
        for line in (bundle_root / "SHA256SUMS").read_text(
            encoding="ascii"
        ).splitlines()
        if line
    ]
    payload_names = sorted(
        name for name in checksum_names if name != "manifest.json"
    )
    file_hashes = {
        name: "sha256:" + hashlib.sha256(
            (bundle_root / name).read_bytes()
        ).hexdigest()
        for name in payload_names
    }
    manifest_path = bundle_root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for source in manifest["sources"]:
        source["sha256"] = file_hashes[source["path"]]
    manifest_bytes = _json_bytes(manifest)
    manifest_path.write_bytes(manifest_bytes)
    all_hashes = {
        **file_hashes,
        "manifest.json": "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
    }
    (bundle_root / "SHA256SUMS").write_text(
        "".join(
            f"{digest.removeprefix('sha256:')}  {name}\n"
            for name, digest in sorted(all_hashes.items())
        ),
        encoding="ascii",
    )
    pairs = sorted(file_hashes.items())
    return "sha256:" + hashlib.sha256(_json_bytes(pairs)).hexdigest()


def _write_compilable_bridge_publication(
    root: Path,
    game,
    *,
    additional_games=(),
    mutate_inputs=None,
    mutate_bundle=None,
):
    games = (game, *additional_games)
    if any(candidate.game_date != game.game_date for candidate in games):
        raise ValueError("fixture games must share one date")
    earliest_pitch = min(candidate.scheduled_first_pitch for candidate in games)
    final = root / game.game_date.isoformat() / "final"
    bundle_root = final / "v2-input"
    captured_at = earliest_pitch - timedelta(hours=2)
    generated_at = earliest_pitch - timedelta(hours=1)
    inputs = make_minimal_bundle_inputs(game.game_date.isoformat(), root / "inputs")
    source_game = inputs.final_slate.games[0]
    away = replace(
        source_game.away,
        team_id=game.away_team_id,
        team_name=game.away_team_id,
    )
    home = replace(
        source_game.home,
        team_id=game.home_team_id,
        team_name=game.home_team_id,
    )
    frozen_games = tuple(
        replace(
            source_game,
            game_id=candidate.game_id,
            away=away,
            home=home,
            scheduled_first_pitch=candidate.scheduled_first_pitch,
        )
        for candidate in games
    )
    fitted = fitted_artifact()
    for name in ("generated_at", "fitted_at"):
        fitted[name] = earliest_pitch - timedelta(days=10)
    fitted["training_started_at"] = earliest_pitch - timedelta(days=100)
    fitted["training_ended_at"] = earliest_pitch - timedelta(days=20)
    fitted_path = write_artifact(root / "inputs" / "historical-fitted.json", fitted)

    def remap_profiles(values):
        result = {}
        for player_id, raw in values.items():
            profile = dict(raw)
            profile.pop("pitch_responses", None)
            profile.pop("velocity_responses", None)
            profile.update({
                "team_id": (
                    game.away_team_id
                    if player_id.startswith("AWAY-")
                    else game.home_team_id
                ),
                "observed_pa": 100,
                "source": "historical fixture",
                "stabilization": {
                    "method": "fixture",
                    "prior_opportunities": 40,
                },
            })
            result[player_id] = profile
        return result

    source_records = tuple(
        replace(
            record,
            observed_at=captured_at,
            statistics_through=game.game_date - timedelta(days=1),
        )
        for record in inputs.source_records
    )
    old_game_id = source_game.game_id
    threshold = {
        **inputs.thresholds[old_game_id],
        "full_game_handicap": {
            **inputs.thresholds[old_game_id]["full_game_handicap"],
            "team_id": game.home_team_id,
        },
        "side": {
            **inputs.thresholds[old_game_id]["side"],
            "team_id": game.home_team_id,
        },
    }
    inputs = replace(
        inputs,
        final_slate=replace(
            inputs.final_slate,
            game_date=game.game_date,
            captured_at=captured_at,
            games=frozen_games,
        ),
        hitter_profiles=remap_profiles(inputs.hitter_profiles),
        starter_profiles={
            player_id: {
                **profile,
                "team_id": (
                    game.away_team_id
                    if player_id.startswith("AWAY-")
                    else game.home_team_id
                ),
            }
            for player_id, profile in inputs.starter_profiles.items()
        },
        bullpen_profiles={
            game.away_team_id: {
                **inputs.bullpen_profiles["AWAY"],
                "team_id": game.away_team_id,
                "as_of": (game.scheduled_first_pitch - timedelta(days=1)).isoformat(),
            },
            game.home_team_id: {
                **inputs.bullpen_profiles["HOME"],
                "team_id": game.home_team_id,
                "as_of": (game.scheduled_first_pitch - timedelta(days=1)).isoformat(),
            },
        },
        batting_cycles={
            game.away_team_id: {
                **inputs.batting_cycles["AWAY"],
                "team_id": game.away_team_id,
                "as_of": (game.scheduled_first_pitch - timedelta(days=1)).isoformat(),
            },
            game.home_team_id: {
                **inputs.batting_cycles["HOME"],
                "team_id": game.home_team_id,
                "as_of": (game.scheduled_first_pitch - timedelta(days=1)).isoformat(),
            },
        },
        contexts={
            candidate.game_id: {
                **inputs.contexts[old_game_id],
                "first_pitch": candidate.scheduled_first_pitch.isoformat(),
            }
            for candidate in games
        },
        thresholds={candidate.game_id: threshold for candidate in games},
        market_authority={
            candidate.game_id: inputs.market_authority[old_game_id]
            for candidate in games
        },
        source_records=source_records,
        fitted_path=fitted_path,
    )
    if mutate_inputs is not None:
        mutate_inputs(inputs)
    bundle = build_frozen_bundle(inputs, bundle_root, clock=lambda: generated_at)
    frozen_input_hash = bundle.frozen_input_hash
    if mutate_bundle is not None:
        mutate_bundle(bundle_root)
        frozen_input_hash = _rebind_live_bundle(bundle_root)
    runtime = final / "sources" / "runtime"
    runtime.mkdir(parents=True)
    config_path = runtime / "config-snapshot.yaml"
    config_path.write_bytes(
        (Path(__file__).parents[2] / "config" / "model_v2.yaml").read_bytes()
    )
    fitted_snapshot = runtime / "fitted-artifact.json"
    shutil.copyfile(fitted_path, fitted_snapshot)
    input_contract = {
        "run_id": "run-bridge-fixture",
        "game_date": game.game_date.isoformat(),
        "frozen_input_hash": frozen_input_hash,
        "source_tree_hash": "sha256:" + "d" * 64,
        "v1_capture_hashes": {},
        "fitted_artifact_hash": "sha256:" + hashlib.sha256(
            fitted_snapshot.read_bytes()
        ).hexdigest(),
        "config_hash": "sha256:" + hashlib.sha256(
            config_path.read_bytes()
        ).hexdigest(),
    }
    build_key = hashlib.sha256(_json_bytes(input_contract)).hexdigest()
    published_at = earliest_pitch - timedelta(minutes=5)
    (final / "pipeline-run.json").write_bytes(_json_bytes({
        "schema_version": "pregame-pipeline-run.v1",
        "status": "complete",
        "run_id": input_contract["run_id"],
        "game_date": game.game_date.isoformat(),
        "staging_root": str(final),
        "publication": {
            "published_at": published_at.isoformat(),
            "immutable_root": f"data/pregame/{game.game_date.isoformat()}/final",
            "frozen_input_hash": input_contract["frozen_input_hash"],
            "build_key": build_key,
            "build_input_hash": "sha256:" + build_key,
            "source_tree_hash": input_contract["source_tree_hash"],
            "v1_capture_hashes": {},
            "fitted_artifact_hash": input_contract["fitted_artifact_hash"],
            "config_hash": input_contract["config_hash"],
        },
    }))
    artifacts = {
        path.relative_to(final).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(final.rglob("*"))
        if path.is_file()
    }
    (final / "PUBLICATION-BUILD.json").write_bytes(_json_bytes({
        "schema_version": "pregame-publication-build.v1",
        "build_key": build_key,
        "inputs": input_contract,
        "artifact_checksums": artifacts,
    }))
    (final / "FINALIZED").write_bytes(_json_bytes({
        "schema_version": "pregame-final-marker.v1",
        "run_id": input_contract["run_id"],
        "game_date": game.game_date.isoformat(),
        "published_at": published_at.isoformat(),
    }))
    checksummed = [
        path for path in final.rglob("*")
        if path.is_file()
        and not (path.parent == final and path.name in {"FINALIZED", "SHA256SUMS"})
    ]
    (final / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  "
            f"{path.relative_to(final).as_posix()}\n"
            for path in sorted(checksummed)
        ),
        encoding="ascii",
    )
    return final


def _write_official_postgame(root: Path, game):
    segments = {
        (row.team_id, row.segment_id): row for row in game.team_segments
    }
    away_first = segments[(game.away_team_id, "first_five")].runs
    home_first = segments[(game.home_team_id, "first_five")].runs
    away_full = segments[(game.away_team_id, "full_game")].runs
    home_full = segments[(game.home_team_id, "full_game")].runs
    inning_scores = [
        {"inning": inning, "away": 0, "home": 0}
        for inning in range(1, 10)
    ]
    inning_scores[0].update(away=away_first, home=home_first)
    inning_scores[5].update(
        away=away_full - away_first,
        home=home_full - home_first,
    )
    starters = [pitcher for pitcher in game.pitchers if pitcher.starter]
    starter_lines = [{
        "player_id": pitcher.source_player_id,
        "team_id": pitcher.team_id,
        "outs": pitcher.outs,
        "batters_faced": pitcher.batters_faced,
        "pitches": pitcher.pitches,
        "hits": pitcher.hits,
        "doubles": 0,
        "triples": 0,
        "home_runs": pitcher.home_runs,
        "walks": pitcher.walks,
        "hit_by_pitch": pitcher.hit_by_pitch,
        "strikeouts": pitcher.strikeouts,
        "runs": pitcher.runs,
    } for pitcher in starters]
    reliever_lines = [{
        "player_id": f"{pitcher.team_id}-official-relief",
        "team_id": pitcher.team_id,
        "role": "RELIEF",
        "entry_inning": max(1, pitcher.outs // 3 + 1),
        "outs": 27 - pitcher.outs,
        "pitches": 40,
        "inherited_runners": 0,
        "runs": 1,
    } for pitcher in starters]
    team_lines = []
    for team_id in (game.away_team_id, game.home_team_id):
        row = segments[(team_id, "full_game")]
        team_lines.append({
            "team_id": team_id,
            "hits": row.hits,
            "walks": row.walks,
            "hit_by_pitch": row.hit_by_pitch,
            "extra_base_hits": row.extra_base_hits,
            "home_runs": row.home_runs,
            "grounded_into_double_plays": row.gdp,
            "left_on_base": row.lob,
            "stolen_bases": 0,
            "caught_stealing": 0,
            "errors": 0,
            "runs": row.runs,
        })
    payload = {
        "schema_version": "2.0",
        "model_version": "kbo-v2.0.0",
        "game_id": game.game_id,
        "home_team": {"team_id": game.home_team_id, "name": game.home_team_id},
        "away_team": {"team_id": game.away_team_id, "name": game.away_team_id},
        "official_status": "FINAL",
        "completed_at": game.label_available_at,
        "final_score": {"home": home_full, "away": away_full},
        "first_five_score": {"home": home_first, "away": away_first},
        "inning_scores": inning_scores,
        "starter_lines": starter_lines,
        "reliever_lines": reliever_lines,
        "team_lines": team_lines,
        "base_runs": [
            {"team_id": game.away_team_id, "value": float(away_full)},
            {"team_id": game.home_team_id, "value": float(home_full)},
        ],
        "re24": [
            {"team_id": game.away_team_id, "value": 0.5},
            {"team_id": game.home_team_id, "value": -0.5},
        ],
        "exclusion_reasons": [],
        "source_snapshots": [{
            "source_name": "official-fixture",
            "source_url": "https://example.test/official",
            "sha256": game.source_hashes[0],
            "captured_at": game.label_available_at,
        }],
        "reference_stats_revision": "sha256:" + "7" * 64,
    }
    artifact = PostgameArtifact.model_validate(payload)
    return ArtifactStore(root, clock=lambda: game.label_available_at).write(
        "postgame", artifact,
    )


def first_five_row(game_date=date(2025, 12, 31), **changes):
    first_pitch = datetime.combine(game_date, datetime.min.time(), KST) + timedelta(hours=18)
    values = {
        "schema_version": "first-five-training-row.v1",
        "game_id": f"{game_date:%Y%m%d}-LG-HH",
        "game_date": game_date,
        "scheduled_first_pitch": first_pitch,
        "source_sha256": (SOURCE_HASH,),
        "feature_as_of": first_pitch - timedelta(hours=1),
        "label_as_of": first_pitch + timedelta(hours=5),
        "exclusion_reasons": (),
        "team_id": "LG",
        "first_five_runs": 2,
        "full_game_runs": 4,
        "park_id": None,
        "starter_entry_band": "5",
    }
    values.update(changes)
    return FirstFiveTrainingRow(**values)


def handoff_row(game_date=date(2025, 12, 31), **changes):
    first_pitch = datetime.combine(game_date, datetime.min.time(), KST) + timedelta(hours=18)
    values = {
        "schema_version": "handoff-training-row.v1",
        "game_id": f"{game_date:%Y%m%d}-LG-HH",
        "game_date": game_date,
        "scheduled_first_pitch": first_pitch,
        "source_sha256": (SOURCE_HASH,),
        "feature_as_of": first_pitch - timedelta(hours=1),
        "label_as_of": first_pitch + timedelta(hours=5),
        "exclusion_reasons": (),
        "pitching_team_id": "LG",
        "starter_outs": 12,
        "bridge_outs": 3,
        "official_bridge_runs": 2,
        "base_bridge_expected_runs": 0.7,
    }
    values.update(changes)
    return HandoffTrainingRow(**values)


def conversion_row(game_date=date(2025, 12, 31), **changes):
    first_pitch = datetime.combine(game_date, datetime.min.time(), KST) + timedelta(hours=18)
    values = {
        "schema_version": "conversion-support-training-row.v2",
        "game_id": f"{game_date:%Y%m%d}-LG-HH",
        "game_date": game_date,
        "scheduled_first_pitch": first_pitch,
        "source_sha256": (SOURCE_HASH,),
        "feature_as_of": first_pitch - timedelta(hours=1),
        "label_as_of": first_pitch + timedelta(hours=5),
        "exclusion_reasons": (),
        "batting_team_id": "LG",
        "lineup_player_ids": tuple(f"p{index}" for index in range(1, 10)),
        "traffic_lift": 0.012,
        "traffic_lift_opportunities": 200,
        "damage_lift": 0.020,
        "damage_lift_opportunities": 200,
        "conversion_lift": 0.015,
        "conversion_lift_opportunities": 200,
        "top_six_extra_base_hit_prior": 0.08,
        "top_six_adjacency_prior": 0.0,
        "ground_ball_double_play_prior": 0.06,
        "runner_advancement_prior": 0.0,
        "top_six_extra_base_hit_density": 0.12,
        "top_six_extra_base_hit_opportunities": 100,
        "top_six_connected_pairs": 3,
        "top_six_lineup_break_count": 2,
        "top_six_adjacency_opportunities": 5,
        "ground_ball_double_play_rate": 0.08,
        "ground_ball_double_play_opportunities": 50,
        "runner_advancement_rate": 0.31,
        "runner_advancement_opportunities": 40,
        "visual_players": 7,
        "lineup_size": 9,
        "effective_plate_appearances": 190,
    }
    values.update(changes)
    return ConversionSupportTrainingRow(**values)


class CalibrationContractTest(unittest.TestCase):
    def test_v2_conversion_row_rejects_eligible_six_player_coverage(self):
        with self.assertRaisesRegex(ValueError, "Visual coverage"):
            conversion_row(visual_players=6)

        row = conversion_row(visual_players=7)
        self.assertTrue(row.eligible)

    def test_v2_conversion_counts_reject_values_above_shared_fitter_bound(self):
        count_fields = (
            "traffic_lift_opportunities",
            "damage_lift_opportunities",
            "conversion_lift_opportunities",
            "top_six_extra_base_hit_opportunities",
            "top_six_connected_pairs",
            "top_six_lineup_break_count",
            "top_six_adjacency_opportunities",
            "ground_ball_double_play_opportunities",
            "runner_advancement_opportunities",
            "visual_players",
            "lineup_size",
            "effective_plate_appearances",
        )
        huge = 10**100

        self.assertEqual(training_data_module.RUN_CONVERSION_MAX_COUNT, 10_000_000)
        for field in count_fields:
            with self.subTest(field=field), self.assertRaisesRegex(
                ValueError, "bounded"
            ):
                conversion_row(**{field: huge})

        bounded = conversion_row(
            traffic_lift_opportunities=(
                training_data_module.RUN_CONVERSION_MAX_COUNT
            )
        )
        self.assertEqual(
            bounded.traffic_lift_opportunities,
            training_data_module.RUN_CONVERSION_MAX_COUNT,
        )

    def test_v2_conversion_adjacency_requires_exact_bounded_coherent_counts(self):
        invalid = (
            {"top_six_connected_pairs": None},
            {"top_six_lineup_break_count": None},
            {"top_six_adjacency_opportunities": None},
            {
                "top_six_connected_pairs": 3,
                "top_six_lineup_break_count": 1,
                "top_six_adjacency_opportunities": 5,
            },
            {
                "top_six_connected_pairs": 10_000_000,
                "top_six_lineup_break_count": 0,
                "top_six_adjacency_opportunities": 10_000_000,
            },
        )

        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                conversion_row(**changes)

    def test_rows_are_frozen_strict_kst_contracts_with_explicit_lineage(self):
        row = first_five_row()
        self.assertEqual(row.source_sha256, (SOURCE_HASH,))
        self.assertIsNone(row.park_id)
        self.assertLess(row.feature_as_of, row.scheduled_first_pitch)
        with self.assertRaises(FrozenInstanceError):
            row.game_id = "changed"
        with self.assertRaisesRegex(ValueError, "KST"):
            replace(row, feature_as_of=row.feature_as_of.replace(tzinfo=None))
        with self.assertRaisesRegex(ValueError, "before scheduled_first_pitch"):
            replace(row, feature_as_of=row.scheduled_first_pitch)
        with self.assertRaisesRegex(ValueError, "source_sha256"):
            replace(row, source_sha256=("sha256:" + "2" * 64, SOURCE_HASH))

    def test_json_contract_rejects_unknown_keys_and_nonfinite_values(self):
        payload = first_five_row().to_dict()
        payload["unknown"] = True
        with self.assertRaisesRegex(ValueError, "fields"):
            calibration_row_from_dict(payload)

        payload = conversion_row().to_dict()
        payload["top_six_extra_base_hit_density"] = float("nan")
        with self.assertRaisesRegex(ValueError, "finite"):
            calibration_row_from_dict(payload)

    def test_conversion_row_requires_exact_runtime_components_when_eligible(self):
        row = conversion_row()

        self.assertAlmostEqual(row.traffic_lift, 0.012)
        self.assertAlmostEqual(row.damage_lift, 0.020)
        self.assertAlmostEqual(row.conversion_lift, 0.015)
        self.assertAlmostEqual(row.top_six_extra_base_hit_prior, 0.08)
        self.assertAlmostEqual(row.top_six_adjacency_prior, 0.0)
        self.assertAlmostEqual(row.ground_ball_double_play_prior, 0.06)
        self.assertAlmostEqual(row.runner_advancement_prior, 0.0)
        for field in ("traffic_lift", "damage_lift", "conversion_lift"):
            with self.subTest(field=field), self.assertRaisesRegex(
                ValueError, "observed together"
            ):
                replace(row, **{field: None})
        for field in (
            "top_six_extra_base_hit_prior",
            "top_six_adjacency_prior",
            "ground_ball_double_play_prior",
        ):
            with self.subTest(field=field), self.assertRaisesRegex(
                ValueError, "complete source-backed evidence"
            ):
                replace(row, **{field: None})
        with self.assertRaisesRegex(
            ValueError, "runner advancement.*observed together"
        ):
            replace(row, runner_advancement_prior=None)

    def test_legacy_conversion_row_is_read_without_rewriting_immutable_fields(self):
        payload = conversion_row().to_dict()
        for name in (
            "traffic_lift",
            "traffic_lift_opportunities",
            "damage_lift",
            "damage_lift_opportunities",
            "conversion_lift",
            "conversion_lift_opportunities",
            "top_six_extra_base_hit_prior",
            "top_six_adjacency_prior",
            "ground_ball_double_play_prior",
            "runner_advancement_prior",
        ):
            payload.pop(name)
        payload["schema_version"] = "conversion-support-training-row.v1"
        parsed = calibration_row_from_dict(payload)

        self.assertIs(type(parsed), ConversionSupportTrainingRowV1)
        self.assertEqual(parsed.to_dict(), payload)
        self.assertFalse(hasattr(parsed, "traffic_lift"))

        payload["traffic_lift"] = 0.0
        with self.assertRaisesRegex(ValueError, "fields"):
            calibration_row_from_dict(payload)

    def test_calibration_schema_versions_conversion_rows_explicitly(self):
        self.assertEqual(LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION, "4.0")
        self.assertEqual(CALIBRATION_LOGICAL_SCHEMA_VERSION, "4.1")
        self.assertEqual(
            LEGACY_CALIBRATION_LOGICAL_SCHEMA_HASH,
            "sha256:9c61da43083f0d3321b4fc87ccd046d6003ccac8c2c6784b1954f2c66eeaa1de",
        )
        self.assertNotEqual(
            LEGACY_CALIBRATION_LOGICAL_SCHEMA_HASH,
            calibration_data_module.CALIBRATION_LOGICAL_SCHEMA_HASH,
        )
        self.assertEqual(
            calibration_data_module._LEGACY_CALIBRATION_FILES[
                "conversion-support-training"
            ],
            "conversion-support-training-v1.parquet",
        )
        self.assertEqual(
            calibration_data_module._CALIBRATION_FILES[
                "conversion-support-training"
            ],
            "conversion-support-training-v2.parquet",
        )


class CalibrationCohortTest(unittest.TestCase):
    def test_six_visual_player_rows_are_explicitly_deferred(self):
        rows = tuple(
            conversion_row(
                date(2024, 3, 1) + timedelta(days=index),
                visual_players=6,
                exclusion_reasons=("insufficient_visual_coverage",),
            )
            for index in range(RUN_CONVERSION_MINIMUM_TRAINING_ROWS)
        )
        self.assertIn(
            "insufficient_visual_coverage",
            calibration_data_module._conversion_missing_reasons(rows[0]),
        )
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(),
            handoff_rows=(),
            conversion_rows=rows,
        )

        coverage = inspect_calibration_coverage(generation)
        self.assertEqual(coverage.family_statuses["run_conversion"], "deferred")
        self.assertEqual(
            coverage.training_exclusions["insufficient_visual_coverage"],
            RUN_CONVERSION_MINIMUM_TRAINING_ROWS,
        )

    def test_run_conversion_readiness_uses_fitter_minimum(self):
        rows = tuple(
            conversion_row(date(2024, 3, 1) + timedelta(days=index))
            for index in range(RUN_CONVERSION_MINIMUM_TRAINING_ROWS)
        )
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(),
            handoff_rows=(),
            conversion_rows=rows[:-1],
        )

        self.assertEqual(
            inspect_calibration_coverage(generation).family_statuses[
                "run_conversion"
            ],
            "deferred",
        )
        self.assertEqual(
            inspect_calibration_coverage(
                replace(generation, conversion_rows=rows)
            ).family_statuses["run_conversion"],
            "ready",
        )
    def test_training_rows_never_cross_initial_training_end(self):
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(
                first_five_row(date(2025, 12, 31)),
                first_five_row(date(2026, 1, 1)),
                first_five_row(date(2026, 3, 1)),
                first_five_row(date(2026, 6, 19)),
            ),
            handoff_rows=(),
            conversion_rows=(),
        )

        cohort = build_calibration_cohort(
            generation=generation,
            training_window=INITIAL_TRAINING_WINDOW,
            initial_validation=INITIAL_VALIDATION_WINDOW,
        )

        self.assertTrue(
            all(row.game_date <= date(2025, 12, 31) for row in cohort.training_rows)
        )
        self.assertEqual(
            tuple(row.game_date for row in cohort.initial_validation_rows),
            (date(2026, 3, 1),),
        )
        self.assertEqual(
            [row.game_date for row in cohort.excluded_rows],
            [date(2026, 1, 1), date(2026, 6, 19)],
        )

    def test_partitions_are_hard_coded_not_inferred_from_today(self):
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(first_five_row(),),
            handoff_rows=(),
            conversion_rows=(),
        )
        with self.assertRaisesRegex(ValueError, "hard initial training window"):
            build_calibration_cohort(
                generation,
                training_window=(date(2024, 3, 2), date(2025, 12, 31)),
                initial_validation=INITIAL_VALIDATION_WINDOW,
            )

    def test_missing_historical_lineup_is_counted_not_imputed(self):
        missing = conversion_row(
            lineup_player_ids=(),
            top_six_extra_base_hit_density=None,
            top_six_extra_base_hit_opportunities=None,
            top_six_connected_pairs=None,
            top_six_lineup_break_count=None,
            top_six_adjacency_opportunities=None,
            ground_ball_double_play_rate=None,
            ground_ball_double_play_opportunities=None,
            runner_advancement_rate=None,
            runner_advancement_opportunities=None,
            runner_advancement_prior=None,
            visual_players=None,
            lineup_size=None,
            effective_plate_appearances=None,
            exclusion_reasons=("missing_historical_lineup",),
        )
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(),
            handoff_rows=(),
            conversion_rows=(missing,),
        )

        coverage = inspect_calibration_coverage(generation)

        self.assertEqual(coverage.exclusions["missing_historical_lineup"], 1)
        self.assertEqual(coverage.conversion_rows, 0)
        self.assertEqual(coverage.family_statuses["run_conversion"], "deferred")
        self.assertEqual(coverage.excluded_by_component["run_conversion"], 1)
        self.assertEqual(
            coverage.excluded_by_date_block["training:run_conversion"], 1
        )
        self.assertEqual(coverage.excluded_by_team["run_conversion:LG"], 1)

    def test_cohort_and_coverage_are_strict_frozen_contracts(self):
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(first_five_row(),),
            handoff_rows=(),
            conversion_rows=(),
        )
        cohort = build_calibration_cohort(generation)
        coverage = inspect_calibration_coverage(cohort)

        with self.assertRaises(FrozenInstanceError):
            cohort.training_end = date(2026, 1, 1)
        with self.assertRaisesRegex(ValueError, "hard date boundaries"):
            replace(cohort, training_end=date(2026, 1, 1))
        with self.assertRaisesRegex(ValueError, "schema_version"):
            replace(coverage, schema_version="calibration-coverage.v2")
        with self.assertRaisesRegex(ValueError, "family_status"):
            replace(
                coverage,
                family_status_items=(("first_five", "ready"),),
            )

        self.assertIsInstance(cohort, CalibrationCohort)
        self.assertIsInstance(coverage, CalibrationCoverage)

    def test_validation_only_eligibility_does_not_authorize_fitting(self):
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(),
            handoff_rows=(),
            conversion_rows=(conversion_row(date(2026, 3, 1)),),
        )

        coverage = inspect_calibration_coverage(generation)

        self.assertEqual(coverage.conversion_rows, 1)
        self.assertEqual(coverage.training_eligible["run_conversion"], 0)
        self.assertEqual(
            coverage.initial_validation_eligible["run_conversion"], 1
        )
        self.assertEqual(coverage.family_statuses["run_conversion"], "deferred")


class CalibrationPublicationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.games = load_normalized_history(FIXTURE)
        cls.dataset = build_training_rows(cls.games, regular_season_only=True)

    def setUp(self):
        self._coordinator_directory = tempfile.TemporaryDirectory()
        self.coordinator_root = (
            Path(self._coordinator_directory.name) / "calibration-preflight"
        )
        self._coordinator_patch = patch.object(
            calibration_data_module,
            "_calibration_preflight_coordinator_root",
            return_value=self.coordinator_root,
            create=True,
        )
        self._coordinator_patch.start()

    def tearDown(self):
        self._coordinator_patch.stop()
        self._coordinator_directory.cleanup()

    @property
    def coordinator_journal(self):
        return (
            self.coordinator_root
            / ".calibration-preflight-coordinator-transaction-v1.json"
        )

    def _canonical_pointer(self, root: Path):
        write_training_dataset(self.dataset, root, builder_commit="a" * 40)
        (root / "CURRENT").rename(root / "current")
        return root / "current"

    def _preflight_case(self, root: Path):
        pointer_path = self._canonical_pointer(root / "canonical")
        pointer = resolve_training_pointer(pointer_path)
        rebuilt_dataset = replace(
            pointer.source_dataset.with_rows(
                row
                for row in pointer.source_dataset.all_rows
                if calibration_data_module._in_calibration_partition(row.game_date)
            ),
            builder_commit=None,
        )
        source_cache = root / "sources"
        frozen = root / "pregame"
        postgame = root / "postgame"
        for path in (source_cache, frozen, postgame):
            path.mkdir()
        indexed = {
            source: (source_cache / f"{index}.json",)
            for index, source in enumerate(pointer.manifest["source_hashes"])
        }
        return SimpleNamespace(
            pointer_path=pointer_path,
            rebuilt_dataset=rebuilt_dataset,
            source_cache=source_cache,
            frozen=frozen,
            postgame=postgame,
            indexed=indexed,
        )

    def _write_legacy_report_only_journal(
        self,
        *,
        output_root: Path,
        report_path: Path,
        publication,
        previous_report: bytes,
        previous_pointer: bytes | None = None,
    ) -> Path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_bytes(previous_report)
        if previous_pointer is not None:
            (output_root / "current").write_bytes(previous_pointer)
        new_report = b'{"legacy":"new"}\n'
        new_pointer = _json_bytes({
            "generation_id": publication.generation_id,
            "manifest_hash": publication.manifest_hash,
        })
        root_info = output_root.stat()
        parent_info = report_path.parent.stat()
        transaction = {
            "schema_version": "calibration-preflight-transaction.v1",
            "generation_id": publication.generation_id,
            "manifest_hash": publication.manifest_hash,
            "generation_root": str(output_root.resolve()),
            "generation_root_device": root_info.st_dev,
            "generation_root_inode": root_info.st_ino,
            "report_parent": str(report_path.parent.resolve()),
            "report_parent_device": parent_info.st_dev,
            "report_parent_inode": parent_info.st_ino,
            "report_name": report_path.name,
            "previous_report": _transaction_blob(previous_report),
            "previous_pointer": _transaction_blob(previous_pointer),
            "new_report_hash": (
                "sha256:" + hashlib.sha256(new_report).hexdigest()
            ),
            "new_pointer_hash": (
                "sha256:" + hashlib.sha256(new_pointer).hexdigest()
            ),
        }
        journal_name = (
            ".calibration-transaction-"
            + hashlib.sha256(os.fsencode(report_path.name)).hexdigest()
            + ".json"
        )
        journal = report_path.parent / journal_name
        journal.write_bytes(_json_bytes(transaction))
        return journal

    def test_lowercase_pointer_verifies_generation_and_manifest_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "training"
            pointer_path = self._canonical_pointer(root)

            pointer = resolve_training_pointer(pointer_path)

            self.assertRegex(pointer.generation_id, r"^g-[0-9a-f]{64}$")
            self.assertEqual(pointer.manifest["generation_id"], pointer.generation_id)
            manifest_path = pointer.generation_path / "training-manifest-v3.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["builder_commit"] = "b" * 40
            manifest_path.write_text(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "manifest hash mismatch"):
                resolve_training_pointer(pointer_path)

    def test_rehashed_source_manifest_still_rejects_unknown_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "training"
            pointer_path = self._canonical_pointer(root)
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
            manifest_path = (
                root / "generations" / pointer["generation_id"]
                / "training-manifest-v3.json"
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["unknown"] = True
            manifest_bytes = (
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode()
            manifest_path.write_bytes(manifest_bytes)
            pointer["manifest_hash"] = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
            pointer_path.write_text(
                json.dumps(pointer, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "manifest fields"):
                resolve_training_pointer(pointer_path)

    def test_rehashed_source_manifest_cannot_fabricate_ledger_source_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "training"
            pointer_path = self._canonical_pointer(root)
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
            manifest_path = (
                root / "generations" / pointer["generation_id"]
                / "training-manifest-v3.json"
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["source_hashes"] = sorted(
                {*manifest["source_hashes"], "sha256:" + "f" * 64}
            )
            manifest_bytes = (
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode()
            manifest_path.write_bytes(manifest_bytes)
            pointer["manifest_hash"] = (
                "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
            )
            pointer_path.write_text(
                json.dumps(pointer, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "source hashes"):
                resolve_training_pointer(pointer_path)

    def test_arbitrary_json_is_not_accepted_as_frozen_evidence(self):
        game = next(game for game in self.games if game.game_id == "20260620-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = {
                "game_id": game.game_id,
                "scheduled_first_pitch": game.scheduled_first_pitch.isoformat(),
                "generated_at": (game.scheduled_first_pitch - timedelta(hours=1)).isoformat(),
                "identity_lock": {
                    "game_date": game.game_date.isoformat(),
                    "away_team_id": game.away_team_id,
                    "home_team_id": game.home_team_id,
                },
                "baseball_input": {
                    "away_team": game.away_team_id,
                    "home_team": game.home_team_id,
                    "bullpen": {
                        "away": {"bridge_runs": 1.2},
                        "home": {"bridge_runs": 0.8},
                    },
                },
            }
            after = {
                **before,
                "generated_at": (game.scheduled_first_pitch + timedelta(minutes=1)).isoformat(),
                "baseball_input": {
                    **before["baseball_input"],
                    "bullpen": {
                        "away": {"bridge_runs": 0.0},
                        "home": {"bridge_runs": 0.0},
                    },
                },
            }
            (root / "before.json").write_text(json.dumps(before), encoding="utf-8")
            (root / "after.json").write_text(json.dumps(after), encoding="utf-8")

            frozen = _load_frozen_publication_evidence(root, (game,))

            self.assertEqual(frozen.bridge_expectations, {})
            self.assertEqual(frozen.conversion_evidence, {})
            self.assertEqual(frozen.source_sha256, ())
            self.assertIn(
                "missing_bound_frozen_publication",
                frozen.exclusion_reasons[(game.game_id, game.away_team_id)],
            )

    def test_real_bundle_produces_source_backed_partial_conversion_rows(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            final = _write_compilable_bridge_publication(root, game)

            frozen = _load_frozen_publication_evidence(root, (game,))

            snapshot = json.loads(
                (final / "v2-input" / "final-snapshot.json").read_text(
                    encoding="utf-8"
                )
            )
            baseball = json.loads(
                (final / "v2-input" / "baseball-evidence.json").read_text(
                    encoding="utf-8"
                )
            )
            visual = json.loads(
                (final / "v2-input" / "visual-response.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertNotIn("source_hash", snapshot["games"][0]["away_lineup"])
            self.assertNotIn(
                "source_hash",
                baseball["games"][0]["away"]["hitters"]["players"][0],
            )
            self.assertNotIn(
                "source_hash", visual["games"][0]["away"]["players"][0]
            )
            for team_id in (game.away_team_id, game.home_team_id):
                key = (game.game_id, team_id)
                self.assertIn(key, frozen.lineups)
                evidence = frozen.conversion_evidence[key]
                self.assertIsNotNone(evidence.traffic_lift)
                self.assertIsNotNone(evidence.damage_lift)
                self.assertIsNotNone(evidence.conversion_lift)
                self.assertGreater(evidence.traffic_lift_opportunities, 0)
                self.assertGreater(evidence.damage_lift_opportunities, 0)
                self.assertGreater(evidence.conversion_lift_opportunities, 0)
                self.assertIsNotNone(evidence.top_six_extra_base_hit_density)
                self.assertIsNotNone(evidence.top_six_extra_base_hit_prior)
                self.assertIsNotNone(evidence.top_six_adjacency_prior)
                self.assertIsNotNone(evidence.ground_ball_double_play_prior)
                self.assertIsNone(evidence.runner_advancement_prior)
                self.assertGreater(evidence.top_six_extra_base_hit_opportunities, 0)
                self.assertEqual(evidence.visual_players, 9)
                self.assertEqual(evidence.lineup_size, 9)
                self.assertGreater(evidence.effective_plate_appearances, 0)
                self.assertIsNotNone(evidence.top_six_connected_pairs)
                self.assertIsNotNone(evidence.ground_ball_double_play_rate)
                self.assertIsNone(evidence.runner_advancement_rate)
            self.assertEqual(frozen.exclusion_reasons, {})
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=(game,),
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted(
                    set(pointer.manifest["source_hashes"])
                    | set(frozen.source_sha256)
                )),
                historical_lineups=frozen.lineups,
                historical_conversion_evidence=frozen.conversion_evidence,
                conversion_exclusion_reasons=frozen.exclusion_reasons,
            )
            rows = [
                row for row in generation.conversion_rows
                if row.game_id == game.game_id
            ]
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertEqual(row.lineup_size, 9)
                self.assertEqual(row.visual_players, 9)
                self.assertGreater(row.effective_plate_appearances, 0)
                self.assertGreater(row.top_six_extra_base_hit_opportunities, 0)
                self.assertEqual(row.exclusion_reasons, ())
                self.assertTrue(row.eligible)

    def test_real_bundle_matches_runtime_shrinkage_for_zero_sample_hitter(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def zero_sample_away_hitter(inputs):
                inputs.hitter_profiles["AWAY-H1"]["observed_pa"] = 0

            _write_compilable_bridge_publication(
                root,
                game,
                mutate_inputs=zero_sample_away_hitter,
            )

            frozen = _load_frozen_publication_evidence(root, (game,))

            away_key = (game.game_id, game.away_team_id)
            home_key = (game.game_id, game.home_team_id)
            self.assertIn(away_key, frozen.lineups)
            self.assertIn(away_key, frozen.conversion_evidence)
            self.assertIn(home_key, frozen.conversion_evidence)
            away_evidence = frozen.conversion_evidence[away_key]
            home_evidence = frozen.conversion_evidence[home_key]
            self.assertIsNotNone(away_evidence.top_six_extra_base_hit_density)
            self.assertGreater(
                away_evidence.top_six_extra_base_hit_opportunities, 0,
            )
            self.assertGreater(away_evidence.effective_plate_appearances, 0)
            self.assertIsNotNone(home_evidence.top_six_extra_base_hit_density)
            self.assertGreater(
                home_evidence.top_six_extra_base_hit_opportunities, 0,
            )
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=(game,),
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted({
                    *pointer.manifest["source_hashes"],
                    *frozen.source_sha256,
                })),
                historical_lineups=frozen.lineups,
                historical_conversion_evidence=frozen.conversion_evidence,
                conversion_exclusion_reasons=frozen.exclusion_reasons,
            )
            rows = {
                row.batting_team_id: row
                for row in generation.conversion_rows
                if row.game_id == game.game_id
            }
            self.assertNotIn(
                "missing_top_six_xbh",
                rows[game.away_team_id].exclusion_reasons,
            )
            self.assertNotIn(
                "missing_effective_plate_appearances",
                rows[game.away_team_id].exclusion_reasons,
            )
            self.assertNotIn(
                "missing_top_six_xbh",
                rows[game.home_team_id].exclusion_reasons,
            )

    def test_verified_publication_without_bridge_owner_marks_only_missing_base(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            final = _write_compilable_bridge_publication(Path(directory), game)
            (final / "sources" / "runtime" / "config-snapshot.yaml").unlink()
            (final / "sources" / "runtime" / "fitted-artifact.json").unlink()
            _reseal_frozen_publication(final)

            frozen = _load_frozen_publication_evidence(Path(directory), (game,))

            for team_id in (game.away_team_id, game.home_team_id):
                evidence = frozen.conversion_evidence[(game.game_id, team_id)]
                self.assertIsNone(evidence.traffic_lift)
                self.assertIsNone(evidence.damage_lift)
                self.assertIsNone(evidence.conversion_lift)
                self.assertIsNone(evidence.top_six_extra_base_hit_prior)
                self.assertIsNone(evidence.top_six_adjacency_prior)
                self.assertIsNone(evidence.ground_ball_double_play_prior)
                self.assertIsNone(evidence.runner_advancement_prior)
                self.assertEqual(
                    frozen.handoff_exclusion_reasons[(game.game_id, team_id)],
                    ("missing_base_bridge_expectation",),
                )

            pointer = resolve_training_pointer(
                self._canonical_pointer(Path(directory) / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=(game,),
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted({
                    *pointer.manifest["source_hashes"],
                    *frozen.source_sha256,
                })),
                historical_lineups=frozen.lineups,
                historical_conversion_evidence=frozen.conversion_evidence,
                conversion_exclusion_reasons=frozen.exclusion_reasons,
            )
            for row in generation.conversion_rows:
                self.assertIn("missing_traffic_lift", row.exclusion_reasons)
                self.assertIn("missing_damage_lift", row.exclusion_reasons)
                self.assertIn("missing_conversion_lift", row.exclusion_reasons)
                self.assertIn("missing_top_six_xbh_prior", row.exclusion_reasons)
                self.assertIn(
                    "missing_top_six_adjacency_prior", row.exclusion_reasons
                )
                self.assertIn(
                    "missing_ground_ball_double_play_prior",
                    row.exclusion_reasons,
                )

    def test_frozen_conversion_rejects_empty_source_provenance(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            final = _write_compilable_bridge_publication(Path(directory), game)
            path = final / "v2-input" / "baseball-evidence.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["source_provenance"] = {}
            path.write_bytes(_json_bytes(payload))
            _reseal_frozen_publication(final)

            frozen = _load_frozen_publication_evidence(Path(directory), (game,))

            self.assertEqual(frozen.conversion_evidence, {})
            self.assertIn(
                "invalid_bound_frozen_publication",
                frozen.exclusion_reasons[(game.game_id, game.away_team_id)],
            )

    def test_frozen_conversion_rejects_post_pitch_source_hidden_by_early_publication(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            final = _write_compilable_bridge_publication(Path(directory), game)
            path = final / "v2-input" / "baseball-evidence.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["source_provenance"]["selected_sources"][0]["observed_at"] = (
                game.scheduled_first_pitch + timedelta(minutes=1)
            ).isoformat()
            path.write_bytes(_json_bytes(payload))
            _reseal_frozen_publication(final)

            frozen = _load_frozen_publication_evidence(Path(directory), (game,))

            self.assertEqual(frozen.conversion_evidence, {})
            self.assertIn(
                "invalid_bound_frozen_publication",
                frozen.exclusion_reasons[(game.game_id, game.away_team_id)],
            )

    def test_frozen_conversion_rejects_same_day_statistics_through(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            final = _write_compilable_bridge_publication(Path(directory), game)
            path = final / "v2-input" / "baseball-evidence.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["source_provenance"]["selected_sources"][0][
                "statistics_through"
            ] = game.game_date.isoformat()
            path.write_bytes(_json_bytes(payload))
            _reseal_frozen_publication(final)

            frozen = _load_frozen_publication_evidence(Path(directory), (game,))

            self.assertEqual(frozen.conversion_evidence, {})
            self.assertIn(
                "invalid_bound_frozen_publication",
                frozen.exclusion_reasons[(game.game_id, game.away_team_id)],
            )

    def test_frozen_conversion_retains_partial_side_without_promoting_top_six(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            def corrupt_away(inputs):
                inputs.hitter_profiles["AWAY-H1"]["xbh_rate"] = "corrupt"

            _write_compilable_bridge_publication(
                Path(directory), game, mutate_inputs=corrupt_away,
            )

            frozen = _load_frozen_publication_evidence(Path(directory), (game,))

            away = frozen.conversion_evidence[
                (game.game_id, game.away_team_id)
            ]
            self.assertIn(
                (game.game_id, game.home_team_id), frozen.conversion_evidence
            )
            self.assertIsNone(away.top_six_extra_base_hit_density)
            self.assertIsNone(away.top_six_extra_base_hit_opportunities)
            self.assertIsNone(away.top_six_connected_pairs)
            self.assertIsNone(away.top_six_adjacency_opportunities)
            self.assertNotIn(
                (game.game_id, game.away_team_id), frozen.exclusion_reasons
            )
            self.assertNotIn(
                (game.game_id, game.home_team_id), frozen.exclusion_reasons
            )

    def test_frozen_conversion_isolates_corrupt_game_from_valid_same_date_game(self):
        games = tuple(sorted(
            (
                game for game in self.games
                if game.game_id in {"20250517-KT-LG-G1", "20250517-KT-LG-G2"}
            ),
            key=lambda game: game.game_id,
        ))
        corrupt, valid = games
        self.assertEqual(
            (corrupt.away_team_id, corrupt.home_team_id),
            (valid.away_team_id, valid.home_team_id),
        )
        with tempfile.TemporaryDirectory() as directory:
            def corrupt_first_game(bundle_root):
                path = bundle_root / "baseball-evidence.json"
                payload = json.loads(path.read_text(encoding="utf-8"))
                payload["games"][0]["away_team_id"] = "CORRUPT"
                path.write_bytes(_json_bytes(payload))

            _write_compilable_bridge_publication(
                Path(directory),
                corrupt,
                additional_games=(valid,),
                mutate_bundle=corrupt_first_game,
            )

            frozen = _load_frozen_publication_evidence(Path(directory), games)

            for team_id in (corrupt.away_team_id, corrupt.home_team_id):
                self.assertNotIn(
                    (corrupt.game_id, team_id), frozen.conversion_evidence
                )
                self.assertIn(
                    "invalid_bound_frozen_publication",
                    frozen.exclusion_reasons[(corrupt.game_id, team_id)],
                )
            for team_id in (valid.away_team_id, valid.home_team_id):
                self.assertIn(
                    (valid.game_id, team_id), frozen.conversion_evidence
                )
                self.assertNotIn(
                    (valid.game_id, team_id), frozen.exclusion_reasons
                )

    def test_frozen_conversion_uses_runtime_components_and_never_invents_runner_advancement(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            _write_compilable_bridge_publication(Path(directory), game)

            frozen = _load_frozen_publication_evidence(Path(directory), (game,))

            evidence = frozen.conversion_evidence[(game.game_id, game.away_team_id)]
            self.assertIsNotNone(evidence.traffic_lift)
            self.assertIsNotNone(evidence.damage_lift)
            self.assertIsNotNone(evidence.conversion_lift)
            self.assertIsNotNone(evidence.ground_ball_double_play_rate)
            self.assertIsNotNone(evidence.top_six_extra_base_hit_prior)
            self.assertIsNotNone(evidence.top_six_adjacency_prior)
            self.assertIsNotNone(evidence.ground_ball_double_play_prior)
            self.assertIsNone(evidence.runner_advancement_prior)
            self.assertIsNone(evidence.runner_advancement_rate)
            self.assertIsNotNone(evidence.top_six_connected_pairs)
            pointer = resolve_training_pointer(
                self._canonical_pointer(Path(directory) / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted({
                    *pointer.manifest["source_hashes"],
                    *frozen.source_sha256,
                })),
                historical_lineups=frozen.lineups,
                historical_conversion_evidence=frozen.conversion_evidence,
            )
            row = next(
                row for row in generation.conversion_rows
                if row.game_id == game.game_id
                and row.batting_team_id == game.away_team_id
            )
            self.assertTrue(row.eligible)
            self.assertNotIn("missing_runner_advancement", row.exclusion_reasons)
            self.assertNotIn(
                "missing_runner_advancement_prior", row.exclusion_reasons
            )

    def test_tampered_frozen_publication_is_excluded(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            final = _write_compilable_bridge_publication(root, game)
            path = final / "v2-input" / "baseball-evidence.json"
            path.write_bytes(path.read_bytes() + b" ")

            frozen = _load_frozen_publication_evidence(root, (game,))

            self.assertEqual(frozen.conversion_evidence, {})
            self.assertIn(
                "invalid_bound_frozen_publication",
                frozen.exclusion_reasons[(game.game_id, game.away_team_id)],
            )

    def test_exact_source_backed_conversion_evidence_can_make_a_row_eligible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(root))
            game = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            lineup = tuple(f"p{slot}" for slot in range(1, 10))
            evidence = HistoricalConversionEvidence(
                schema_version="historical-conversion-evidence.v1",
                game_id=game.game_id,
                game_date=game.game_date,
                scheduled_first_pitch=game.scheduled_first_pitch,
                batting_team_id=game.away_team_id,
                lineup_player_ids=lineup,
                source_sha256=(game.source_hashes[0],),
                feature_as_of=game.scheduled_first_pitch - timedelta(minutes=30),
                traffic_lift=0.018,
                traffic_lift_opportunities=840,
                damage_lift=0.027,
                damage_lift_opportunities=840,
                conversion_lift=0.021,
                conversion_lift_opportunities=840,
                top_six_extra_base_hit_prior=0.08,
                top_six_adjacency_prior=0.0,
                ground_ball_double_play_prior=0.06,
                runner_advancement_prior=0.0,
                top_six_extra_base_hit_density=0.14,
                top_six_extra_base_hit_opportunities=720,
                top_six_connected_pairs=4,
                top_six_lineup_break_count=1,
                top_six_adjacency_opportunities=5,
                ground_ball_double_play_rate=0.07,
                ground_ball_double_play_opportunities=990,
                runner_advancement_rate=0.62,
                runner_advancement_opportunities=990,
                visual_players=8,
                lineup_size=9,
                effective_plate_appearances=990,
            )

            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
                historical_conversion_evidence={
                    (game.game_id, game.away_team_id): evidence,
                },
            )

            row = next(
                row
                for row in generation.conversion_rows
                if row.game_id == game.game_id
                and row.batting_team_id == game.away_team_id
            )
            self.assertTrue(row.eligible)
            self.assertEqual(row.lineup_player_ids, lineup)
            self.assertAlmostEqual(row.traffic_lift, 0.018)
            self.assertAlmostEqual(row.damage_lift, 0.027)
            self.assertAlmostEqual(row.conversion_lift, 0.021)
            self.assertAlmostEqual(row.top_six_extra_base_hit_prior, 0.08)
            self.assertAlmostEqual(row.top_six_adjacency_prior, 0.0)
            self.assertAlmostEqual(row.ground_ball_double_play_prior, 0.06)
            self.assertAlmostEqual(row.runner_advancement_prior, 0.0)
            self.assertEqual(row.top_six_extra_base_hit_opportunities, 720)
            self.assertEqual(row.top_six_connected_pairs, 4)
            self.assertEqual(row.top_six_lineup_break_count, 1)
            self.assertEqual(row.visual_players, 8)
            self.assertEqual(row.effective_plate_appearances, 990)

    def test_direct_publication_stages_only_an_immutable_deep_validated_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer_path = self._canonical_pointer(canonical_root)
            pointer_bytes = pointer_path.read_bytes()
            pointer = resolve_training_pointer(pointer_path)
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            self.assertTrue(
                all(
                    row.game_date <= INITIAL_VALIDATION_WINDOW[1]
                    for row in generation.all_rows
                )
            )
            self.assertTrue(
                all(
                    row.game_date <= INITIAL_VALIDATION_WINDOW[1]
                    for row in generation.base_dataset.all_rows
                )
            )

            publication = publish_calibration_generation(
                generation,
                root / "calibration",
                builder_revision="b" * 40,
            )
            validated = validate_calibration_generation(publication.manifest_path)

            self.assertEqual(validated.generation_id, publication.generation_id)
            self.assertEqual(
                validated.manifest["logical_schema_version"],
                CALIBRATION_LOGICAL_SCHEMA_VERSION,
            )
            generation_path = publication.manifest_path.parent
            self.assertTrue(
                (generation_path / "conversion-support-training-v2.parquet").is_file()
            )
            self.assertFalse(
                (generation_path / "conversion-support-training-v1.parquet").exists()
            )
            self.assertTrue(
                all(
                    row.schema_version == "conversion-support-training-row.v2"
                    for row in validated.rows
                    if type(row) is ConversionSupportTrainingRow
                )
            )
            self.assertFalse((root / "calibration" / "current").exists())
            self.assertNotIn(
                "CURRENT", {path.name for path in (root / "calibration").iterdir()}
            )
            self.assertEqual(pointer_path.read_bytes(), pointer_bytes)
            self.assertEqual(
                validated.manifest["row_counts"]["first-five-training"],
                len(generation.first_five_rows),
            )
            self.assertEqual(
                publish_calibration_generation(
                    generation,
                    root / "calibration",
                    builder_revision="b" * 40,
                ).generation_id,
                publication.generation_id,
            )

    def test_legacy_4_0_generation_replays_without_row_reinterpretation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            publication = publish_calibration_generation(
                generation,
                root / "calibration",
                builder_revision="b" * 40,
            )
            legacy_manifest, legacy_table = (
                _downgrade_calibration_publication_to_v1(publication)
            )
            immutable_bytes = legacy_table.read_bytes()

            validated = validate_calibration_generation(legacy_manifest)

            self.assertEqual(legacy_table.read_bytes(), immutable_bytes)
            self.assertEqual(
                validated.manifest["logical_schema_version"],
                LEGACY_CALIBRATION_LOGICAL_SCHEMA_VERSION,
            )
            conversion_rows = tuple(
                row
                for row in validated.rows
                if type(row) is ConversionSupportTrainingRowV1
            )
            self.assertTrue(conversion_rows)
            self.assertTrue(
                all(not hasattr(row, "traffic_lift") for row in conversion_rows)
            )

    def test_task2_generated_context_rows_fit_through_operational_cli(self):
        template = next(
            game for game in self.games if game.game_id == "20240401-LG-HH"
        )
        games = []
        for index in range(50):
            game_date = date(2024, 3, 1) + timedelta(days=(index // 2) * 20)
            first_pitch = datetime.combine(
                game_date, datetime.min.time(), KST,
            ) + timedelta(hours=14 if index % 2 == 0 else 18)
            game_id = (
                f"{game_date:%Y%m%d}-{template.away_team_id}-"
                f"{template.home_team_id}-G{index % 2 + 1}"
            )
            source_hash = "sha256:" + f"{index + 1:064x}"
            game = replace(
                template,
                game_id=game_id,
                source_game_id=f"task2-context-{index}",
                game_date=game_date,
                scheduled_first_pitch=first_pitch,
                label_available_at=first_pitch + timedelta(hours=5),
                source_hashes=(source_hash,),
                team_segments=tuple(
                    replace(segment, re_observations=())
                    for segment in template.team_segments
                ),
                pitch_events=(),
            )
            games.append(game)
        games = tuple(games)
        dataset = build_training_rows(games, regular_season_only=True)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            write_training_dataset(
                dataset, canonical_root, builder_commit="a" * 40,
            )
            (canonical_root / "CURRENT").rename(canonical_root / "current")
            pointer = resolve_training_pointer(canonical_root / "current")
            frozen_root = root / "pregame"
            for index in range(0, len(games), 2):
                _write_compilable_bridge_publication(
                    frozen_root,
                    games[index],
                    additional_games=(games[index + 1],),
                )
            trust = calibration_data_module.load_first_five_park_trust(
                pointer.pointer_path, frozen_root,
            )
            generation = build_calibration_generation(
                source_dataset=dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted({
                    *pointer.manifest["source_hashes"], *trust.source_sha256,
                })),
                first_five_park_anchors=trust.park_anchors,
            )
            self.assertEqual(len(generation.first_five_rows), 100)
            self.assertTrue(all(
                row.park_id == "JAMSIL"
                and row.starter_entry_band is not None
                for row in generation.first_five_rows
            ))
            self.assertEqual(
                inspect_calibration_coverage(generation).family_statuses[
                    "first_five"
                ],
                "ready",
            )
            publication = publish_calibration_generation(
                generation,
                root / "calibration",
                builder_revision="b" * 40,
                first_five_park_anchors=trust.park_anchors,
            )
            self.assertEqual(
                validate_calibration_generation(
                    publication.manifest_path,
                    first_five_park_anchors=trust.park_anchors,
                    source_training_pointer=trust.source_pointer,
                )
                .manifest["family_statuses"]["first_five"],
                "ready",
            )
            revision = FIRST_FIVE_REVISION
            output = root / "first-five-calibration.json"
            stdout = StringIO()
            stderr = StringIO()
            with patch(
                "analysis_tools.model_v2.cli.first_five_calibration_builder_revision",
                return_value=revision,
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                code = model_v2_main([
                    "fit-first-five-calibration",
                    "--config", "config/model_v2.yaml",
                    "--training-pointer", str(publication.manifest_path),
                    "--source-training-pointer", str(pointer.pointer_path),
                    "--frozen-pregame-root", str(frozen_root),
                    "--implementation-revision", revision,
                    "--seed", "20260909",
                    "--output", str(output),
                ])

            self.assertEqual(
                (code, stderr.getvalue()), (0, ""), msg=stdout.getvalue(),
            )
            summary = json.loads(stdout.getvalue())
            artifact = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "ready")
            self.assertEqual(summary["artifact_hash"], artifact["sha256"])
            self.assertEqual(artifact["eligible_games"], 50)

    def test_publication_rejects_source_root_overlap_without_changing_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer_path = self._canonical_pointer(canonical_root)
            pointer_bytes = pointer_path.read_bytes()
            pointer = resolve_training_pointer(pointer_path)
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            alias = root / "canonical-alias"
            alias.symlink_to(canonical_root, target_is_directory=True)

            for output_root in (
                canonical_root,
                canonical_root / "calibration",
                root,
                alias / "calibration",
            ):
                with self.subTest(output_root=output_root):
                    with self.assertRaisesRegex(ValueError, "source training root"):
                        publish_calibration_generation(
                            generation,
                            output_root,
                            builder_revision="b" * 40,
                        )
                    self.assertEqual(pointer_path.read_bytes(), pointer_bytes)

    def test_deep_validation_rejects_base_row_after_validation_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(canonical_root))
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            first_publication = publish_calibration_generation(
                generation,
                output_root,
                builder_revision="b" * 40,
            )
            invalid = replace(generation, base_dataset=self.dataset)

            with self.assertRaisesRegex(ValueError, "calibration date boundaries"):
                publish_calibration_generation(
                    invalid,
                    output_root,
                    builder_revision="b" * 40,
                )

            self.assertTrue(first_publication.manifest_path.is_file())
            self.assertFalse((output_root / "current").exists())

    def test_deep_validation_rejects_calibration_row_after_validation_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(canonical_root))
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            source_row = generation.first_five_rows[0]
            future_pitch = datetime(2026, 6, 20, 18, 30, tzinfo=KST)
            future_row = replace(
                source_row,
                game_id="20260620-LG-HH",
                game_date=date(2026, 6, 20),
                scheduled_first_pitch=future_pitch,
                feature_as_of=future_pitch - timedelta(hours=1),
                label_as_of=future_pitch + timedelta(hours=5),
            )
            invalid = replace(
                generation,
                first_five_rows=tuple(sorted(
                    (*generation.first_five_rows, future_row),
                    key=lambda row: (
                        row.game_date,
                        row.game_id,
                        type(row).__name__,
                        row.team_id,
                    ),
                )),
            )

            with self.assertRaisesRegex(ValueError, "calibration date boundaries"):
                publish_calibration_generation(
                    invalid,
                    root / "calibration",
                    builder_revision="b" * 40,
                )

            self.assertFalse((root / "calibration" / "current").exists())

    def test_deep_validation_recomputes_coverage_and_family_statuses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(canonical_root))
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            publication = publish_calibration_generation(
                generation, root / "calibration", builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            manifest = json.loads(publication.manifest_path.read_text(encoding="utf-8"))
            manifest["family_statuses"]["first_five"] = "deferred"
            identity = {key: value for key, value in manifest.items() if key != "generation_id"}
            manifest["generation_id"] = "g-" + hashlib.sha256(
                json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            manifest_bytes = (
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode()
            publication.manifest_path.write_bytes(manifest_bytes)
            replacement = generation_path.with_name(manifest["generation_id"])
            generation_path.rename(replacement)
            current = {
                "generation_id": manifest["generation_id"],
                "manifest_hash": "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
            }
            (root / "calibration" / "current").write_text(
                json.dumps(current, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "coverage"):
                validate_calibration_generation(root / "calibration" / "current")

    def test_deep_validation_rejects_reidentified_outer_base_row_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(canonical_root))
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            publication = publish_calibration_generation(
                generation, root / "calibration", builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            manifest = json.loads(publication.manifest_path.read_text(encoding="utf-8"))
            manifest["row_counts"]["starter-appearance"] += 1
            identity = {key: value for key, value in manifest.items() if key != "generation_id"}
            manifest["generation_id"] = "g-" + hashlib.sha256(
                json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            manifest_bytes = (
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode()
            publication.manifest_path.write_bytes(manifest_bytes)
            replacement = generation_path.with_name(manifest["generation_id"])
            generation_path.rename(replacement)
            current = {
                "generation_id": manifest["generation_id"],
                "manifest_hash": "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
            }
            (root / "calibration" / "current").write_text(
                json.dumps(current, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "row_counts"):
                validate_calibration_generation(root / "calibration" / "current")

    def test_deep_validation_strict_decodes_non_date_base_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            filename = "starter-appearance-v3.parquet"
            path = generation_path / filename
            table = pq.read_table(path)
            values = table.column("team_id").to_pylist()
            values[0] = values[0].lower()
            table = table.set_column(
                table.schema.get_field_index("team_id"),
                table.schema.field("team_id"),
                pa.array(values, type=pa.string()),
            )
            pq.write_table(
                table,
                path,
                version="2.6",
                compression="zstd",
                use_dictionary=False,
                write_statistics=False,
                data_page_version="1.0",
            )
            current = _reidentify_calibration_after_base_tamper(
                output_root, generation_path, filename,
            )

            with self.assertRaisesRegex(ValueError, "deep validation"):
                validate_calibration_generation(current)

    def test_deep_validation_rejects_rehashed_base_physical_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            filename = "starter-appearance-v3.parquet"
            path = generation_path / filename
            table = pq.read_table(path).drop(["team_id"])
            pq.write_table(
                table,
                path,
                version="2.6",
                compression="zstd",
                use_dictionary=False,
                write_statistics=False,
                data_page_version="1.0",
            )
            current = _reidentify_calibration_after_base_tamper(
                output_root, generation_path, filename,
            )

            with self.assertRaisesRegex(ValueError, "deep validation"):
                validate_calibration_generation(current)

    def test_deep_validation_rejects_reidentified_first_five_label_tamper(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            filename = "first-five-training-v1.parquet"
            path = generation_path / filename
            table = pq.read_table(path)
            values = table.column("first_five_runs").to_pylist()
            values[0] += 1
            table = table.set_column(
                table.schema.get_field_index("first_five_runs"),
                table.schema.field("first_five_runs"),
                pa.array(values, type=pa.int64()),
            )
            pq.write_table(
                table, path, version="2.6", compression="zstd",
                use_dictionary=False, write_statistics=False,
                data_page_version="1.0",
            )
            current = _reidentify_calibration_after_table_tamper(
                output_root, generation_path, filename,
            )

            with self.assertRaisesRegex(ValueError, "first-five.*base"):
                validate_calibration_generation(current)

    def test_park_claim_publication_requires_independent_frozen_anchor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            game = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            _write_compilable_bridge_publication(root / "pregame", game)
            trust = calibration_data_module.load_first_five_park_trust(
                pointer.pointer_path, root / "pregame"
            )
            self.assertEqual(trust.source_pointer.generation_id, pointer.generation_id)
            self.assertEqual(trust.park_anchors[game.game_id].park_id, "JAMSIL")
            self.assertIn(
                root / "pregame" / game.game_date.isoformat() / "final"
                / "v2-input" / "final-snapshot.json",
                trust.input_paths,
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted({
                    *pointer.manifest["source_hashes"], *trust.source_sha256,
                })),
                first_five_park_anchors=trust.park_anchors,
            )

            with self.assertRaisesRegex(ValueError, "independent.*park"):
                publish_calibration_generation(
                    generation,
                    root / "calibration",
                    builder_revision="b" * 40,
                    first_five_park_anchors=None,
                )

    def test_first_five_trust_snapshot_closes_exact_consumed_file_set(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            game = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            final = _write_compilable_bridge_publication(root / "pregame", game)
            before = len(os.listdir("/dev/fd"))

            trust = calibration_data_module.load_first_five_park_trust(
                pointer.pointer_path, root / "pregame"
            )

            after = len(os.listdir("/dev/fd"))
            final_names = {
                line.split("  ", 1)[1]
                for line in (final / "SHA256SUMS").read_text(
                    encoding="ascii"
                ).splitlines()
            }
            expected = {
                pointer.pointer_path,
                pointer.generation_path / "training-manifest-v3.json",
                *(
                    pointer.generation_path / filename
                    for filename in pointer.manifest["file_hashes"]
                ),
                final / "FINALIZED",
                final / "SHA256SUMS",
                *(final / name for name in final_names),
            }
            expected = {path.absolute() for path in expected}
            records = trust.consumed_files
            self.assertIs(type(records), tuple)
            self.assertEqual(
                tuple(record.path for record in records),
                tuple(sorted(expected)),
            )
            self.assertEqual(len(records), len({record.path for record in records}))
            self.assertEqual(before, after)
            self.assertIn(
                (final / "v2-input" / "game-context.json").absolute(),
                expected,
            )
            self.assertIn(
                (final / "sources" / "runtime" / "config-snapshot.yaml").absolute(),
                expected,
            )
            self.assertIn(
                (final / "sources" / "runtime" / "fitted-artifact.json").absolute(),
                expected,
            )
            for record in records:
                self.assertEqual(
                    record.sha256,
                    "sha256:" + hashlib.sha256(record.path.read_bytes()).hexdigest(),
                )

    def test_first_five_trust_snapshot_modes_are_umask_independent(self):
        for mask in (0o022, 0o077, 0o002, 0o000):
            with self.subTest(mask=oct(mask)), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                pointer = resolve_training_pointer(
                    self._canonical_pointer(root / "canonical")
                )
                game = next(
                    game for game in self.games if game.game_id == "20240401-LG-HH"
                )
                _write_compilable_bridge_publication(root / "pregame", game)
                inspected = False

                def inspect_snapshot(stage, snapshot_root):
                    nonlocal inspected
                    if stage != "after-capture":
                        return
                    inspected = True
                    self.assertEqual(stat.S_IMODE(snapshot_root.stat().st_mode), 0o700)
                    for path in snapshot_root.rglob("*"):
                        expected = 0o700 if path.is_dir() else 0o600
                        self.assertEqual(
                            stat.S_IMODE(path.stat().st_mode),
                            expected,
                            msg=str(path.relative_to(snapshot_root)),
                        )

                previous = os.umask(mask)
                try:
                    with patch.object(
                        calibration_data_module,
                        "_first_five_trust_snapshot_hook",
                        side_effect=inspect_snapshot,
                    ):
                        calibration_data_module.load_first_five_park_trust(
                            pointer.pointer_path, root / "pregame"
                        )
                finally:
                    os.umask(previous)
                self.assertTrue(inspected)

    def test_calibration_validation_uses_exact_held_current_pointer_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            first = publish_calibration_generation(
                generation,
                output_root,
                builder_revision="b" * 40,
            )
            current = output_root / "current"
            first_pointer_bytes = _json_bytes({
                "generation_id": first.generation_id,
                "manifest_hash": first.manifest_hash,
            })
            second = publish_calibration_generation(
                generation,
                output_root,
                builder_revision="c" * 40,
            )
            current.write_bytes(_json_bytes({
                "generation_id": second.generation_id,
                "manifest_hash": second.manifest_hash,
            }))
            current.chmod(0o600)
            self.assertNotEqual(first.generation_id, second.generation_id)
            self.assertNotEqual(current.read_bytes(), first_pointer_bytes)

            def restore_first_pointer(_opened):
                current.write_bytes(first_pointer_bytes)

            with patch.object(
                calibration_data_module,
                "_calibration_reader_hook",
                side_effect=restore_first_pointer,
            ):
                validated = validate_calibration_generation(
                    current,
                    current_pointer_bytes=first_pointer_bytes,
                )

            self.assertEqual(validated.generation_id, first.generation_id)
            expected = {
                first.manifest_path,
                *(
                    first.manifest_path.parent / filename
                    for filename in validated.manifest["file_hashes"]
                ),
            }
            self.assertEqual(
                {record.path for record in validated.consumed_files},
                {path.absolute() for path in expected},
            )
            self.assertEqual(current.read_bytes(), first_pointer_bytes)

    def test_fit_cli_rejects_every_consumed_trust_input_as_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            game = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            final = _write_compilable_bridge_publication(root / "pregame", game)
            source_table = pointer.generation_path / sorted(
                pointer.manifest["file_hashes"]
            )[0]
            candidates = (
                final / "v2-input" / "game-context.json",
                pointer.generation_path / "training-manifest-v3.json",
                source_table,
            )
            calibration_pointer = root / "calibration" / "current"
            calibration_pointer.parent.mkdir()
            calibration_pointer.write_bytes(_json_bytes({
                "generation_id": "g-" + "3" * 64,
                "manifest_hash": "sha256:" + "4" * 64,
            }))
            calibration_pointer.chmod(0o600)
            revision = FIRST_FIVE_REVISION
            generation = SimpleNamespace(
                manifest={
                    "family_statuses": {"first_five": "ready"},
                    "row_counts": {"first-five-training": 40},
                    "exclusions": {},
                },
                rows=(),
            )
            artifact = {
                "schema_version": "first-five-calibration.v1",
                "sha256": "sha256:" + "a" * 64,
            }

            for output in candidates:
                with self.subTest(output=output.name):
                    original = output.read_bytes()
                    stdout = StringIO()
                    stderr = StringIO()
                    with patch(
                        "analysis_tools.model_v2.cli.validate_calibration_generation",
                        return_value=generation,
                    ) as validate, patch(
                        "analysis_tools.model_v2.cli.fit_first_five_calibration",
                        return_value=artifact,
                    ), patch(
                        "analysis_tools.model_v2.cli.load_first_five_calibration",
                        return_value=object(),
                    ), patch(
                        "analysis_tools.model_v2.cli.first_five_calibration_builder_revision",
                        return_value=revision,
                    ), redirect_stdout(stdout), redirect_stderr(stderr):
                        code = model_v2_main([
                            "fit-first-five-calibration",
                            "--config", "config/model_v2.yaml",
                            "--training-pointer", str(calibration_pointer),
                            "--source-training-pointer", str(pointer.pointer_path),
                            "--frozen-pregame-root", str(root / "pregame"),
                            "--implementation-revision", revision,
                            "--seed", "20260909",
                            "--output", str(output),
                        ])

                    self.assertEqual(code, 2, msg=stdout.getvalue())
                    self.assertIn("aliases", stderr.getvalue())
                    validate.assert_not_called()
                    self.assertEqual(output.read_bytes(), original)

    def test_fit_cli_rejects_transient_final_park_aba_before_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            game = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            final = _write_compilable_bridge_publication(root / "pregame", game)
            original_files = {
                path.relative_to(final): path.read_bytes()
                for path in final.rglob("*")
                if path.is_file()
            }
            snapshot_path = final / "v2-input" / "final-snapshot.json"
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            target = next(
                row for row in snapshot["games"] if row["game_id"] == game.game_id
            )
            target["venue_id"] = "WRONG-PARK"
            snapshot_path.write_bytes(_json_bytes(snapshot))
            _rebind_live_bundle(final / "v2-input")
            _reseal_frozen_publication(final)

            def restore_after_capture(stage, _snapshot_root):
                if stage != "after-capture":
                    return
                for relative, data in original_files.items():
                    (final / relative).write_bytes(data)

            revision = FIRST_FIVE_REVISION
            generation = SimpleNamespace(
                manifest={
                    "family_statuses": {"first_five": "ready"},
                    "row_counts": {"first-five-training": 40},
                    "exclusions": {},
                },
                rows=(),
            )
            artifact = {
                "schema_version": "first-five-calibration.v1",
                "sha256": "sha256:" + "a" * 64,
            }
            output = root / "first-five.json"
            calibration_pointer = root / "calibration" / "current"
            calibration_pointer.parent.mkdir()
            calibration_pointer.write_bytes(_json_bytes({
                "generation_id": "g-" + "3" * 64,
                "manifest_hash": "sha256:" + "4" * 64,
            }))
            calibration_pointer.chmod(0o600)
            stdout = StringIO()
            stderr = StringIO()
            with patch.object(
                calibration_data_module,
                "_first_five_trust_snapshot_hook",
                side_effect=restore_after_capture,
                create=True,
            ), patch(
                "analysis_tools.model_v2.cli.validate_calibration_generation",
                return_value=generation,
            ) as validate, patch(
                "analysis_tools.model_v2.cli.fit_first_five_calibration",
                return_value=artifact,
            ), patch(
                "analysis_tools.model_v2.cli.load_first_five_calibration",
                return_value=object(),
            ), patch(
                "analysis_tools.model_v2.cli.first_five_calibration_builder_revision",
                return_value=revision,
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                code = model_v2_main([
                    "fit-first-five-calibration",
                    "--config", "config/model_v2.yaml",
                    "--training-pointer", str(calibration_pointer),
                    "--source-training-pointer", str(pointer.pointer_path),
                    "--frozen-pregame-root", str(root / "pregame"),
                    "--implementation-revision", revision,
                    "--seed", "20260909",
                    "--output", str(output),
                ])

            self.assertEqual(code, 2, msg=stdout.getvalue())
            self.assertIn("digest", stderr.getvalue())
            validate.assert_not_called()
            self.assertFalse(output.exists())
            self.assertEqual(
                {
                    path.relative_to(final): path.read_bytes()
                    for path in final.rglob("*")
                    if path.is_file()
                },
                original_files,
            )

    def test_resealed_foreign_park_claim_fails_against_frozen_source_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            game = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            foreign_game = replace(
                game,
                game_id=f"{game.game_id}-G2",
                source_game_id=f"{game.source_game_id}-foreign",
                scheduled_first_pitch=game.scheduled_first_pitch + timedelta(hours=3),
                label_available_at=game.label_available_at + timedelta(hours=3),
            )
            _write_compilable_bridge_publication(
                root / "pregame", game, additional_games=(foreign_game,)
            )
            trust = calibration_data_module.load_first_five_park_trust(
                pointer.pointer_path, root / "pregame",
            )
            frozen = _load_frozen_publication_evidence(
                root / "pregame", (game, foreign_game)
            )
            trusted_anchor = trust.park_anchors[game.game_id]
            foreign_anchor = frozen.park_anchors[foreign_game.game_id]
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted({
                    *pointer.manifest["source_hashes"], *trust.source_sha256,
                })),
                first_five_park_anchors={game.game_id: trusted_anchor},
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation,
                output_root,
                builder_revision="b" * 40,
                first_five_park_anchors={game.game_id: trusted_anchor},
            )
            with self.assertRaisesRegex(ValueError, "source training pointer"):
                validate_calibration_generation(
                    publication.manifest_path,
                    first_five_park_anchors=trust.park_anchors,
                    source_training_pointer=replace(
                        trust.source_pointer,
                        manifest_hash="sha256:" + "f" * 64,
                    ),
                )
            generation_path = publication.manifest_path.parent
            filename = "first-five-training-v1.parquet"
            path = generation_path / filename
            table = pq.read_table(path)
            rows = table.to_pylist()
            for row in rows:
                if row["game_id"] == game.game_id:
                    row["park_id"] = "WRONG-PARK"
                    row["source_sha256"] = sorted({
                        *row["source_sha256"], *foreign_anchor.source_sha256,
                    })
            table = pa.Table.from_pylist(rows, schema=table.schema)
            pq.write_table(
                table, path, version="2.6", compression="zstd",
                use_dictionary=False, write_statistics=False,
                data_page_version="1.0",
            )
            manifest_path = generation_path / calibration_data_module.CALIBRATION_MANIFEST
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            for binding in manifest["first_five_evidence_bindings"]:
                if binding["game_id"] == game.game_id:
                    binding["park_id"] = "WRONG-PARK"
                    binding["park_source_sha256"] = list(
                        foreign_anchor.source_sha256
                    )
            manifest_path.write_bytes(_json_bytes(manifest))
            current = _reidentify_calibration_after_table_tamper(
                output_root, generation_path, filename,
            )

            with self.assertRaisesRegex(ValueError, "independent.*park"):
                validate_calibration_generation(current)
            with self.assertRaisesRegex(ValueError, "verified source anchor"):
                validate_calibration_generation(
                    current, first_five_park_anchors={
                        game.game_id: trusted_anchor,
                    }, source_training_pointer=trust.source_pointer,
                )

    def test_deep_validation_rejects_reidentified_duplicate_calibration_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            filename = "first-five-training-v1.parquet"
            path = generation_path / filename
            table = pq.read_table(path)
            pq.write_table(
                pa.concat_tables((table, table.slice(0, 1))),
                path, version="2.6", compression="zstd", use_dictionary=False,
                write_statistics=False, data_page_version="1.0",
            )
            current = _reidentify_calibration_after_table_tamper(
                output_root, generation_path, filename,
            )

            with self.assertRaisesRegex(ValueError, "duplicate.*first-five"):
                validate_calibration_generation(current)

    def test_calibration_reader_rejects_parquet_replaced_after_descriptor_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            target = publication.manifest_path.parent / "first-five-training-v1.parquet"
            replacement = target.with_name("replacement.parquet")
            replacement.write_bytes(target.read_bytes())
            real_hash = calibration_data_module._hash_open_descriptor
            swapped = False

            def swap_after_hash(descriptor):
                nonlocal swapped
                digest = real_hash(descriptor)
                if not swapped and os.fstat(descriptor).st_ino == target.stat().st_ino:
                    target.replace(target.with_name("original.parquet"))
                    replacement.replace(target)
                    swapped = True
                return digest

            with patch.object(
                calibration_data_module, "_hash_open_descriptor",
                side_effect=swap_after_hash,
            ), self.assertRaisesRegex(ValueError, "changed during secure read"):
                validate_calibration_generation(publication.manifest_path)

    def test_same_content_concurrent_calibration_writers_are_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            with ThreadPoolExecutor(max_workers=2) as pool:
                publications = tuple(pool.map(
                    lambda _: publish_calibration_generation(
                        generation, output_root, builder_revision="b" * 40,
                    ),
                    range(2),
                ))

            self.assertEqual(publications[0], publications[1])
            self.assertEqual(len(tuple((output_root / "generations").glob("g-*"))), 1)

    def test_calibration_publication_detects_root_replacement_before_generation_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "parent" / "calibration"

            def replace_root(stage, handle):
                if stage == "before_generation_commit":
                    output_root.rename(output_root.with_name("displaced"))
                    output_root.mkdir()

            with patch.object(
                calibration_data_module, "_calibration_publication_hook",
                side_effect=replace_root,
                create=True,
            ), self.assertRaisesRegex(ValueError, "root.*changed"):
                publish_calibration_generation(
                    generation, output_root, builder_revision="b" * 40,
                )
            self.assertFalse((output_root / "current").exists())

    def test_calibration_publication_detects_ancestor_replacement_before_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            parent = root / "parent"
            output_root = parent / "calibration"

            def replace_ancestor(stage, _handle):
                if stage == "before_generation_commit":
                    parent.rename(root / "displaced-parent")
                    output_root.mkdir(parents=True)

            with patch.object(
                calibration_data_module, "_calibration_publication_hook",
                side_effect=replace_ancestor,
            ), self.assertRaisesRegex(ValueError, "root.*changed"):
                publish_calibration_generation(
                    generation, output_root, builder_revision="b" * 40,
                )
            self.assertFalse((output_root / "current").exists())

    def test_calibration_reader_applies_bounded_parquet_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )

            with patch.object(
                training_data_module, "MAX_PARQUET_ROW_GROUPS", 0,
            ), patch.object(
                training_data_module.pq.ParquetFile,
                "iter_batches",
                side_effect=AssertionError("decode must follow bounds preflight"),
            ) as decoder, self.assertRaisesRegex(ValueError, "row-group"):
                validate_calibration_generation(publication.manifest_path)
            decoder.assert_not_called()

    def test_handoff_and_conversion_rows_must_bind_to_base_identities(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            early = replace(
                target,
                pitchers=tuple(
                    replace(pitcher, outs=14)
                    if pitcher.starter and pitcher.team_id == "LG"
                    else pitcher
                    for pitcher in target.pitchers
                ),
            )
            games = tuple(
                early if game.game_id == early.game_id else game
                for game in self.games
            )
            dataset = build_training_rows(games, regular_season_only=True)
            canonical = root / "canonical"
            write_training_dataset(dataset, canonical, builder_commit="a" * 40)
            (canonical / "CURRENT").rename(canonical / "current")
            pointer = resolve_training_pointer(canonical / "current")
            generation = build_calibration_generation(
                source_dataset=dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            handoff = next(
                row for row in generation.handoff_rows
                if row.game_id == early.game_id and row.pitching_team_id == "LG"
            )
            bad_handoff = replace(handoff, starter_outs=13, bridge_outs=2)
            with self.assertRaisesRegex(ValueError, "starter_outs"):
                publish_calibration_generation(
                    replace(
                        generation,
                        handoff_rows=tuple(sorted(
                            (
                                bad_handoff if row == handoff else row
                                for row in generation.handoff_rows
                            ),
                            key=calibration_data_module._row_sort_key,
                        )),
                    ),
                    root / "bad-handoff",
                    builder_revision="b" * 40,
                )

            conversion = generation.conversion_rows[0]
            unknown_team = next(
                team for team in ("KT", "NC", "SSG")
                if team not in conversion.game_id.split("-")
            )
            bad_conversion = replace(
                conversion, batting_team_id=unknown_team,
            )
            with self.assertRaisesRegex(ValueError, "conversion.*base"):
                publish_calibration_generation(
                    replace(
                        generation,
                        conversion_rows=tuple(sorted(
                            (
                                bad_conversion if row == conversion else row
                                for row in generation.conversion_rows
                            ),
                            key=calibration_data_module._row_sort_key,
                        )),
                    ),
                    root / "bad-conversion",
                    builder_revision="b" * 40,
                )

    def test_deep_validation_rejects_reidentified_deleted_conversion_row(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            filename = "conversion-support-training-v2.parquet"
            path = generation_path / filename
            table = pq.read_table(path)
            self.assertGreater(table.num_rows, 0)
            pq.write_table(
                table.slice(1), path, version="2.6", compression="zstd",
                use_dictionary=False, write_statistics=False,
                data_page_version="1.0",
            )
            current = _reidentify_calibration_after_table_tamper(
                output_root, generation_path, filename,
            )

            with self.assertRaisesRegex(ValueError, "conversion.*base"):
                validate_calibration_generation(current)

    def test_deep_validation_rejects_reidentified_deleted_handoff_row(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            early = replace(
                target,
                pitchers=tuple(
                    replace(pitcher, outs=14)
                    if pitcher.starter and pitcher.team_id == "LG"
                    else pitcher
                    for pitcher in target.pitchers
                ),
            )
            games = tuple(
                early if game.game_id == early.game_id else game
                for game in self.games
            )
            dataset = build_training_rows(games, regular_season_only=True)
            canonical = root / "canonical"
            write_training_dataset(dataset, canonical, builder_commit="a" * 40)
            (canonical / "CURRENT").rename(canonical / "current")
            pointer = resolve_training_pointer(canonical / "current")
            generation = build_calibration_generation(
                source_dataset=dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            filename = "handoff-training-v1.parquet"
            path = generation_path / filename
            table = pq.read_table(path)
            self.assertGreater(table.num_rows, 0)
            pq.write_table(
                table.slice(1), path, version="2.6", compression="zstd",
                use_dictionary=False, write_statistics=False,
                data_page_version="1.0",
            )
            current = _reidentify_calibration_after_table_tamper(
                output_root, generation_path, filename,
            )

            with self.assertRaisesRegex(ValueError, "handoff.*base"):
                validate_calibration_generation(current)

    def test_deep_validation_rejects_reidentified_fabricated_handoff_lineage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            early = replace(
                target,
                pitchers=tuple(
                    replace(pitcher, outs=14)
                    if pitcher.starter and pitcher.team_id == "LG"
                    else pitcher
                    for pitcher in target.pitchers
                ),
            )
            games = tuple(
                early if game.game_id == early.game_id else game
                for game in self.games
            )
            dataset = build_training_rows(games, regular_season_only=True)
            canonical = root / "canonical"
            write_training_dataset(dataset, canonical, builder_commit="a" * 40)
            (canonical / "CURRENT").rename(canonical / "current")
            pointer = resolve_training_pointer(canonical / "current")
            generation = build_calibration_generation(
                source_dataset=dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            filename = "handoff-training-v1.parquet"
            path = generation_path / filename
            table = pq.read_table(path)
            values = table.to_pylist()
            self.assertGreater(len(values), 0)
            values[0]["source_sha256"] = ["sha256:" + "f" * 64]
            values[0]["official_bridge_runs"] = 999
            pq.write_table(
                pa.Table.from_pylist(values, schema=table.schema),
                path, version="2.6", compression="zstd", use_dictionary=False,
                write_statistics=False, data_page_version="1.0",
            )
            current = _reidentify_calibration_after_table_tamper(
                output_root, generation_path, filename,
            )

            with self.assertRaisesRegex(ValueError, "handoff.*source lineage"):
                validate_calibration_generation(current)

    def test_eligible_handoff_rejects_other_game_verified_evidence_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target_ids = {"20240401-LG-HH": "LG", "20240402-HH-LG": "HH"}
            games = tuple(
                replace(
                    game,
                    pitchers=tuple(
                        replace(pitcher, outs=14)
                        if pitcher.starter
                        and pitcher.team_id == target_ids.get(game.game_id)
                        else pitcher
                        for pitcher in game.pitchers
                    ),
                )
                if game.game_id in target_ids
                else game
                for game in self.games
            )
            dataset = build_training_rows(games, regular_season_only=True)
            canonical = root / "canonical"
            write_training_dataset(dataset, canonical, builder_commit="a" * 40)
            (canonical / "CURRENT").rename(canonical / "current")
            pointer = resolve_training_pointer(canonical / "current")
            official_by_game = {
                "20240401-LG-HH": "sha256:" + "a" * 64,
                "20240402-HH-LG": "sha256:" + "b" * 64,
            }
            labels = {}
            expectations = {}
            anchors = {}
            for game in games:
                team_id = target_ids.get(game.game_id)
                if team_id is None:
                    continue
                official = official_by_game[game.game_id]
                relay = game.source_hashes[0]
                labels[game.game_id] = (
                    NormalizedHandoffLabel(
                        team_id, 14, 1, 1, tuple(sorted({relay, official})),
                    ),
                )
                expectations[(game.game_id, team_id)] = (
                    0.8,
                    game.scheduled_first_pitch - timedelta(hours=1),
                    (official,),
                )
                anchors[(game.game_id, team_id)] = (
                    calibration_data_module._VerifiedHandoffEvidenceAnchor(
                        game.game_id,
                        team_id,
                        14,
                        1,
                        1,
                        (relay,),
                        (official,),
                    )
                )
            generation = build_calibration_generation(
                source_dataset=dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted({
                    *pointer.manifest["source_hashes"],
                    *official_by_game.values(),
                })),
                handoff_labels=labels,
                base_bridge_expectations=expectations,
                handoff_evidence_anchors=anchors,
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation,
                output_root,
                builder_revision="b" * 40,
                update_current=False,
            )
            generation_path = publication.manifest_path.parent
            filename = "handoff-training-v1.parquet"
            path = generation_path / filename
            table = pq.read_table(path)
            values = table.to_pylist()
            target = next(
                value for value in values
                if value["game_id"] == "20240401-LG-HH"
                and value["pitching_team_id"] == "LG"
            )
            starter = next(
                row for row in dataset.starter_appearances
                if row.game_id == target["game_id"] and row.team_id == "LG"
            )
            bullpen = next(
                row for row in dataset.bullpen_segments
                if row.game_id == target["game_id"] and row.team_id == "LG"
            )
            target["source_sha256"] = sorted({
                *starter.source_hashes,
                *bullpen.source_hashes,
                official_by_game["20240402-HH-LG"],
            })
            target["official_bridge_runs"] = 999
            pq.write_table(
                pa.Table.from_pylist(values, schema=table.schema),
                path, version="2.6", compression="zstd", use_dictionary=False,
                write_statistics=False, data_page_version="1.0",
            )
            current = _reidentify_calibration_after_table_tamper(
                output_root, generation_path, filename,
            )

            with self.assertRaisesRegex(ValueError, "same-game handoff evidence"):
                validate_calibration_generation(
                    current, handoff_evidence_anchors=anchors,
                )

    def test_eligible_handoff_validation_requires_independent_anchor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            game = replace(
                target,
                pitchers=tuple(
                    replace(pitcher, outs=14)
                    if pitcher.starter and pitcher.team_id == "LG"
                    else pitcher
                    for pitcher in target.pitchers
                ),
            )
            games = tuple(
                game if item.game_id == game.game_id else item
                for item in self.games
            )
            dataset = build_training_rows(games, regular_season_only=True)
            canonical = root / "canonical"
            write_training_dataset(dataset, canonical, builder_commit="a" * 40)
            (canonical / "CURRENT").rename(canonical / "current")
            pointer = resolve_training_pointer(canonical / "current")
            relay = game.source_hashes[0]
            official = "sha256:" + "a" * 64
            anchor = calibration_data_module._VerifiedHandoffEvidenceAnchor(
                game.game_id, "LG", 14, 1, 1, (relay,), (official,),
            )
            anchors = {(game.game_id, "LG"): anchor}
            generation = build_calibration_generation(
                source_dataset=dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted({
                    *pointer.manifest["source_hashes"], official,
                })),
                handoff_labels={game.game_id: (
                    NormalizedHandoffLabel(
                        "LG", 14, 1, 1, tuple(sorted({relay, official})),
                    ),
                )},
                base_bridge_expectations={(game.game_id, "LG"): (
                    0.8,
                    game.scheduled_first_pitch - timedelta(hours=1),
                    (official,),
                )},
                handoff_evidence_anchors=anchors,
            )
            publication = publish_calibration_generation(
                generation,
                root / "calibration",
                builder_revision="b" * 40,
                update_current=False,
            )

            with self.assertRaisesRegex(ValueError, "independent handoff evidence"):
                validate_calibration_generation(publication.manifest_path)

            validated = validate_calibration_generation(
                publication.manifest_path,
                handoff_evidence_anchors=anchors,
            )
            self.assertTrue(any(
                isinstance(row, HandoffTrainingRow) and row.eligible
                for row in validated.rows
            ))

    def test_base_validation_is_umask_independent_and_does_not_copy_parquet(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )

            previous_umask = os.umask(0o002)
            try:
                with patch.object(
                    calibration_data_module.tempfile,
                    "TemporaryDirectory",
                    side_effect=AssertionError("base validation must not copy Parquet"),
                ):
                    validated = validate_calibration_generation(
                        publication.manifest_path
                    )
            finally:
                os.umask(previous_umask)
            self.assertTrue(validated.rows)

    def test_manifest_extras_are_rejected_before_descriptor_fanout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            manifest = json.loads(publication.manifest_path.read_text(encoding="utf-8"))
            for index in range(96):
                filename = f"extra-{index:03d}.parquet"
                payload = f"extra-{index}".encode()
                (generation_path / filename).write_bytes(payload)
                manifest["file_hashes"][filename] = (
                    "sha256:" + hashlib.sha256(payload).hexdigest()
                )
            current = _reidentify_calibration_manifest(
                output_root, generation_path, manifest,
            )
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            constrained = min(48, hard)
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (constrained, hard))
                with self.assertRaisesRegex(ValueError, "file_hashes"):
                    validate_calibration_generation(current)
            finally:
                resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    def test_report_parent_symlink_swap_cannot_touch_source_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer_path = self._canonical_pointer(canonical_root)
            canonical_bytes = pointer_path.read_bytes()
            source_cache = root / "sources"
            frozen = root / "pregame"
            postgame = root / "postgame"
            report_parent = root / "checked-report-parent"
            for path in (source_cache, frozen, postgame, report_parent):
                path.mkdir()
            report_path = report_parent / "current"
            real_validate = calibration_data_module._validate_report_path_separation

            def swap_after_validation(*args, **kwargs):
                checked = real_validate(*args, **kwargs)
                report_parent.rename(root / "displaced-report-parent")
                report_parent.symlink_to(canonical_root, target_is_directory=True)
                return checked

            with patch.object(
                calibration_data_module,
                "_validate_report_path_separation",
                side_effect=swap_after_validation,
            ), self.assertRaisesRegex(ValueError, "symlink|root.*changed"):
                _run_calibration_preflight(
                    training_pointer=pointer_path,
                    source_cache=source_cache,
                    frozen_pregame_root=frozen,
                    official_postgame_root=postgame,
                    output_generation_root=root / "calibration",
                    output=report_path,
                    builder_revision="b" * 40,
                )
            self.assertEqual(pointer_path.read_bytes(), canonical_bytes)

    def test_preflight_serializes_report_and_pointer_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer_path = self._canonical_pointer(root / "canonical")
            pointer = resolve_training_pointer(pointer_path)
            rebuilt_dataset = replace(
                pointer.source_dataset.with_rows(
                    row
                    for row in pointer.source_dataset.all_rows
                    if calibration_data_module._in_calibration_partition(row.game_date)
                ),
                builder_commit=None,
            )
            source_cache = root / "sources"
            frozen = root / "pregame"
            postgame = root / "postgame"
            for path in (source_cache, frozen, postgame):
                path.mkdir()
            output_root = root / "calibration"
            report_path = root / "preflight.json"
            indexed = {
                source: (source_cache / f"{index}.json",)
                for index, source in enumerate(pointer.manifest["source_hashes"])
            }
            first_report_visible = threading.Event()
            release_first = threading.Event()
            second_entered_publication = threading.Event()

            def publication_hook(stage, report):
                if stage == "after_report" and report["builder_revision"] == "b" * 40:
                    first_report_visible.set()
                    self.assertTrue(release_first.wait(10))
                if stage == "before_report" and report["builder_revision"] == "c" * 40:
                    second_entered_publication.set()

            def run(revision):
                return _run_calibration_preflight(
                    training_pointer=pointer_path,
                    source_cache=source_cache,
                    frozen_pregame_root=frozen,
                    official_postgame_root=postgame,
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision=revision,
                )

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=publication_hook,
                create=True,
            ), ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(run, "b" * 40)
                second = None
                try:
                    self.assertTrue(first_report_visible.wait(10))
                    second = pool.submit(run, "c" * 40)
                    self.assertFalse(second_entered_publication.wait(0.25))
                finally:
                    release_first.set()
                first.result(timeout=20)
                self.assertIsNotNone(second)
                second.result(timeout=20)

            report = json.loads(report_path.read_text(encoding="utf-8"))
            current = json.loads(
                (output_root / "current").read_text(encoding="utf-8")
            )
            self.assertEqual(report["output_generation_id"], current["generation_id"])
            self.assertEqual(report["output_manifest_hash"], current["manifest_hash"])

    def test_preflight_serializes_same_report_across_distinct_generation_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            report_path = root / "preflight.json"
            first_root = root / "calibration-a"
            second_root = root / "calibration-b"
            first_entered = threading.Event()
            release_first = threading.Event()
            second_entered = threading.Event()

            def publication_hook(stage, report):
                if stage == "before_report" and report["builder_revision"] == "b" * 40:
                    first_entered.set()
                    self.assertTrue(release_first.wait(10))
                elif stage == "after_report" and report["builder_revision"] == "b" * 40:
                    raise OSError("injected first-writer failure")
                elif stage == "before_report" and report["builder_revision"] == "c" * 40:
                    second_entered.set()

            def run(output_root, revision):
                return _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision=revision,
                )

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=publication_hook,
            ), ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(run, first_root, "b" * 40)
                second = None
                serialized = False
                try:
                    self.assertTrue(first_entered.wait(10))
                    second = pool.submit(run, second_root, "c" * 40)
                    serialized = not second_entered.wait(1)
                finally:
                    release_first.set()
                with self.assertRaisesRegex(OSError, "first-writer failure"):
                    first.result(timeout=20)
                self.assertIsNotNone(second)
                second_report = second.result(timeout=20)

            self.assertTrue(serialized)
            self.assertFalse((first_root / "current").exists())
            second_current = json.loads(
                (second_root / "current").read_text(encoding="utf-8")
            )
            final_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(final_report, second_report)
            self.assertEqual(
                final_report["output_generation_id"],
                second_current["generation_id"],
            )
            self.assertEqual(
                final_report["output_manifest_hash"],
                second_current["manifest_hash"],
            )

    def test_crossed_authorities_share_global_coordinator_without_deadlock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            authority_a = root / "authority-a"
            authority_b = root / "authority-b"
            authority_a.mkdir()
            authority_b.mkdir()
            first_entered = threading.Event()
            release_first = threading.Event()
            second_entered = threading.Event()

            def transaction_hook(stage, report):
                if stage == "before_report" and report["builder_revision"] == "b" * 40:
                    first_entered.set()
                    self.assertTrue(release_first.wait(10))
                elif stage == "before_report" and report["builder_revision"] == "c" * 40:
                    second_entered.set()

            def run(generation_root, report_parent, revision):
                return _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=generation_root,
                    output=report_parent / f"report-{revision[0]}.json",
                    builder_revision=revision,
                )

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=transaction_hook,
            ), ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(
                    run, authority_a, authority_b, "b" * 40,
                )
                second = None
                try:
                    self.assertTrue(first_entered.wait(10))
                    second = pool.submit(
                        run, authority_b, authority_a, "c" * 40,
                    )
                    self.assertFalse(second_entered.wait(0.5))
                finally:
                    release_first.set()
                first.result(timeout=20)
                self.assertIsNotNone(second)
                second.result(timeout=20)

            self.assertTrue(second_entered.is_set())

    def test_global_journal_recovers_each_crash_phase_before_unrelated_call(self):
        for crash_stage in ("after_global_journal", "after_report", "after_pointer"):
            with self.subTest(crash_stage=crash_stage), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                case = self._preflight_case(root)
                first_root = root / "calibration-a"
                second_root = root / "calibration-b"
                first_report = root / "report-a.json"
                second_report = root / "report-b.json"
                predecessor = b'{"previous":"a"}\n'
                first_report.write_bytes(predecessor)
                crash_pending = True

                def transaction_hook(stage, report):
                    nonlocal crash_pending
                    if (
                        crash_pending
                        and stage == crash_stage
                        and report["builder_revision"] == "b" * 40
                    ):
                        crash_pending = False
                        raise KeyboardInterrupt(f"crash at {crash_stage}")

                def run(output_root, output, revision):
                    return _run_calibration_preflight(
                        training_pointer=case.pointer_path,
                        source_cache=case.source_cache,
                        frozen_pregame_root=case.frozen,
                        official_postgame_root=case.postgame,
                        output_generation_root=output_root,
                        output=output,
                        builder_revision=revision,
                    )

                with patch.object(
                    calibration_data_module,
                    "_index_verified_source_cache",
                    return_value=case.indexed,
                ), patch.object(
                    calibration_data_module,
                    "load_normalized_source_cache",
                    return_value=self.games,
                ), patch.object(
                    calibration_data_module,
                    "build_training_rows",
                    return_value=case.rebuilt_dataset,
                ), patch.object(
                    calibration_data_module,
                    "_preflight_transaction_hook",
                    side_effect=transaction_hook,
                ):
                    with self.assertRaisesRegex(KeyboardInterrupt, "crash at"):
                        run(first_root, first_report, "b" * 40)
                    self.assertTrue(self.coordinator_journal.exists())
                    journal = json.loads(
                        self.coordinator_journal.read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        set(journal["new_report"]), {"content_base64", "sha256"},
                    )
                    self.assertEqual(
                        set(journal["new_pointer"]), {"content_base64", "sha256"},
                    )

                    second = run(second_root, second_report, "c" * 40)
                    final = run(first_root, first_report, "b" * 40)

                self.assertFalse(self.coordinator_journal.exists())
                for output_root, output, report in (
                    (first_root, first_report, final),
                    (second_root, second_report, second),
                ):
                    current = json.loads(
                        (output_root / "current").read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        report["output_generation_id"], current["generation_id"]
                    )
                    self.assertEqual(
                        report["output_manifest_hash"], current["manifest_hash"]
                    )

    def test_direct_publication_cannot_recover_or_bypass_crashed_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            pointer = resolve_training_pointer(case.pointer_path)
            generation = build_calibration_generation(
                source_dataset=case.rebuilt_dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            crashed_root = root / "crashed-calibration"
            direct_root = root / "direct-calibration"
            crashed_report = root / "crashed-report.json"
            predecessor = b'{"previous":true}\n'
            crashed_report.write_bytes(predecessor)
            crash_pending = True

            def crash_after_report(stage, _report):
                nonlocal crash_pending
                if crash_pending and stage == "after_report":
                    crash_pending = False
                    raise KeyboardInterrupt("simulated preflight crash")

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=crash_after_report,
            ):
                with self.assertRaisesRegex(
                    KeyboardInterrupt, "simulated preflight crash",
                ):
                    _run_calibration_preflight(
                        training_pointer=case.pointer_path,
                        source_cache=case.source_cache,
                        frozen_pregame_root=case.frozen,
                        official_postgame_root=case.postgame,
                        output_generation_root=crashed_root,
                        output=crashed_report,
                        builder_revision="b" * 40,
                    )

            self.assertTrue(self.coordinator_journal.exists())
            with self.assertRaisesRegex(
                TrainingStoreError, "calibration preflight",
            ):
                publish_calibration_generation(
                    generation,
                    direct_root,
                    builder_revision="c" * 40,
                    update_current=True,
                )

            self.assertTrue(self.coordinator_journal.exists())
            self.assertNotEqual(crashed_report.read_bytes(), predecessor)
            self.assertFalse((crashed_root / "current").exists())
            self.assertFalse(direct_root.exists())

    def test_direct_current_writers_cannot_bypass_external_legacy_journal(self):
        for writer in ("commit", "publish"):
            with self.subTest(writer=writer), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                pointer = resolve_training_pointer(
                    self._canonical_pointer(root / "canonical")
                )
                generation = build_calibration_generation(
                    source_dataset=self.dataset,
                    games=self.games,
                    source_pointer=pointer,
                    verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
                )
                output_root = root / "calibration"
                publication = publish_calibration_generation(
                    generation,
                    output_root,
                    builder_revision="b" * 40,
                    update_current=False,
                )
                report_path = root / "external" / "reports" / "preflight.json"
                predecessor = b'{"previous":true}\n'
                journal = self._write_legacy_report_only_journal(
                    output_root=output_root,
                    report_path=report_path,
                    publication=publication,
                    previous_report=predecessor,
                )

                with self.assertRaisesRegex(
                    TrainingStoreError, "calibration preflight",
                ):
                    if writer == "commit":
                        calibration_data_module._commit_calibration_pointer(
                            output_root, publication,
                        )
                    else:
                        publish_calibration_generation(
                            generation,
                            output_root,
                            builder_revision="b" * 40,
                            update_current=True,
                        )

                self.assertEqual(report_path.read_bytes(), predecessor)
                self.assertTrue(journal.exists())
                self.assertFalse((output_root / "current").exists())

    def test_report_case_alias_cannot_hide_incomplete_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            first_root = root / "calibration-a"
            second_root = root / "calibration-b"
            first_report = root / "Report.json"
            alias_report = root / "report.json"
            predecessor = b'{"previous":true}\n'
            first_report.write_bytes(predecessor)
            crash_pending = True

            def crash_after_report(stage, report):
                nonlocal crash_pending
                if (
                    crash_pending
                    and stage == "after_report"
                    and report["builder_revision"] == "b" * 40
                ):
                    crash_pending = False
                    raise KeyboardInterrupt("case alias crash")

            def run(output_root, output, revision):
                return _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=output,
                    builder_revision=revision,
                )

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=crash_after_report,
            ):
                with self.assertRaisesRegex(KeyboardInterrupt, "case alias crash"):
                    run(first_root, first_report, "b" * 40)
                result = run(second_root, alias_report, "c" * 40)

            self.assertFalse(self.coordinator_journal.exists())
            self.assertFalse(
                (first_root / ".calibration-preflight-transaction-v1.json").exists()
            )
            current = json.loads(
                (second_root / "current").read_text(encoding="utf-8")
            )
            self.assertEqual(result["output_generation_id"], current["generation_id"])
            if os.path.samefile(first_report, alias_report):
                self.assertEqual(
                    json.loads(first_report.read_text(encoding="utf-8")), result,
                )
            else:
                self.assertEqual(first_report.read_bytes(), predecessor)

    def test_crash_after_report_is_detected_and_recovered_by_next_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer_path = self._canonical_pointer(root / "canonical")
            pointer = resolve_training_pointer(pointer_path)
            rebuilt_dataset = replace(
                pointer.source_dataset.with_rows(
                    row
                    for row in pointer.source_dataset.all_rows
                    if calibration_data_module._in_calibration_partition(row.game_date)
                ),
                builder_commit=None,
            )
            source_cache = root / "sources"
            frozen = root / "pregame"
            postgame = root / "postgame"
            for path in (source_cache, frozen, postgame):
                path.mkdir()
            output_root = root / "calibration"
            report_path = root / "preflight.json"
            previous_report = b'{"previous":true}\n'
            report_path.write_bytes(previous_report)
            indexed = {
                source: (source_cache / f"{index}.json",)
                for index, source in enumerate(pointer.manifest["source_hashes"])
            }
            crash_once = True

            def crash_after_report(stage, _report):
                nonlocal crash_once
                if crash_once and stage == "after_report":
                    crash_once = False
                    raise KeyboardInterrupt("simulated crash")

            def run():
                return _run_calibration_preflight(
                    training_pointer=pointer_path,
                    source_cache=source_cache,
                    frozen_pregame_root=frozen,
                    official_postgame_root=postgame,
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision="b" * 40,
                )

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=crash_after_report,
                create=True,
            ):
                with self.assertRaisesRegex(KeyboardInterrupt, "simulated crash"):
                    run()
                self.assertTrue(self.coordinator_journal.exists())
                with self.assertRaisesRegex(ValueError, "incomplete.*transaction"):
                    validate_calibration_generation(output_root / "current")

                report = run()

            self.assertFalse(self.coordinator_journal.exists())
            current = json.loads(
                (output_root / "current").read_text(encoding="utf-8")
            )
            self.assertEqual(report["output_generation_id"], current["generation_id"])
            self.assertEqual(report["output_manifest_hash"], current["manifest_hash"])

    def test_cleanup_interruption_keeps_global_journal_and_reader_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            output_root = root / "calibration-a"
            other_root = root / "calibration-b"
            report_path = root / "report-a.json"
            other_report = root / "report-b.json"
            predecessor = b'{"previous":true}\n'
            report_path.write_bytes(predecessor)
            crash_pending = True

            def interrupt_cleanup(stage, _report):
                nonlocal crash_pending
                if crash_pending and stage == "before_journal_cleanup":
                    crash_pending = False
                    raise KeyboardInterrupt("cleanup interruption")

            def run(output_generation_root, output, revision):
                return _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_generation_root,
                    output=output,
                    builder_revision=revision,
                )

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=interrupt_cleanup,
            ):
                with self.assertRaisesRegex(KeyboardInterrupt, "cleanup interruption"):
                    run(output_root, report_path, "b" * 40)
                self.assertTrue(self.coordinator_journal.exists())
                with self.assertRaisesRegex(ValueError, "incomplete.*transaction"):
                    validate_calibration_generation(output_root / "current")

                other = run(other_root, other_report, "c" * 40)

            self.assertFalse(self.coordinator_journal.exists())
            self.assertEqual(report_path.read_bytes(), predecessor)
            self.assertFalse((output_root / "current").exists())
            current = json.loads(
                (other_root / "current").read_text(encoding="utf-8")
            )
            self.assertEqual(other["output_generation_id"], current["generation_id"])

    def test_recovery_rejects_replaced_report_parent_by_descriptor_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            output_root = root / "calibration"
            report_parent = root / "reports"
            report_parent.mkdir()
            report_path = report_parent / "preflight.json"
            predecessor = b'{"previous":true}\n'
            report_path.write_bytes(predecessor)
            crash_once = True

            def crash_after_report(stage, _report):
                nonlocal crash_once
                if crash_once and stage == "after_report":
                    crash_once = False
                    raise KeyboardInterrupt("simulated crash")

            def run():
                return _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision="b" * 40,
                )

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=crash_after_report,
            ):
                with self.assertRaisesRegex(KeyboardInterrupt, "simulated crash"):
                    run()
                journal = self.coordinator_journal
                self.assertTrue(journal.exists())
                report_parent.rename(root / "displaced-reports")
                report_parent.mkdir()
                report_path.write_bytes(predecessor)

                with self.assertRaisesRegex(ValueError, "report parent identity"):
                    run()

            self.assertEqual(report_path.read_bytes(), predecessor)
            self.assertTrue(journal.exists())

    def test_cross_root_caller_recovers_report_journal_before_own_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            first_root = root / "calibration-a"
            second_root = root / "calibration-b"
            report_parent = root / "reports"
            report_parent.mkdir()
            report_path = report_parent / "preflight.json"
            predecessor = b'{"previous":true}\n'
            report_path.write_bytes(predecessor)
            crash_pending = True

            def crash_first_after_report(stage, report):
                nonlocal crash_pending
                if (
                    crash_pending
                    and stage == "after_report"
                    and report["builder_revision"] == "b" * 40
                ):
                    crash_pending = False
                    raise KeyboardInterrupt("simulated cross-root crash")

            def run(output_root, revision):
                return _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision=revision,
                )

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=crash_first_after_report,
            ):
                with self.assertRaisesRegex(KeyboardInterrupt, "cross-root crash"):
                    run(first_root, "b" * 40)
                self.assertTrue(self.coordinator_journal.exists())

                second_report = run(second_root, "c" * 40)
                second_current = json.loads(
                    (second_root / "current").read_text(encoding="utf-8")
                )
                self.assertEqual(
                    second_report["output_generation_id"],
                    second_current["generation_id"],
                )
                final_report = run(first_root, "b" * 40)

            first_current = json.loads(
                (first_root / "current").read_text(encoding="utf-8")
            )
            self.assertEqual(
                final_report["output_generation_id"],
                first_current["generation_id"],
            )
            self.assertEqual(
                final_report["output_manifest_hash"],
                first_current["manifest_hash"],
            )
            self.assertFalse(self.coordinator_journal.exists())
            self.assertFalse(
                (first_root / ".calibration-preflight-transaction-v1.json").exists()
            )
            self.assertFalse(
                (second_root / ".calibration-preflight-transaction-v1.json").exists()
            )

    def test_245_byte_report_name_rolls_back_and_retries_without_stranded_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            output_root = root / "calibration"
            report_parent = root / "reports"
            report_parent.mkdir()
            report_path = report_parent / (("r" * 240) + ".json")
            self.assertEqual(len(os.fsencode(report_path.name)), 245)
            predecessor = b'{"previous":true}\n'
            report_path.write_bytes(predecessor)
            fail_once = True

            def fail_after_report(stage, _report):
                nonlocal fail_once
                if fail_once and stage == "after_report":
                    fail_once = False
                    raise OSError("injected long-name failure")

            def run():
                return _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision="b" * 40,
                )

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=fail_after_report,
            ):
                with self.assertRaisesRegex(OSError, "long-name failure"):
                    run()
                self.assertEqual(report_path.read_bytes(), predecessor)

                report = run()

            current = json.loads(
                (output_root / "current").read_text(encoding="utf-8")
            )
            self.assertEqual(report["output_generation_id"], current["generation_id"])
            self.assertEqual(report["output_manifest_hash"], current["manifest_hash"])
            self.assertFalse(self.coordinator_journal.exists())
            self.assertFalse(self.coordinator_journal.exists())

    def test_legacy_root_and_marker_journals_are_recovered_without_misparse(self):
        for legacy_kind in ("root-v1", "report-marker-v1", "report-only-v1"):
            with self.subTest(legacy_kind=legacy_kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                case = self._preflight_case(root)
                output_root = root / "calibration"
                output_root.mkdir()
                report_parent = root / "reports"
                report_parent.mkdir()
                report_path = report_parent / "preflight.json"
                previous_report = b'{"previous":true}\n'
                previous_pointer = _json_bytes({
                    "generation_id": "g-" + "7" * 64,
                    "manifest_hash": "sha256:" + "8" * 64,
                })
                new_report = b'{"new":true}\n'
                new_pointer = _json_bytes({
                    "generation_id": "g-" + "9" * 64,
                    "manifest_hash": "sha256:" + "a" * 64,
                })
                report_path.write_bytes(new_report)
                (output_root / "current").write_bytes(new_pointer)
                root_info = output_root.stat()
                parent_info = report_parent.stat()
                transaction = {
                    "schema_version": "calibration-preflight-transaction.v1",
                    "generation_id": "g-" + "9" * 64,
                    "manifest_hash": "sha256:" + "a" * 64,
                    "generation_root_device": root_info.st_dev,
                    "generation_root_inode": root_info.st_ino,
                    "report_parent": str(report_parent.resolve()),
                    "report_parent_device": parent_info.st_dev,
                    "report_parent_inode": parent_info.st_ino,
                    "report_name": report_path.name,
                    "previous_report": _transaction_blob(previous_report),
                    "previous_pointer": _transaction_blob(previous_pointer),
                    "new_report_hash": (
                        "sha256:" + hashlib.sha256(new_report).hexdigest()
                    ),
                    "new_pointer_hash": (
                        "sha256:" + hashlib.sha256(new_pointer).hexdigest()
                    ),
                }
                root_journal = (
                    output_root / ".calibration-preflight-transaction-v1.json"
                )
                if legacy_kind == "root-v1":
                    root_journal.write_bytes(_json_bytes(transaction))
                    report_journal = None
                else:
                    transaction["generation_root"] = str(output_root.resolve())
                    journal_name = (
                        ".calibration-transaction-"
                        + hashlib.sha256(os.fsencode(report_path.name)).hexdigest()
                        + ".json"
                    )
                    report_journal = report_parent / journal_name
                    journal_bytes = _json_bytes(transaction)
                    report_journal.write_bytes(journal_bytes)
                    if legacy_kind == "report-marker-v1":
                        marker = {
                            "schema_version": (
                                "calibration-preflight-transaction-marker.v1"
                            ),
                            "journal_name": journal_name,
                            "journal_hash": (
                                "sha256:" + hashlib.sha256(journal_bytes).hexdigest()
                            ),
                            "generation_root": str(output_root.resolve()),
                            "generation_root_device": root_info.st_dev,
                            "generation_root_inode": root_info.st_ino,
                            "report_parent": str(report_parent.resolve()),
                            "report_parent_device": parent_info.st_dev,
                            "report_parent_inode": parent_info.st_ino,
                            "report_name": report_path.name,
                        }
                        root_journal.write_bytes(_json_bytes(marker))

                def fail_new_publication(stage, _report):
                    if stage == "before_report":
                        raise OSError("stop after legacy recovery")

                with patch.object(
                    calibration_data_module,
                    "_index_verified_source_cache",
                    return_value=case.indexed,
                ), patch.object(
                    calibration_data_module,
                    "load_normalized_source_cache",
                    return_value=self.games,
                ), patch.object(
                    calibration_data_module,
                    "build_training_rows",
                    return_value=case.rebuilt_dataset,
                ), patch.object(
                    calibration_data_module,
                    "_preflight_transaction_hook",
                    side_effect=fail_new_publication,
                ), self.assertRaisesRegex(OSError, "stop after legacy recovery"):
                    _run_calibration_preflight(
                        training_pointer=case.pointer_path,
                        source_cache=case.source_cache,
                        frozen_pregame_root=case.frozen,
                        official_postgame_root=case.postgame,
                        output_generation_root=output_root,
                        output=report_path,
                        builder_revision="b" * 40,
                    )

                self.assertEqual(report_path.read_bytes(), previous_report)
                self.assertEqual(
                    (output_root / "current").read_bytes(), previous_pointer,
                )
                self.assertFalse(root_journal.exists())
                if report_journal is not None:
                    self.assertFalse(report_journal.exists())
                self.assertFalse(self.coordinator_journal.exists())

    def test_incomplete_legacy_marker_fails_closed_with_stable_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            output_root = root / "calibration"
            output_root.mkdir()
            report_parent = root / "reports"
            report_parent.mkdir()
            report_path = report_parent / "preflight.json"
            predecessor = b'{"previous":true}\n'
            report_path.write_bytes(predecessor)
            root_info = output_root.stat()
            parent_info = report_parent.stat()
            journal_name = (
                ".calibration-transaction-"
                + hashlib.sha256(os.fsencode(report_path.name)).hexdigest()
                + ".json"
            )
            marker = {
                "schema_version": "calibration-preflight-transaction-marker.v1",
                "journal_name": journal_name,
                "journal_hash": "sha256:" + "1" * 64,
                "generation_root": str(output_root.resolve()),
                "generation_root_device": root_info.st_dev,
                "generation_root_inode": root_info.st_ino,
                "report_parent": str(report_parent.resolve()),
                "report_parent_device": parent_info.st_dev,
                "report_parent_inode": parent_info.st_ino,
                "report_name": report_path.name,
            }
            marker_path = (
                output_root / ".calibration-preflight-transaction-v1.json"
            )
            marker_path.write_bytes(_json_bytes(marker))

            with self.assertRaisesRegex(
                ValueError, "legacy_journal_requires_manual_recovery",
            ):
                _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision="b" * 40,
                )

            self.assertEqual(report_path.read_bytes(), predecessor)
            self.assertTrue(marker_path.exists())
            self.assertFalse(self.coordinator_journal.exists())

    def test_legacy_report_journal_is_recovered_through_apfs_case_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            output_root = root / "calibration"
            output_root.mkdir()
            report_parent = root / "reports"
            report_parent.mkdir()
            report_path = report_parent / "Report.json"
            alias_path = report_parent / "report.json"
            previous_report = b'{"previous":true}\n'
            previous_pointer = _json_bytes({
                "generation_id": "g-" + "7" * 64,
                "manifest_hash": "sha256:" + "8" * 64,
            })
            new_report = b'{"new":true}\n'
            new_pointer = _json_bytes({
                "generation_id": "g-" + "9" * 64,
                "manifest_hash": "sha256:" + "a" * 64,
            })
            report_path.write_bytes(new_report)
            if not alias_path.exists() or not os.path.samefile(report_path, alias_path):
                self.skipTest("case-insensitive APFS volume is required")
            (output_root / "current").write_bytes(new_pointer)
            root_info = output_root.stat()
            parent_info = report_parent.stat()
            transaction = {
                "schema_version": "calibration-preflight-transaction.v1",
                "generation_id": "g-" + "9" * 64,
                "manifest_hash": "sha256:" + "a" * 64,
                "generation_root": str(output_root.resolve()),
                "generation_root_device": root_info.st_dev,
                "generation_root_inode": root_info.st_ino,
                "report_parent": str(report_parent.resolve()),
                "report_parent_device": parent_info.st_dev,
                "report_parent_inode": parent_info.st_ino,
                "report_name": report_path.name,
                "previous_report": _transaction_blob(previous_report),
                "previous_pointer": _transaction_blob(previous_pointer),
                "new_report_hash": (
                    "sha256:" + hashlib.sha256(new_report).hexdigest()
                ),
                "new_pointer_hash": (
                    "sha256:" + hashlib.sha256(new_pointer).hexdigest()
                ),
            }
            journal_name = (
                ".calibration-transaction-"
                + hashlib.sha256(os.fsencode(report_path.name)).hexdigest()
                + ".json"
            )
            report_journal = report_parent / journal_name
            report_journal.write_bytes(_json_bytes(transaction))

            def stop_after_recovery(stage, _report):
                if stage == "before_report":
                    raise OSError("stop after case-alias recovery")

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=stop_after_recovery,
            ), self.assertRaisesRegex(OSError, "case-alias recovery"):
                _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=alias_path,
                    builder_revision="b" * 40,
                )

            self.assertEqual(report_path.read_bytes(), previous_report)
            self.assertEqual(
                (output_root / "current").read_bytes(), previous_pointer,
            )
            self.assertFalse(report_journal.exists())
            self.assertFalse(self.coordinator_journal.exists())

    def test_legacy_journal_recovers_through_parent_and_filename_case_aliases(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            pointer = resolve_training_pointer(case.pointer_path)
            generation = build_calibration_generation(
                source_dataset=case.rebuilt_dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation,
                output_root,
                builder_revision="b" * 40,
                update_current=False,
            )
            report_parent = root / "Reports"
            report_path = report_parent / "Report.json"
            predecessor = b'{"previous":true}\n'
            journal = self._write_legacy_report_only_journal(
                output_root=output_root,
                report_path=report_path,
                publication=publication,
                previous_report=predecessor,
            )
            alias_parent = root / "reports"
            alias_path = alias_parent / "report.json"
            if (
                not alias_parent.exists()
                or not os.path.samefile(report_parent, alias_parent)
                or not alias_path.exists()
                or not os.path.samefile(report_path, alias_path)
            ):
                self.skipTest("case-insensitive APFS volume is required")

            def stop_after_recovery(stage, _report):
                if stage == "before_report":
                    raise OSError("stop after parent-alias recovery")

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=stop_after_recovery,
            ), self.assertRaisesRegex(OSError, "parent-alias recovery"):
                _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=alias_path,
                    builder_revision="b" * 40,
                )

            self.assertEqual(report_path.read_bytes(), predecessor)
            self.assertFalse(journal.exists())
            self.assertFalse((output_root / "current").exists())
            self.assertFalse(self.coordinator_journal.exists())

    def test_legacy_report_journal_recovers_recorded_root_before_cross_root_call(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            pointer = resolve_training_pointer(case.pointer_path)
            generation = build_calibration_generation(
                source_dataset=case.rebuilt_dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            recorded_root = root / "calibration-a"
            caller_root = root / "calibration-b"
            publication = publish_calibration_generation(
                generation,
                recorded_root,
                builder_revision="b" * 40,
                update_current=False,
            )
            report_path = root / "reports" / "preflight.json"
            predecessor = b'{"previous":true}\n'
            journal = self._write_legacy_report_only_journal(
                output_root=recorded_root,
                report_path=report_path,
                publication=publication,
                previous_report=predecessor,
            )

            def stop_after_recovery(stage, _report):
                if stage == "before_report":
                    raise OSError("stop after cross-root legacy recovery")

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=stop_after_recovery,
            ), self.assertRaisesRegex(OSError, "cross-root legacy recovery"):
                _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=caller_root,
                    output=report_path,
                    builder_revision="c" * 40,
                )

            self.assertEqual(report_path.read_bytes(), predecessor)
            self.assertFalse(journal.exists())
            self.assertFalse((recorded_root / "current").exists())
            self.assertFalse((caller_root / "current").exists())
            self.assertFalse(self.coordinator_journal.exists())

    def test_malformed_coordinator_journal_fails_closed_without_raw_type_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            output_root = root / "calibration"
            report_path = root / "preflight.json"
            self.coordinator_root.mkdir()
            self.coordinator_journal.write_bytes(b"[]\n")

            with self.assertRaisesRegex(
                ValueError, "incomplete calibration preflight transaction is invalid",
            ):
                _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision="b" * 40,
                )

            self.assertTrue(self.coordinator_journal.exists())
            self.assertFalse(report_path.exists())
            self.assertFalse(output_root.exists())

    def test_inaccessible_coordinator_journal_fails_closed_with_stable_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            pointer = resolve_training_pointer(case.pointer_path)
            generation = build_calibration_generation(
                source_dataset=case.rebuilt_dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publication = publish_calibration_generation(
                generation, output_root, builder_revision="b" * 40,
            )
            current = output_root / "current"
            current.write_bytes(_json_bytes({
                "generation_id": publication.generation_id,
                "manifest_hash": publication.manifest_hash,
            }))
            current_bytes = current.read_bytes()
            report_path = root / "preflight.json"
            report_bytes = b'{"previous":true}\n'
            report_path.write_bytes(report_bytes)
            self.coordinator_root.mkdir(exist_ok=True)
            self.coordinator_journal.write_bytes(b"[]\n")
            self.coordinator_journal.chmod(0)
            try:
                with self.assertRaisesRegex(
                    ValueError, "calibration preflight coordinator is inaccessible",
                ):
                    validate_calibration_generation(current)

                with self.assertRaisesRegex(
                    ValueError, "calibration preflight coordinator is inaccessible",
                ):
                    _run_calibration_preflight(
                        training_pointer=case.pointer_path,
                        source_cache=case.source_cache,
                        frozen_pregame_root=case.frozen,
                        official_postgame_root=case.postgame,
                        output_generation_root=output_root,
                        output=report_path,
                        builder_revision="b" * 40,
                    )
            finally:
                self.coordinator_journal.chmod(0o600)

            self.assertEqual(current.read_bytes(), current_bytes)
            self.assertEqual(report_path.read_bytes(), report_bytes)
            self.assertTrue(self.coordinator_journal.exists())

    def test_coordinator_lock_preserves_unowned_git_publication_lock_sentinel(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.coordinator_root.mkdir()
            sentinel = self.coordinator_root / ".publication.lock"
            sentinel_bytes = b"unowned sentinel\n"
            sentinel.write_bytes(sentinel_bytes)
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )

            publish_calibration_generation(
                generation,
                root / "calibration",
                builder_revision="b" * 40,
            )

            self.assertEqual(sentinel.read_bytes(), sentinel_bytes)

    def test_25_mib_previous_current_is_rejected_before_visible_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case = self._preflight_case(root)
            output_root = root / "calibration"
            output_root.mkdir()
            current = output_root / "current"
            predecessor = b"x" * (25 * 1024 * 1024)
            current.write_bytes(predecessor)
            report_path = root / "preflight.json"
            report_predecessor = b'{"previous":true}\n'
            report_path.write_bytes(report_predecessor)

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=case.indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=case.rebuilt_dataset,
            ), self.assertRaisesRegex(ValueError, "current pointer"):
                _run_calibration_preflight(
                    training_pointer=case.pointer_path,
                    source_cache=case.source_cache,
                    frozen_pregame_root=case.frozen,
                    official_postgame_root=case.postgame,
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision="b" * 40,
                )

            self.assertEqual(current.read_bytes(), predecessor)
            self.assertEqual(report_path.read_bytes(), report_predecessor)
            self.assertFalse(self.coordinator_journal.exists())

    def test_previous_report_size_boundary_is_enforced_before_mutation(self):
        limit = 25 * 1024 * 1024
        for excess in (0, 1):
            with self.subTest(excess=excess), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                case = self._preflight_case(root)
                output_root = root / "calibration"
                output_root.mkdir()
                current = output_root / "current"
                current_predecessor = _json_bytes({
                    "generation_id": "g-" + "9" * 64,
                    "manifest_hash": "sha256:" + "8" * 64,
                })
                current.write_bytes(current_predecessor)
                report_path = root / "preflight.json"
                report_predecessor = b"r" * (limit + excess)
                report_path.write_bytes(report_predecessor)

                crash_pending = excess == 0

                def fail_transaction(stage, _report):
                    nonlocal crash_pending
                    if crash_pending and stage == "after_report":
                        crash_pending = False
                        raise KeyboardInterrupt("simulated boundary crash")
                    if excess == 0 and not crash_pending and stage == "before_report":
                        raise OSError("injected report transaction failure")

                patches = (
                    patch.object(
                        calibration_data_module,
                        "_index_verified_source_cache",
                        return_value=case.indexed,
                    ),
                    patch.object(
                        calibration_data_module,
                        "load_normalized_source_cache",
                        return_value=self.games,
                    ),
                    patch.object(
                        calibration_data_module,
                        "build_training_rows",
                        return_value=case.rebuilt_dataset,
                    ),
                    patch.object(
                        calibration_data_module,
                        "_preflight_transaction_hook",
                        side_effect=fail_transaction,
                    ),
                )
                with patches[0], patches[1], patches[2], patches[3]:
                    if excess == 0:
                        with self.assertRaisesRegex(
                            KeyboardInterrupt, "boundary crash",
                        ):
                            _run_calibration_preflight(
                                training_pointer=case.pointer_path,
                                source_cache=case.source_cache,
                                frozen_pregame_root=case.frozen,
                                official_postgame_root=case.postgame,
                                output_generation_root=output_root,
                                output=report_path,
                                builder_revision="b" * 40,
                            )
                        journal = self.coordinator_journal
                        self.assertLessEqual(
                            journal.stat().st_size,
                            calibration_data_module.MAX_CALIBRATION_TRANSACTION_BYTES,
                        )
                        with self.assertRaisesRegex(OSError, "transaction failure"):
                            _run_calibration_preflight(
                                training_pointer=case.pointer_path,
                                source_cache=case.source_cache,
                                frozen_pregame_root=case.frozen,
                                official_postgame_root=case.postgame,
                                output_generation_root=output_root,
                                output=report_path,
                                builder_revision="b" * 40,
                            )
                    else:
                        with self.assertRaisesRegex(ValueError, "bounded read|size limit"):
                            _run_calibration_preflight(
                                training_pointer=case.pointer_path,
                                source_cache=case.source_cache,
                                frozen_pregame_root=case.frozen,
                                official_postgame_root=case.postgame,
                                output_generation_root=output_root,
                                output=report_path,
                                builder_revision="b" * 40,
                            )

                self.assertEqual(report_path.read_bytes(), report_predecessor)
                self.assertEqual(current.read_bytes(), current_predecessor)
                self.assertFalse(self.coordinator_journal.exists())

    def test_verified_normalization_corruption_is_not_reported_as_scarcity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer_path = self._canonical_pointer(root / "canonical")
            pointer = resolve_training_pointer(pointer_path)
            source_cache = root / "sources"
            frozen = root / "pregame"
            postgame = root / "postgame"
            for value in (source_cache, frozen, postgame):
                value.mkdir()
            indexed = {
                source: (source_cache / f"{index}.json",)
                for index, source in enumerate(pointer.manifest["source_hashes"])
            }
            report = root / "report.json"

            with patch.object(
                calibration_data_module, "_index_verified_source_cache",
                return_value=indexed,
            ), patch.object(
                calibration_data_module, "load_normalized_source_cache",
                side_effect=calibration_data_module.TrainingDataError(
                    "verified source payload is malformed"
                ),
            ), self.assertRaisesRegex(
                calibration_data_module.TrainingDataError,
                "verified source payload is malformed",
            ):
                _run_calibration_preflight(
                    training_pointer=pointer_path,
                    source_cache=source_cache,
                    frozen_pregame_root=frozen,
                    official_postgame_root=postgame,
                    output_generation_root=root / "calibration",
                    output=report,
                    builder_revision="b" * 40,
                )
            self.assertFalse(report.exists())
            self.assertFalse((root / "calibration" / "current").exists())

    def test_missing_early_exit_relay_interval_is_an_explicit_handoff_exclusion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(root))
            target = next(game for game in self.games if game.game_id == "20240401-LG-HH")
            early_pitchers = tuple(
                replace(pitcher, outs=14)
                if pitcher.team_id == "LG" and pitcher.starter
                else pitcher
                for pitcher in target.pitchers
            )
            games = tuple(
                replace(target, pitchers=early_pitchers)
                if game.game_id == target.game_id
                else game
                for game in self.games
            )

            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
                handoff_labels={},
            )

            early = next(
                row
                for row in generation.handoff_rows
                if row.game_id == "20240401-LG-HH" and row.pitching_team_id == "LG"
            )
            self.assertEqual(
                early.exclusion_reasons, ("missing_handoff_relay_interval",)
            )
            self.assertIsNone(early.official_bridge_runs)
            self.assertIsNone(early.base_bridge_expected_runs)

    def test_handoff_base_is_scaled_to_exact_exposure_and_uses_latest_feature_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(root))
            target = next(game for game in self.games if game.game_id == "20240401-LG-HH")
            early_pitchers = tuple(
                replace(pitcher, outs=14)
                if pitcher.team_id == "LG" and pitcher.starter
                else pitcher
                for pitcher in target.pitchers
            )
            games = tuple(
                replace(target, pitchers=early_pitchers)
                if game.game_id == target.game_id
                else game
                for game in self.games
            )
            source_hash = target.source_hashes[0]
            bullpen_row = next(
                row
                for row in self.dataset.bullpen_segments
                if row.game_id == target.game_id and row.team_id == "LG"
            )
            base_as_of = bullpen_row.feature_as_of - timedelta(days=1)

            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
                handoff_labels={
                    target.game_id: (
                        NormalizedHandoffLabel("LG", 14, 1, 1, (source_hash,)),
                    )
                },
                base_bridge_expectations={
                    (target.game_id, "LG"): (1.2, base_as_of, (source_hash,))
                },
            )

            handoff = next(
                row
                for row in generation.handoff_rows
                if row.game_id == target.game_id and row.pitching_team_id == "LG"
            )
            self.assertAlmostEqual(handoff.base_bridge_expected_runs, 0.2)
            self.assertEqual(handoff.feature_as_of, bullpen_row.feature_as_of)

    def test_handoff_base_exposure_is_clamped_for_zero_out_starter(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(root))
            target = next(game for game in self.games if game.game_id == "20240401-LG-HH")
            games = tuple(
                replace(
                    target,
                    pitchers=tuple(
                        replace(pitcher, outs=0)
                        if pitcher.team_id == "LG" and pitcher.starter
                        else pitcher
                        for pitcher in target.pitchers
                    ),
                )
                if game.game_id == target.game_id
                else game
                for game in self.games
            )
            source_hash = target.source_hashes[0]

            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
                handoff_labels={
                    target.game_id: (
                        NormalizedHandoffLabel("LG", 0, 3, 1, (source_hash,)),
                    )
                },
                base_bridge_expectations={
                    (target.game_id, "LG"): (
                        1.2,
                        target.scheduled_first_pitch - timedelta(hours=1),
                        (source_hash,),
                    )
                },
            )

            handoff = next(
                row
                for row in generation.handoff_rows
                if row.game_id == target.game_id and row.pitching_team_id == "LG"
            )
            self.assertAlmostEqual(handoff.base_bridge_expected_runs, 1.8)

    def test_bound_compiler_bridge_and_canonical_official_make_handoff_eligible(self):
        target = next(
            game for game in self.games if game.game_id == "20240401-LG-HH"
        )
        game = replace(
            target,
            pitchers=tuple(
                replace(pitcher, outs=14)
                if pitcher.starter and pitcher.team_id == "LG"
                else pitcher
                for pitcher in target.pitchers
            ),
        )
        games = tuple(
            game if value.game_id == game.game_id else value
            for value in self.games
        )
        modified_dataset = build_training_rows(games, regular_season_only=True)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_compilable_bridge_publication(root / "pregame", game)
            official = _write_official_postgame(root / "official", game)
            _artifact, official_record = _read_official_handoff_result(
                root / "official", game,
            )
            frozen = _load_frozen_publication_evidence(
                root / "pregame", (game,),
            )

            park_anchor = frozen.park_anchors[game.game_id]
            self.assertEqual(park_anchor.park_id, "JAMSIL")
            self.assertTrue(park_anchor.source_sha256)

            key = (game.game_id, "LG")
            self.assertIn(key, frozen.bridge_expectations)
            self.assertNotIn(key, frozen.handoff_exclusion_reasons)
            bridge_mean, bridge_as_of, bridge_hashes = frozen.bridge_expectations[key]
            self.assertGreater(bridge_mean, 0)
            self.assertLess(bridge_as_of, game.scheduled_first_pitch)
            self.assertTrue(bridge_hashes)

            canonical_root = root / "canonical"
            write_training_dataset(
                modified_dataset, canonical_root, builder_commit="a" * 40,
            )
            (canonical_root / "CURRENT").rename(canonical_root / "current")
            pointer = resolve_training_pointer(canonical_root / "current")
            anchor = calibration_data_module._VerifiedHandoffEvidenceAnchor(
                game.game_id,
                "LG",
                14,
                1,
                1,
                (game.source_hashes[0],),
                tuple(sorted({
                    *official_record.source_hashes,
                    official_record.revision,
                })),
            )
            label = NormalizedHandoffLabel(
                "LG",
                14,
                1,
                1,
                anchor.source_sha256,
            )
            generation = build_calibration_generation(
                source_dataset=modified_dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted({
                    *pointer.manifest["source_hashes"],
                    *frozen.source_sha256,
                    *official_record.source_hashes,
                    official.revision,
                })),
                handoff_labels={game.game_id: (label,)},
                handoff_evidence_anchors={(game.game_id, "LG"): anchor},
                first_five_park_anchors=frozen.park_anchors,
                base_bridge_expectations=frozen.bridge_expectations,
                handoff_exclusion_reasons=frozen.handoff_exclusion_reasons,
            )
            batting_team_id = (
                game.home_team_id
                if game.away_team_id == "LG"
                else game.away_team_id
            )
            first_five = next(
                row for row in generation.first_five_rows
                if row.game_id == game.game_id and row.team_id == batting_team_id
            )
            self.assertEqual(first_five.park_id, "JAMSIL")
            self.assertEqual(first_five.starter_entry_band, "early")
            row = next(
                row for row in generation.handoff_rows
                if row.game_id == game.game_id and row.pitching_team_id == "LG"
            )
            self.assertTrue(row.eligible)
            self.assertAlmostEqual(
                row.base_bridge_expected_runs, bridge_mean / 6.0,
            )

            rebuilt_dataset = replace(
                pointer.source_dataset.with_rows(
                    source_row
                    for source_row in pointer.source_dataset.all_rows
                    if calibration_data_module._in_calibration_partition(
                        source_row.game_date
                    )
                ),
                builder_commit=None,
            )
            source_cache = root / "sources"
            source_cache.mkdir()
            indexed = {
                source: (source_cache / f"{index}.json",)
                for index, source in enumerate(pointer.manifest["source_hashes"])
            }

            def canonical_handoff(_source_cache, games, official_root):
                self.assertIn(game.game_id, {value.game_id for value in games})
                artifact, record = _read_official_handoff_result(
                    official_root, game,
                )
                authoritative = tuple(sorted(
                    set(record.source_hashes) | {record.revision}
                ))
                anchor = calibration_data_module._VerifiedHandoffEvidenceAnchor(
                    game.game_id,
                    "LG",
                    14,
                    1,
                    1,
                    (game.source_hashes[0],),
                    authoritative,
                )
                return calibration_data_module._HandoffEvidence(
                    labels={game.game_id: (NormalizedHandoffLabel(
                        "LG", 14, 1, 1, anchor.source_sha256,
                    ),)},
                    exclusion_reasons={},
                    anchors={(game.game_id, "LG"): anchor},
                    source_sha256=authoritative,
                )

            output_root = root / "calibration"
            report_path = root / "preflight.json"
            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_load_handoff_labels",
                side_effect=canonical_handoff,
            ) as handoff_loader:
                report = _run_calibration_preflight(
                    training_pointer=pointer.pointer_path,
                    source_cache=source_cache,
                    frozen_pregame_root=root / "pregame",
                    official_postgame_root=root / "official",
                    output_generation_root=output_root,
                    output=report_path,
                    builder_revision="b" * 40,
                )

            handoff_loader.assert_called_once()
            self.assertGreater(
                report["coverage"]["training_eligible"]["handoff"], 0
            )
            published = validate_calibration_generation(
                output_root / "current",
                handoff_evidence_anchors={
                    (game.game_id, "LG"): anchor.with_bridge_sources(
                        bridge_hashes
                    )
                },
                first_five_park_anchors=frozen.park_anchors,
            )
            self.assertTrue(any(
                published_row.eligible
                for published_row in published.rows
                if isinstance(published_row, HandoffTrainingRow)
                if published_row.game_id == game.game_id
                and published_row.pitching_team_id == "LG"
            ))

    def test_bridge_wrapper_independently_rejects_game_date_and_as_of_mismatch(self):
        game = next(
            game for game in self.games if game.game_id == "20240401-LG-HH"
        )
        with tempfile.TemporaryDirectory() as directory:
            final = _write_compilable_bridge_publication(
                Path(directory) / "pregame", game,
            )
            bundle_root = final / "v2-input"
            real_bundle = calibration_data_module.load_live_source_manifest(
                bundle_root / "manifest.json", bundle_root,
            )
            source_id = real_bundle.manifest.final_snapshot_source_id
            original_snapshot = real_bundle.payload(source_id)
            compiled = SimpleNamespace(baseball_input={
                "away_team": game.away_team_id,
                "home_team": game.home_team_id,
                "bullpen": {
                    "away": {"bridge_runs": 1.0},
                    "home": {"bridge_runs": 1.0},
                },
            })
            cases = {
                "game_date": "2024-04-02",
                "source_captured_at": (
                    game.scheduled_first_pitch + timedelta(minutes=1)
                ).isoformat(),
            }
            for field, value in cases.items():
                with self.subTest(field=field):
                    snapshot = json.loads(json.dumps(original_snapshot))
                    snapshot["games"][0][field] = value
                    fake_bundle = SimpleNamespace(
                        manifest=real_bundle.manifest,
                        references=real_bundle.references,
                        payload=lambda requested, current=snapshot: (
                            current
                            if requested == source_id
                            else real_bundle.payload(requested)
                        ),
                    )
                    with patch.object(
                        calibration_data_module,
                        "load_live_source_manifest",
                        return_value=fake_bundle,
                    ), patch.object(
                        calibration_data_module,
                        "compile_live_game",
                        return_value=compiled,
                    ):
                        expectations, exclusions, _sources, _conversion = (
                            calibration_data_module._bridge_expectations_from_publication(
                                final, (game,), (SOURCE_HASH,),
                            )
                        )

                    self.assertEqual(expectations, {})
                    self.assertEqual(
                        exclusions[(game.game_id, game.away_team_id)],
                        ("invalid_bound_frozen_handoff_evidence",),
                    )

    def test_malformed_handoff_game_does_not_erase_valid_game(self):
        source_games = [
            game for game in self.games if game.game_id in {
                "20240401-LG-HH", "20240402-HH-LG",
            }
        ]
        games = tuple(
            replace(
                game,
                pitchers=tuple(
                    replace(pitcher, outs=14)
                    if pitcher.starter and index == 0
                    else pitcher
                    for index, pitcher in enumerate(game.pitchers)
                ),
            )
            for game in source_games
        )
        valid = games[0]
        valid_starter = next(pitcher for pitcher in valid.pitchers if pitcher.starter)
        official_hash = "sha256:" + "9" * 64
        anchor = calibration_data_module._VerifiedHandoffEvidenceAnchor(
            valid.game_id,
            valid_starter.team_id,
            14,
            1,
            1,
            (valid.source_hashes[0],),
            (official_hash,),
        )
        label = NormalizedHandoffLabel(
            valid_starter.team_id,
            14,
            1,
            1,
            anchor.source_sha256,
        )

        with patch(
            "analysis_tools.model_v2.calibration_data._load_handoff_game",
            side_effect=[
                ((label,), (anchor,), (official_hash,)),
                ValueError("bad relay envelope"),
            ],
        ):
            evidence = _load_handoff_labels(
                Path("unused-cache"),
                games,
                Path("unused-postgame"),
            )

        self.assertEqual(evidence.labels[valid.game_id], (label,))
        self.assertEqual(
            evidence.anchors[(valid.game_id, valid_starter.team_id)], anchor,
        )
        self.assertIn(official_hash, evidence.source_sha256)
        malformed = games[1]
        malformed_team = next(
            pitcher.team_id for pitcher in malformed.pitchers
            if pitcher.starter and pitcher.outs < 15
        )
        self.assertEqual(
            evidence.exclusion_reasons[(malformed.game_id, malformed_team)],
            ("malformed_handoff_evidence",),
        )
        with tempfile.TemporaryDirectory() as directory:
            pointer = resolve_training_pointer(
                self._canonical_pointer(Path(directory) / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted(
                    set(pointer.manifest["source_hashes"]) | {official_hash}
                )),
                handoff_labels=evidence.labels,
                handoff_evidence_anchors=evidence.anchors,
                handoff_exclusion_reasons=evidence.exclusion_reasons,
                base_bridge_expectations={
                    (valid.game_id, valid_starter.team_id): (
                        0.8,
                        valid.scheduled_first_pitch - timedelta(hours=1),
                        (valid.source_hashes[0],),
                    )
                },
            )
        valid_row = next(
            row
            for row in generation.handoff_rows
            if row.game_id == valid.game_id
            and row.pitching_team_id == valid_starter.team_id
        )
        malformed_row = next(
            row
            for row in generation.handoff_rows
            if row.game_id == malformed.game_id
            and row.pitching_team_id == malformed_team
        )
        self.assertTrue(valid_row.eligible)
        self.assertFalse(malformed_row.eligible)
        self.assertEqual(
            malformed_row.exclusion_reasons,
            ("malformed_handoff_evidence",),
        )

    def test_handoff_loader_derives_anchor_from_exact_verified_relay_record(self):
        target = next(
            game for game in self.games if game.game_id == "20240401-LG-HH"
        )
        game = replace(
            target,
            pitchers=tuple(
                replace(pitcher, outs=14)
                if pitcher.starter and pitcher.team_id == "LG"
                else pitcher
                for pitcher in target.pitchers
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            cache = SourceSnapshotCache(
                Path(directory) / "sources",
                clock=lambda: game.scheduled_first_pitch + timedelta(hours=4),
            )
            common = {
                "source": "naver",
                "game_date": game.game_date,
                "game_id": game.game_id,
                "endpoint": "https://example.test/game",
                "http_metadata": {"status": 200},
            }
            cache.store(
                kind="record",
                params={},
                payload={"record": True},
                normalized=({
                    "game_id": game.game_id,
                    "team_batting": ({"inning_runs": (0,)},),
                },),
                **common,
            )
            relay = cache.store(
                kind="relay-inning-01",
                params={"inning": 1},
                payload={"relay": True},
                normalized=({
                    "game_id": game.game_id,
                    "source_event_id": "1-bottom-1",
                    "inning": 1,
                    "half": "bottom",
                    "outs": 0,
                    "bases": (False, False, False),
                    "outcome": None,
                },),
                **common,
            )
            official_revision = "sha256:" + "a" * 64
            canonical_label = NormalizedHandoffLabel(
                "LG", 14, 1, 1, (relay.payload_hash,),
            )
            official_record = SimpleNamespace(
                source_hashes=(relay.payload_hash,),
                revision=official_revision,
            )

            with patch.object(
                calibration_data_module,
                "_handoff_labels_from_cache",
                return_value=(canonical_label,),
            ), patch.object(
                calibration_data_module,
                "_read_official_handoff_result",
                return_value=(object(), official_record),
            ):
                labels, anchors, sources = (
                    calibration_data_module._load_handoff_game(
                        cache, game, Path(directory) / "official",
                    )
                )

            self.assertEqual(
                sources, tuple(sorted({official_revision, relay.payload_hash})),
            )
            self.assertEqual(len(anchors), 1)
            anchor = anchors[0]
            self.assertEqual(anchor.game_id, game.game_id)
            self.assertEqual(anchor.relay_source_sha256, (relay.payload_hash,))
            self.assertEqual(
                anchor.official_source_sha256,
                tuple(sorted({official_revision, relay.payload_hash})),
            )
            self.assertEqual(labels[0].source_sha256, anchor.source_sha256)

    def test_official_handoff_uses_canonical_latest_correction_reader(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            data_root = Path(directory) / "data"
            postgame_root = data_root / "postgame"
            postgame_root.mkdir(parents=True)
            with patch(
                "analysis_tools.model_v2.calibration_data.read_latest_artifact",
                side_effect=FileNotFoundError,
            ) as reader:
                with self.assertRaisesRegex(ValueError, "official_postgame_missing"):
                    _read_official_handoff_result(postgame_root, game)

            reader.assert_called_once_with(
                data_root,
                "postgame",
                game.game_id,
                game_date=game.game_date,
            )

    def test_missing_source_hashes_defer_every_affected_family_without_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer_path = self._canonical_pointer(canonical_root)
            pointer_bytes = pointer_path.read_bytes()
            source_cache = root / "sources"
            source_cache.mkdir()
            frozen = root / "pregame"
            frozen.mkdir()
            postgame = root / "postgame"
            postgame.mkdir()
            output_root = root / "calibration"
            report_path = root / "preflight.json"

            report = _run_calibration_preflight(
                training_pointer=pointer_path,
                source_cache=source_cache,
                frozen_pregame_root=frozen,
                official_postgame_root=postgame,
                output_generation_root=output_root,
                output=report_path,
                builder_revision="b" * 40,
            )

            self.assertEqual(report["status"], "deferred")
            self.assertTrue(report["missing_source_sha256"])
            self.assertEqual(
                set(report["family_statuses"].values()), {"deferred"}
            )
            missing = set(report["missing_source_sha256"])
            self.assertTrue(report["family_missing_source_sha256"]["first_five"])
            self.assertTrue(
                report["family_missing_source_sha256"]["run_conversion"]
            )
            self.assertEqual(
                report["family_missing_source_sha256"]["handoff"],
                [],
            )
            self.assertTrue(all(
                set(values).issubset(missing)
                for values in report["family_missing_source_sha256"].values()
            ))
            self.assertFalse((output_root / "current").exists())
            self.assertEqual(pointer_path.read_bytes(), pointer_bytes)
            self.assertEqual(
                report_path.read_bytes(),
                (json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n").encode(),
            )

    def test_preflight_report_cannot_target_canonical_training_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer_path = self._canonical_pointer(canonical_root)
            pointer_bytes = pointer_path.read_bytes()
            source_cache = root / "sources"
            frozen = root / "pregame"
            postgame = root / "postgame"
            for path in (source_cache, frozen, postgame):
                path.mkdir()

            with self.assertRaisesRegex(ValueError, "report path"):
                _run_calibration_preflight(
                    training_pointer=pointer_path,
                    source_cache=source_cache,
                    frozen_pregame_root=frozen,
                    official_postgame_root=postgame,
                    output_generation_root=root / "calibration",
                    output=pointer_path,
                    builder_revision="b" * 40,
                )

            self.assertEqual(pointer_path.read_bytes(), pointer_bytes)

    def test_preflight_report_cannot_overlap_calibration_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer_path = self._canonical_pointer(root / "canonical")
            source_cache = root / "sources"
            frozen = root / "pregame"
            postgame = root / "postgame"
            for path in (source_cache, frozen, postgame):
                path.mkdir()
            output_root = root / "calibration"

            for index, relative_report in enumerate((
                Path("."),
                Path("report.json"),
                Path("current"),
            )):
                output_root = root / f"calibration-{index}"
                report_path = (
                    output_root
                    if relative_report == Path(".")
                    else output_root / relative_report
                )
                with self.subTest(report_path=report_path):
                    with self.assertRaisesRegex(ValueError, "report path"):
                        _run_calibration_preflight(
                            training_pointer=pointer_path,
                            source_cache=source_cache,
                            frozen_pregame_root=frozen,
                            official_postgame_root=postgame,
                            output_generation_root=output_root,
                            output=report_path,
                            builder_revision="b" * 40,
                        )
                    self.assertFalse((output_root / "current").exists())

    def test_report_write_failure_preserves_both_current_pointers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer_path = self._canonical_pointer(root / "canonical")
            canonical_bytes = pointer_path.read_bytes()
            pointer = resolve_training_pointer(pointer_path)
            rebuilt_dataset = replace(
                pointer.source_dataset.with_rows(
                    row
                    for row in pointer.source_dataset.all_rows
                    if calibration_data_module._in_calibration_partition(row.game_date)
                ),
                builder_commit=None,
            )
            source_cache = root / "sources"
            frozen = root / "pregame"
            postgame = root / "postgame"
            for path in (source_cache, frozen, postgame):
                path.mkdir()
            output_root = root / "calibration"
            output_root.mkdir()
            calibration_pointer = output_root / "current"
            previous = _json_bytes({
                "generation_id": "g-" + "9" * 64,
                "manifest_hash": "sha256:" + "8" * 64,
            })
            calibration_pointer.write_bytes(previous)
            report_path = root / "preflight.json"
            indexed = {
                source: (source_cache / f"{index}.json",)
                for index, source in enumerate(pointer.manifest["source_hashes"])
            }
            def fail_report(stage, _report):
                if stage == "before_report":
                    raise OSError("injected report failure")

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_preflight_transaction_hook",
                side_effect=fail_report,
            ):
                with self.assertRaisesRegex(OSError, "injected report failure"):
                    _run_calibration_preflight(
                        training_pointer=pointer_path,
                        source_cache=source_cache,
                        frozen_pregame_root=frozen,
                        official_postgame_root=postgame,
                        output_generation_root=output_root,
                        output=report_path,
                        builder_revision="b" * 40,
                    )

            self.assertEqual(pointer_path.read_bytes(), canonical_bytes)
            self.assertEqual(calibration_pointer.read_bytes(), previous)

    def test_pointer_commit_failure_rolls_back_report_and_both_pointers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pointer_path = self._canonical_pointer(root / "canonical")
            canonical_bytes = pointer_path.read_bytes()
            pointer = resolve_training_pointer(pointer_path)
            rebuilt_dataset = replace(
                pointer.source_dataset.with_rows(
                    row
                    for row in pointer.source_dataset.all_rows
                    if calibration_data_module._in_calibration_partition(row.game_date)
                ),
                builder_commit=None,
            )
            source_cache = root / "sources"
            frozen = root / "pregame"
            postgame = root / "postgame"
            for path in (source_cache, frozen, postgame):
                path.mkdir()
            output_root = root / "calibration"
            output_root.mkdir()
            calibration_pointer = output_root / "current"
            previous_pointer = _json_bytes({
                "generation_id": "g-" + "9" * 64,
                "manifest_hash": "sha256:" + "8" * 64,
            })
            calibration_pointer.write_bytes(previous_pointer)
            report_path = root / "preflight.json"
            previous_report = b'{"previous":true}\n'
            report_path.write_bytes(previous_report)
            indexed = {
                source: (source_cache / f"{index}.json",)
                for index, source in enumerate(pointer.manifest["source_hashes"])
            }
            def fail_after_pointer_replace(stage, _handle):
                if stage == "after_pointer":
                    raise OSError("injected pointer commit failure")

            with patch.object(
                calibration_data_module,
                "_index_verified_source_cache",
                return_value=indexed,
            ), patch.object(
                calibration_data_module,
                "load_normalized_source_cache",
                return_value=self.games,
            ), patch.object(
                calibration_data_module,
                "build_training_rows",
                return_value=rebuilt_dataset,
            ), patch.object(
                calibration_data_module,
                "_calibration_publication_hook",
                side_effect=fail_after_pointer_replace,
            ):
                with self.assertRaisesRegex(OSError, "pointer commit failure"):
                    _run_calibration_preflight(
                        training_pointer=pointer_path,
                        source_cache=source_cache,
                        frozen_pregame_root=frozen,
                        official_postgame_root=postgame,
                        output_generation_root=output_root,
                        output=report_path,
                        builder_revision="b" * 40,
                    )

            self.assertEqual(pointer_path.read_bytes(), canonical_bytes)
            self.assertEqual(calibration_pointer.read_bytes(), previous_pointer)
            self.assertEqual(report_path.read_bytes(), previous_report)


if __name__ == "__main__":
    unittest.main()
