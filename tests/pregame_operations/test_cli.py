from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from analysis_tools.model_v2.live_pipeline import threshold_snapshot_hash
from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.model_v2.v1_shadow import (
    canonical_json_hash as v1_artifact_hash,
)
from analysis_tools.pregame_operations.cli import (
    _DescriptorOperationFactory,
    _approved_v1_freeze_hash,
    _build_context,
    _load_context,
    _materialize_resume_v1,
    _persist_context,
    _result_payload,
    _verify_existing_v1_root,
    _verified_frozen_input_hash,
    main,
)
from analysis_tools.pregame_operations.contracts import OperationState
from analysis_tools.pregame_operations.runner import OperationResult
from analysis_tools.pregame_operations.v1_slate import (
    V1_ARTIFACT_STORE_REVISION,
)
from analysis_tools.pregame_operations.visual import build_visual_manifest
from analysis_tools.pregame_operations import cli as cli_module
from analysis_tools.pregame_pipeline.orchestrator import PipelineRun
from analysis_tools.pregame_pipeline import publisher as publisher_module
from analysis_tools.pregame_pipeline.prepared_cache import canonical_json_bytes


GAME_DATE = date(2026, 7, 23)
FIRST_PITCH = "2026-07-23T18:30:00+09:00"
NOW = datetime.fromisoformat("2026-07-23T17:55:00+09:00")
HASH_2 = "sha256:" + "2" * 64
HASH_3 = "sha256:" + "3" * 64


def _players(prefix):
    return [
        {
            "slot": slot,
            "player_id": f"{prefix}{slot}",
            "name": f"{prefix} Player {slot}",
            "position": "CF",
            "bats": "R",
        }
        for slot in range(1, 10)
    ]


def _lineup_document(*, phase):
    return {
        "game_date": GAME_DATE.isoformat(),
        "captured_at": "2026-07-23T17:00:00+09:00",
        "phase": phase,
        "games": [
            {
                "game_id": "G1",
                "away": "NC",
                "home": "LG",
                "away_lineup": _players("A"),
                "home_lineup": _players("H"),
                "away_starter": {
                    "player_id": "SP1",
                    "name": "Away Starter",
                    "hand": "R",
                },
                "home_starter": {
                    "player_id": "SP2",
                    "name": "Home Starter",
                    "hand": "L",
                },
                "scheduled_first_pitch": FIRST_PITCH,
                "venue": "Fixture Park",
            }
        ],
    }


def _raw_profile(player_id):
    return {
        "player_id": player_id,
        "season": 2026,
        "observed_at": "2026-07-23T17:00:00+09:00",
        "stuffStats": [
            {
                "stuff": "fastball",
                "avg": 0.300,
                "total": 10,
            }
        ],
        "velocityAvg": [
            {"label": "~120", "avg": 0.200, "abs": 2},
            {"label": "120~135", "avg": 0.250, "abs": 4},
            {"label": "135~150", "avg": 0.300, "abs": 6},
            {"label": "150+", "avg": 0.350, "abs": 8},
        ],
    }


def _state():
    return OperationState(
        schema_version="pregame-operation.v1",
        game_date=GAME_DATE.isoformat(),
        request_received_at="2026-07-23T17:48:00+09:00",
        lineup_captured_at="2026-07-23T17:49:00+09:00",
        prepare_ready_at="2026-07-23T17:50:00+09:00",
        analysis_ready_at="2026-07-23T17:52:00+09:00",
        v1_received_at=None,
        published_at=None,
        resume_count=0,
        source_retry_count=0,
        checkpoints=(),
    )


class _FakeFactory:
    def __init__(self):
        self.calls = []

    def build(self, context, *, phase, v1_capture_root=None):
        self.calls.append((context, phase, v1_capture_root))
        return object()


class PregameDayCliTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        source_versions = (
            Path(__file__).resolve().parents[2]
            / "analysis-model"
            / "versions"
        )
        target_versions = self.root / "analysis-model" / "versions"
        target_versions.mkdir(parents=True)
        for name in ("v1-frozen.json", "v1-frozen.md"):
            shutil.copyfile(source_versions / name, target_versions / name)
        self.expected = self.root / "expected.json"
        self.final = self.root / "final.json"
        self.inputs = self.root / "inputs.json"
        self.expected.write_bytes(
            canonical_json_bytes(_lineup_document(phase="EXPECTED"))
        )
        self.final.write_bytes(
            canonical_json_bytes(_lineup_document(phase="FINAL"))
        )
        profiles = {
            player_id: _raw_profile(player_id)
            for player_id in [
                *(f"A{slot}" for slot in range(1, 10)),
                *(f"H{slot}" for slot in range(1, 10)),
            ]
        }
        manifest = build_visual_manifest(
            profiles,
            player_game_ids={player_id: ("G1",) for player_id in profiles},
            game_first_pitches={"G1": FIRST_PITCH},
        )
        self.inputs.write_bytes(
            canonical_json_bytes(
                {
                    "schema_version": "pregame-operation-inputs.v1",
                    "game_date": GAME_DATE.isoformat(),
                    "reliable_player_ids": sorted(profiles),
                    "visual_manifest": manifest,
                    "raw_visual_profiles": profiles,
                    "starter_profiles": {},
                    "baseball_evidence": {},
                    "market_thresholds": {},
                    "game_context": {},
                    "approved_exclusions": [],
                }
            )
        )

    def test_approved_v1_freeze_hash_uses_pinned_rulebook_metadata(self):
        metadata = json.loads(
            (
                self.root / "analysis-model/versions/v1-frozen.json"
            ).read_text(encoding="utf-8")
        )

        self.assertEqual(
            _approved_v1_freeze_hash(self.root),
            f"sha256:{metadata['sha256']}",
        )

    def test_approved_v1_freeze_hash_rejects_metadata_and_snapshot_mutation(self):
        metadata_path = (
            self.root / "analysis-model/versions/v1-frozen.json"
        )
        snapshot_path = self.root / "analysis-model/versions/v1-frozen.md"
        original_metadata = metadata_path.read_bytes()
        metadata = json.loads(original_metadata)
        metadata["byte_length"] += 1
        metadata_path.write_bytes(canonical_json_bytes(metadata))
        with self.assertRaisesRegex(ValueError, "V1 freeze"):
            _approved_v1_freeze_hash(self.root)

        metadata_path.write_bytes(original_metadata)
        snapshot_path.write_bytes(snapshot_path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "V1 freeze"):
            _approved_v1_freeze_hash(self.root)

    def test_approved_v1_freeze_hash_rejects_symlinked_metadata(self):
        metadata_path = (
            self.root / "analysis-model/versions/v1-frozen.json"
        )
        real = metadata_path.with_name("real-v1-frozen.json")
        metadata_path.rename(real)
        metadata_path.symlink_to(real)

        with self.assertRaisesRegex(ValueError, "symlink"):
            _approved_v1_freeze_hash(self.root)

    def test_approved_v1_freeze_hash_rejects_final_check_race(self):
        metadata_path = (
            self.root / "analysis-model/versions/v1-frozen.json"
        )

        def replace_metadata():
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            metadata["source_commit"] = "0" * 40
            metadata_path.write_bytes(canonical_json_bytes(metadata))

        with (
            patch(
                "analysis_tools.pregame_operations.cli."
                "_before_v1_freeze_final_check",
                side_effect=replace_metadata,
                create=True,
            ),
            self.assertRaisesRegex(ValueError, "V1 freeze changed"),
        ):
            _approved_v1_freeze_hash(self.root)

    def run_cli(self, *args, factory=None, result=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        operation = result or OperationResult(
            status="awaiting_v1",
            state=_state(),
            metrics={
                "user_wait_seconds": 240.0,
                "external_wait_seconds": 20.0,
                "operator_wait_seconds": 100.0,
                "compute_seconds": 120.0,
                "budget": {
                    "absolute_seconds": 600.0,
                    "remaining_seconds": 360.0,
                },
                "targeted_player_ids": ["H9"],
                "missing_player_ids": [],
            },
            run_id="run-1",
            staging_root=self.root / "staging/run-1",
            reused_stages=("prepare", "analysis"),
        )
        with (
            patch(
                "analysis_tools.pregame_operations.cli.prepare_operation",
                return_value=operation,
            ),
            patch(
                "analysis_tools.pregame_operations.cli.finalize_operation",
                return_value=operation,
            ),
            patch(
                "analysis_tools.pregame_operations.cli.resume_operation",
                return_value=operation,
            ),
            patch(
                "analysis_tools.pregame_operations.cli.operation_status",
                return_value=operation,
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(
                list(args),
                factory=factory or _FakeFactory(),
                clock=lambda: NOW,
            )
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        return code, json.loads(lines[0]), stderr.getvalue()

    def write_actual_v2_staging(self, *, run_id="run-1"):
        from analysis_tools.pregame_pipeline.orchestrator import finalize_day
        from tests.pregame_pipeline.test_orchestrator import OrchestratorTest

        fixture = OrchestratorTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        game = fixture._game("G1", "NC", "LG")
        expected, final = fixture._write_lineups([game])
        fixture._write_prepared([game])
        finalized = finalize_day(
            fixture._options(expected_path=expected, final_path=final)
        )
        staging = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "staging"
            / run_id
        )
        bundle = staging / "v2-input"
        output = staging / "v2-output" / GAME_DATE.isoformat()
        shutil.copytree(finalized.staging_root / "v2-input", bundle)
        shutil.copytree(
            finalized.staging_root / "v2-output" / GAME_DATE.isoformat(),
            output,
        )
        shutil.copyfile(
            finalized.staging_root / "analysis-packet.json",
            staging / "analysis-packet.json",
        )
        shutil.copyfile(
            finalized.staging_root / "analysis-packet.md",
            staging / "analysis-packet.md",
        )
        fitted = self.root / "data/fitted/v2-initial.json"
        fitted.parent.mkdir(parents=True)
        shutil.copyfile(fixture.fitted_path, fitted)
        config = self.root / "config/model_v2.yaml"
        config.parent.mkdir(parents=True)
        shutil.copyfile(fixture.config_path, config)
        frozen_hash = _verified_frozen_input_hash(staging)
        artifact_path = output / "G1.json"
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        slate_path = output / "slate.json"
        slate = json.loads(slate_path.read_text(encoding="utf-8"))
        slate["games"]["G1"]["artifact_path"] = str(artifact_path)
        slate["artifact_root"] = str(staging / "v2-output")
        slate["slate_hash"] = publisher_module._hash_json(
            {key: value for key, value in slate.items() if key != "slate_hash"}
        )
        slate_path.write_bytes(canonical_json_bytes(slate))
        pipeline = json.loads(
            (
                finalized.staging_root / "pipeline-run.json"
            ).read_text(encoding="utf-8")
        )
        pipeline["run_id"] = run_id
        pipeline["status"] = "v1_input_required"
        pipeline["staging_root"] = str(staging)
        (staging / "pipeline-run.json").write_bytes(
            canonical_json_bytes(pipeline)
        )
        return staging, frozen_hash, artifact

    def write_v1_slate(self, frozen_hash, *, side="NC"):
        payload = {
            "schema_version": "v1-pregame-slate.v1",
            "game_date": GAME_DATE.isoformat(),
            "frozen_input_hash": frozen_hash,
            "generated_at": "2026-07-23T17:50:00+09:00",
            "games": [
                {
                    "game_id": "G1",
                    "side": side,
                    "run_line": {"team_id": side, "line": -1.5},
                    "first_five": side,
                    "totals": {
                        "full_game": "under",
                        "first_five": "over",
                    },
                    "explicit_score": [5, 2],
                    "priority_scores": [
                        {
                            "product": "full_game_side",
                            "selection": f"{side} 승",
                            "score": 80,
                        }
                    ],
                    "narrative": f"{side} has the verified pregame edge.",
                }
            ],
        }
        path = self.root / "v1-slate.json"
        path.write_bytes(canonical_json_bytes(payload))
        return path, payload

    def test_status_reports_complete_operational_shape_without_fetch(self):
        _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        code, payload, stderr = self.run_cli(
            "status",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
        )

        self.assertEqual(code, 3)
        self.assertEqual(stderr, "")
        self.assertEqual(payload["status"], "awaiting_v1")
        self.assertEqual(payload["remaining_stage"], "v1")
        self.assertLessEqual(payload["budget"]["absolute_seconds"], 600)
        self.assertEqual(payload["elapsed"]["compute_seconds"], 120.0)
        self.assertEqual(payload["cache_readiness"]["targeted_player_ids"], ["H9"])
        self.assertEqual(payload["games"], {"blocked": 0, "completed": 0, "partial": 0})
        self.assertIn("parity", payload)
        self.assertIn("v2_counts", payload)
        self.assertIsNone(payload["published_root"])
        self.assertEqual(payload["reused_stages"], ["prepare", "analysis"])

    def test_status_not_started_is_success_and_does_not_require_context(self):
        code, payload, _stderr = self.run_cli(
            "status",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            result=OperationResult(
                status="not_started",
                state=None,
                metrics={
                    "budget": {
                        "absolute_seconds": 600.0,
                        "remaining_seconds": 600.0,
                    }
                },
            ),
        )

        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "not_started")
        self.assertEqual(payload["remaining_stage"], "prepare")

    def test_prepare_persists_hashed_context_and_uses_default_inputs(self):
        default = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "operation-inputs.json"
        )
        default.parent.mkdir(parents=True)
        default.write_bytes(self.inputs.read_bytes())
        factory = _FakeFactory()

        code, _payload, _stderr = self.run_cli(
            "prepare",
            "--date",
            GAME_DATE.isoformat(),
            "--expected-lineups",
            str(self.expected),
            "--repo",
            str(self.root),
            factory=factory,
            result=OperationResult(
                status="prepared",
                state=_state(),
                metrics={
                    "budget": {
                        "absolute_seconds": 600.0,
                        "remaining_seconds": 500.0,
                    }
                },
            ),
        )

        self.assertEqual(code, 0)
        context = _load_context(self.root, GAME_DATE)
        self.assertEqual(Path(context["inputs"]["path"]), default.resolve())
        self.assertEqual(factory.calls[0][1], "prepare")

    def test_legacy_context_can_coexist_with_compatible_new_stage_records(self):
        legacy = _build_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=None,
            inputs_path=self.inputs,
        )
        legacy_path = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "operation-context.json"
        )
        legacy_path.parent.mkdir(parents=True)
        legacy_path.write_bytes(canonical_json_bytes(legacy))

        self.assertEqual(_load_context(self.root, GAME_DATE), legacy)

        current = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )

        self.assertEqual(_load_context(self.root, GAME_DATE), current)
        self.assertEqual(
            json.loads(legacy_path.read_text(encoding="utf-8")),
            legacy,
        )

    def test_legacy_context_rejects_incompatible_new_stage_fork(self):
        legacy = _build_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        legacy_path = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "operation-context.json"
        )
        legacy_path.parent.mkdir(parents=True)
        legacy_path.write_bytes(canonical_json_bytes(legacy))

        alternate_final = self.root / "alternate-final.json"
        alternate = _lineup_document(phase="FINAL")
        alternate["games"][0]["home_lineup"][0]["player_id"] = "ALT1"
        alternate_final.write_bytes(canonical_json_bytes(alternate))
        _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=alternate_final,
            inputs_path=self.inputs,
        )

        with self.assertRaisesRegex(ValueError, "operation context fork"):
            _load_context(self.root, GAME_DATE)

    def test_context_rejects_tampered_bound_file(self):
        _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        self.final.write_text('{"tampered":true}', encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "context file hash mismatch"):
            _load_context(self.root, GAME_DATE)

    def test_frozen_bundle_checksum_rejects_tampered_snapshot(self):
        bundle = self.root / "staging/v2-input"
        bundle.mkdir(parents=True)
        snapshot = bundle / "final-snapshot.json"
        snapshot.write_bytes(canonical_json_bytes({"games": []}))
        digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        (bundle / "SHA256SUMS").write_text(
            f"{digest}  final-snapshot.json\n", encoding="ascii"
        )

        self.assertTrue(
            _verified_frozen_input_hash(bundle.parent).startswith("sha256:")
        )
        snapshot.write_bytes(canonical_json_bytes({"games": ["tampered"]}))
        with self.assertRaisesRegex(
            ValueError, "checksum marker does not match bundle"
        ):
            _verified_frozen_input_hash(bundle.parent)

    def test_descriptor_factory_derives_slate_from_final_lineup(self):
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )

        options = _DescriptorOperationFactory(
            clock=lambda: NOW
        ).build(context, phase="final")

        self.assertEqual(options.compile_inputs.slate.phase, "FINAL")
        self.assertEqual(options.compile_inputs.slate.games[0].away.team_id, "NC")
        self.assertEqual(options.confirmed_lineups, self.final.resolve())
        fetched = options.visual_provider.fetch_many(
            ("A1", "H9", "MISSING"), timeout_seconds=1.0
        )
        self.assertEqual(set(fetched), {"A1", "H9"})
        self.assertEqual(options.candidate_player_game_ids, ())

    def test_descriptor_factory_binds_canonical_candidate_roster(self):
        payload = json.loads(self.inputs.read_text(encoding="utf-8"))
        body = {
            "schema_version": "pregame-candidate-roster.v1",
            "game_date": GAME_DATE.isoformat(),
            "players": [
                {"player_id": "C1", "game_ids": ["G1"]},
                {"player_id": "C2", "game_ids": ["G1"]},
            ],
        }
        payload["candidate_roster"] = {
            **body,
            "roster_hash": canonical_json_hash(body),
        }
        self.inputs.write_bytes(canonical_json_bytes(payload))
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=None,
            inputs_path=self.inputs,
        )

        options = _DescriptorOperationFactory(
            clock=lambda: NOW
        ).build(context, phase="prepare")

        self.assertEqual(
            options.candidate_player_game_ids,
            (("C1", ("G1",)), ("C2", ("G1",))),
        )

        payload["candidate_roster"]["players"].reverse()
        roster = payload["candidate_roster"]
        roster_body = {
            key: value for key, value in roster.items()
            if key != "roster_hash"
        }
        roster["roster_hash"] = canonical_json_hash(roster_body)
        self.inputs.write_bytes(canonical_json_bytes(payload))
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=None,
            inputs_path=self.inputs,
        )
        with self.assertRaisesRegex(ValueError, "candidate roster.*canonical"):
            _DescriptorOperationFactory(clock=lambda: NOW).build(
                context, phase="prepare"
            )

    def test_raw_profile_descriptor_prefetches_candidate_without_manifest(self):
        payload = json.loads(self.inputs.read_text(encoding="utf-8"))
        payload.pop("visual_manifest")
        payload["raw_visual_profiles"]["C1"] = _raw_profile("C1")
        body = {
            "schema_version": "pregame-candidate-roster.v1",
            "game_date": GAME_DATE.isoformat(),
            "players": [{"player_id": "C1", "game_ids": ["G1"]}],
        }
        payload["candidate_roster"] = {
            **body,
            "roster_hash": canonical_json_hash(body),
        }
        self.inputs.write_bytes(canonical_json_bytes(payload))
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=None,
            inputs_path=self.inputs,
        )

        options = _DescriptorOperationFactory(
            clock=lambda: NOW
        ).build(context, phase="prepare")

        candidate = options.compile_inputs.visual_manifest["players"]["C1"]
        self.assertEqual(candidate["status"], "raw_ready")
        self.assertEqual(candidate["game_ids"], ["G1"])
        self.assertEqual(
            options.visual_provider.fetch_many(
                ("C1",), timeout_seconds=1.0
            )["C1"]["player_id"],
            "C1",
        )

    def test_descriptor_factory_rechecks_context_hash_at_point_of_read(self):
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        payload = json.loads(self.inputs.read_text(encoding="utf-8"))
        payload["game_context"] = {"tampered": True}
        self.inputs.write_bytes(canonical_json_bytes(payload))

        with self.assertRaisesRegex(ValueError, "context file hash mismatch"):
            _DescriptorOperationFactory(clock=lambda: NOW).build(
                context, phase="final"
            )

    def test_descriptor_slate_payload_is_rejected_instead_of_trusted(self):
        payload = json.loads(self.inputs.read_text(encoding="utf-8"))
        payload["slate"] = {"game_date": "1999-01-01"}
        self.inputs.write_bytes(canonical_json_bytes(payload))
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )

        with self.assertRaisesRegex(ValueError, "unexpected operation input fields"):
            _DescriptorOperationFactory(clock=lambda: NOW).build(
                context, phase="final"
            )

    def test_resume_materializes_directory_from_verified_staging_binding(self):
        staging, frozen_hash, artifact = self.write_actual_v2_staging()
        v1_slate = {
            "schema_version": "v1-pregame-slate.v1",
            "game_date": GAME_DATE.isoformat(),
            "frozen_input_hash": frozen_hash,
            "generated_at": "2026-07-23T17:50:00+09:00",
            "games": [
                {
                    "game_id": "G1",
                    "side": "NC",
                    "run_line": {"team_id": "NC", "line": -1.5},
                    "first_five": "NC",
                    "totals": {
                        "full_game": "under",
                        "first_five": "over",
                    },
                    "explicit_score": [5, 2],
                    "priority_scores": [
                        {
                            "product": "full_game_side",
                            "selection": "NC 승",
                            "score": 80,
                        }
                    ],
                    "narrative": "NC has the verified pregame edge.",
                }
            ],
        }
        v1_path = self.root / "v1-slate.json"
        v1_path.write_bytes(canonical_json_bytes(v1_slate))

        root = _materialize_resume_v1(
            self.root,
            GAME_DATE,
            v1_path,
            OperationResult(
                status="awaiting_v1",
                state=_state(),
                metrics={},
                run_id="run-1",
                staging_root=staging,
            ),
            clock=lambda: NOW,
        )

        self.assertTrue(root.is_dir())
        capture = json.loads((root / "G1.json").read_text(encoding="utf-8"))
        self.assertEqual(
            capture["v1_freeze_hash"],
            _approved_v1_freeze_hash(self.root),
        )
        self.assertEqual(
            capture["threshold_snapshot_hash"],
            threshold_snapshot_hash(
                artifact["market_evaluation"]["threshold_snapshot"]
            ),
        )
        self.assertEqual(
            capture["artifact_store"]["revision"],
            V1_ARTIFACT_STORE_REVISION,
        )

    def test_resume_derives_binding_from_actual_v2_schema(self):
        staging, frozen_hash, artifact = self.write_actual_v2_staging()
        v1_path, v1_payload = self.write_v1_slate(frozen_hash)

        root = _materialize_resume_v1(
            self.root,
            GAME_DATE,
            v1_path,
            OperationResult(
                status="awaiting_v1",
                state=_state(),
                metrics={},
                run_id="run-1",
                staging_root=staging,
            ),
            clock=lambda: NOW,
        )

        capture = json.loads((root / "G1.json").read_text(encoding="utf-8"))
        self.assertEqual(
            capture["v1_freeze_hash"],
            _approved_v1_freeze_hash(self.root),
        )
        self.assertEqual(
            capture["threshold_snapshot_hash"],
            threshold_snapshot_hash(
                artifact["market_evaluation"]["threshold_snapshot"]
            ),
        )
        self.assertEqual(
            capture["artifact_store"]["revision"],
            V1_ARTIFACT_STORE_REVISION,
        )

    def test_resume_never_rereads_original_final_snapshot_after_validation(self):
        staging, frozen_hash, _artifact = self.write_actual_v2_staging()
        v1_path, _v1_payload = self.write_v1_slate(frozen_hash)
        original = cli_module._read_secure_json

        def reject_final_snapshot_reread(root, path, *, label):
            if label == "final snapshot":
                raise AssertionError("original final snapshot was reread")
            return original(root, path, label=label)

        with patch.object(
            cli_module,
            "_read_secure_json",
            side_effect=reject_final_snapshot_reread,
        ):
            capture_root = _materialize_resume_v1(
                self.root,
                GAME_DATE,
                v1_path,
                OperationResult(
                    status="awaiting_v1",
                    state=_state(),
                    metrics={},
                    run_id="run-1",
                    staging_root=staging,
                ),
                clock=lambda: NOW,
            )

        self.assertTrue((capture_root / "G1.json").is_file())

    def test_frozen_bundle_replacement_during_hash_is_rejected(self):
        staging, _frozen_hash, _artifact = self.write_actual_v2_staging()
        bundle = staging / "v2-input"
        moved = bundle.with_name("v2-input-moved")

        def replace_bundle(_bundle_fd, _identity):
            bundle.rename(moved)
            bundle.mkdir()

        with (
            patch(
                "analysis_tools.pregame_operations.cli."
                "_before_frozen_bundle_final_check",
                side_effect=replace_bundle,
                create=True,
            ),
            self.assertRaisesRegex(ValueError, "frozen bundle changed"),
        ):
            _verified_frozen_input_hash(staging)

    def test_existing_capture_replacement_during_comparison_is_rejected(self):
        staging, frozen_hash, _artifact = self.write_actual_v2_staging()
        v1_path, slate = self.write_v1_slate(frozen_hash)
        current = OperationResult(
            status="awaiting_v1",
            state=_state(),
            metrics={},
            run_id="run-1",
            staging_root=staging,
        )
        capture_root = _materialize_resume_v1(
            self.root,
            GAME_DATE,
            v1_path,
            current,
            clock=lambda: NOW,
        )
        capture = json.loads(
            (capture_root / "G1.json").read_text(encoding="utf-8")
        )
        binding = {
            "G1": {
                key: capture[key]
                for key in (
                    "game_id",
                    "away_team_id",
                    "home_team_id",
                    "scheduled_first_pitch",
                    "v1_freeze_hash",
                    "threshold_snapshot_hash",
                )
            }
        }
        binding["G1"]["frozen_input_hash"] = frozen_hash
        binding["G1"]["artifact_store_revision"] = (
            V1_ARTIFACT_STORE_REVISION
        )
        moved = capture_root.with_name(capture_root.name + "-moved")

        def replace_root(_root_fd, _identity):
            capture_root.rename(moved)
            capture_root.mkdir()

        with (
            patch(
                "analysis_tools.pregame_operations.cli."
                "_before_existing_capture_final_check",
                side_effect=replace_root,
                create=True,
            ),
            self.assertRaisesRegex(ValueError, "capture root changed"),
        ):
            _verify_existing_v1_root(
                self.root, capture_root, slate, binding
            )

    def test_existing_capture_reuse_requires_exact_expected_artifact(self):
        staging, frozen_hash, _artifact = self.write_actual_v2_staging()
        v1_path, _payload = self.write_v1_slate(frozen_hash)
        current = OperationResult(
            status="awaiting_v1",
            state=_state(),
            metrics={},
            run_id="run-1",
            staging_root=staging,
        )
        root = _materialize_resume_v1(
            self.root,
            GAME_DATE,
            v1_path,
            current,
            clock=lambda: NOW,
        )
        capture_path = root / "G1.json"
        capture = json.loads(capture_path.read_text(encoding="utf-8"))
        capture["categorical"]["side"] = "LG"
        capture["artifact_hash"] = v1_artifact_hash(
            {
                key: value
                for key, value in capture.items()
                if key != "artifact_hash"
            }
        )
        capture_path.write_bytes(canonical_json_bytes(capture))

        with self.assertRaisesRegex(
            ValueError, "existing V1 capture content mismatch"
        ):
            _materialize_resume_v1(
                self.root,
                GAME_DATE,
                v1_path,
                current,
                clock=lambda: NOW,
            )

    def test_resume_rejects_v2_artifact_without_threshold_snapshot(self):
        staging, _frozen_hash, artifact = self.write_actual_v2_staging()
        artifact.pop("market_evaluation")
        artifact["artifact_hash"] = publisher_module._hash_json(
            {
                key: value
                for key, value in artifact.items()
                if key != "artifact_hash"
            }
        )
        path = staging / "v2-output/2026-07-23/G1.json"
        path.write_bytes(canonical_json_bytes(artifact))
        slate_path = staging / "v2-output/2026-07-23/slate.json"
        slate = json.loads(slate_path.read_text(encoding="utf-8"))
        slate["games"]["G1"]["artifact_hash"] = artifact["artifact_hash"]
        slate["slate_hash"] = publisher_module._hash_json(
            {key: value for key, value in slate.items() if key != "slate_hash"}
        )
        slate_path.write_bytes(canonical_json_bytes(slate))
        v1_path = self.root / "v1.json"
        v1_path.write_text("{}", encoding="utf-8")

        with self.assertRaisesRegex(
            ValueError, "artifact contract"
        ):
            _materialize_resume_v1(
                self.root,
                GAME_DATE,
                v1_path,
                OperationResult(
                    "awaiting_v1",
                    _state(),
                    {},
                    run_id="run-1",
                    staging_root=staging,
                ),
                clock=lambda: NOW,
            )

    def test_resume_passes_materialized_directory_and_never_one_shot_file(self):
        _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        v1_slate = self.root / "v1-slate.json"
        v1_slate.write_text("{}", encoding="utf-8")
        capture_root = self.root / "captures"
        capture_root.mkdir()
        (capture_root / "G1.json").write_text("{}", encoding="utf-8")
        factory = _FakeFactory()

        with patch(
            "analysis_tools.pregame_operations.cli._materialize_resume_v1",
            return_value=capture_root,
        ):
            code, _payload, _stderr = self.run_cli(
                "resume",
                "--date",
                GAME_DATE.isoformat(),
                "--repo",
                str(self.root),
                "--v1-slate",
                str(v1_slate),
                factory=factory,
            )

        self.assertEqual(code, 3)
        self.assertEqual(factory.calls[0][2], None)
        self.assertEqual(factory.calls[1][2], capture_root)
        self.assertNotEqual(factory.calls[1][2], v1_slate)

    def test_failed_resume_does_not_persist_candidate_v1_context(self):
        original = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        v1_slate = self.root / "v1-slate.json"
        v1_slate.write_text("{}", encoding="utf-8")
        candidate = self.root / "candidate-v1"
        candidate.mkdir()
        (candidate / "G1.json").write_text("{}", encoding="utf-8")

        with patch(
            "analysis_tools.pregame_operations.cli._materialize_resume_v1",
            return_value=candidate,
        ):
            code, payload, _stderr = self.run_cli(
                "resume",
                "--date",
                GAME_DATE.isoformat(),
                "--repo",
                str(self.root),
                "--v1-slate",
                str(v1_slate),
            )

        self.assertEqual(code, 3)
        self.assertEqual(payload["status"], "awaiting_v1")
        self.assertEqual(_load_context(self.root, GAME_DATE), original)

    def test_complete_resume_promotes_candidate_v1_context(self):
        _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        v1_slate = self.root / "v1-slate.json"
        v1_slate.write_text("{}", encoding="utf-8")
        candidate = self.root / "candidate-v1"
        candidate.mkdir()
        (candidate / "G1.json").write_text("{}", encoding="utf-8")
        completed = OperationResult(
            status="complete",
            state=_state(),
            metrics={},
            run_id="run-1",
            staging_root=self.root / "staging/run-1",
            published_root=self.root / "data/final",
        )

        with patch(
            "analysis_tools.pregame_operations.cli._materialize_resume_v1",
            return_value=candidate,
        ):
            code, payload, _stderr = self.run_cli(
                "resume",
                "--date",
                GAME_DATE.isoformat(),
                "--repo",
                str(self.root),
                "--v1-slate",
                str(v1_slate),
                result=completed,
            )

        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "complete")
        self.assertEqual(
            _load_context(self.root, GAME_DATE)["v1_capture_root"]["path"],
            str(candidate.resolve()),
        )

    def test_changed_resume_preserves_existing_authoritative_v1_context(self):
        authoritative = self.root / "authoritative-v1"
        authoritative.mkdir()
        (authoritative / "G1.json").write_text(
            '{"selection":"NC"}', encoding="utf-8"
        )
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        from analysis_tools.pregame_operations.cli import _persist_v1_context

        original = _persist_v1_context(
            self.root, GAME_DATE, context, authoritative
        )
        candidate = self.root / "candidate-v1"
        candidate.mkdir()
        (candidate / "G1.json").write_text(
            '{"selection":"LG"}', encoding="utf-8"
        )
        v1_slate = self.root / "v1-slate.json"
        v1_slate.write_text("{}", encoding="utf-8")

        with patch(
            "analysis_tools.pregame_operations.cli._materialize_resume_v1",
            return_value=candidate,
        ):
            code, payload, _stderr = self.run_cli(
                "resume",
                "--date",
                GAME_DATE.isoformat(),
                "--repo",
                str(self.root),
                "--v1-slate",
                str(v1_slate),
            )

        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "invalid_contract")
        self.assertEqual(_load_context(self.root, GAME_DATE), original)

    def test_usage_error_emits_one_json_and_exit_two(self):
        code, payload, stderr = self.run_cli("prepare")

        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "invalid_contract")
        self.assertTrue(payload["error"])
        self.assertIn("pregame_day:", stderr)

    def test_help_uses_argparse_and_exits_zero(self):
        tool = Path(__file__).resolve().parents[2] / "tools/pregame_day.py"
        completed = subprocess.run(
            [sys.executable, str(tool), "--help"],
            cwd=Path(__file__).resolve().parents[2],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0)
        self.assertIn("usage: pregame_day", completed.stdout)
        self.assertEqual(completed.stderr, "")

    def test_context_file_symlink_is_rejected(self):
        _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        context_path = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "operation-context"
        )
        real = context_path.with_name("real-context")
        context_path.rename(real)
        context_path.symlink_to(real, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "symlink"):
            _load_context(self.root, GAME_DATE)

    def test_context_writer_rejects_existing_context_symlink(self):
        context_path = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "operation-context"
        )
        context_path.parent.mkdir(parents=True)
        target = self.root / "outside-context"
        target.mkdir()
        context_path.symlink_to(target, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "symlink"):
            _persist_context(
                self.root,
                GAME_DATE,
                expected_lineups=self.expected,
                confirmed_lineups=self.final,
                inputs_path=self.inputs,
            )

    def test_context_writer_rejects_parent_replacement_at_final_rename(self):
        day_root = (
            self.root / "cache" / "pregame" / GAME_DATE.isoformat()
        )
        moved = day_root.with_name(day_root.name + "-moved")

        def replace_parent(_parent_fd, _target, _identity):
            day_root.rename(moved)
            day_root.mkdir()

        with (
            patch(
                "analysis_tools.pregame_operations.cli."
                "_before_context_replace",
                side_effect=replace_parent,
                create=True,
            ),
            self.assertRaisesRegex(ValueError, "parent directory changed"),
        ):
            _persist_context(
                self.root,
                GAME_DATE,
                expected_lineups=self.expected,
                confirmed_lineups=self.final,
                inputs_path=self.inputs,
            )

        self.assertFalse((day_root / "operation-context.json").exists())

    def test_context_writer_does_not_overwrite_destination_created_at_commit(self):
        created = {}

        def create_destination(_parent_fd, target, _identity):
            if created:
                return
            target.write_bytes(b'{"attacker":true}')
            created["path"] = target

        with patch(
            "analysis_tools.pregame_operations.cli."
            "_before_context_replace",
            side_effect=create_destination,
            create=True,
        ):
            expected = _persist_context(
                self.root,
                GAME_DATE,
                expected_lineups=self.expected,
                confirmed_lineups=self.final,
                inputs_path=self.inputs,
            )

        self.assertEqual(created["path"].read_bytes(), b'{"attacker":true}')
        self.assertEqual(_load_context(self.root, GAME_DATE), expected)

    def test_context_writer_never_unlinks_substituted_temp_entry(self):
        substituted = {}

        def substitute_temp(parent_fd, temporary_name, _target, _identity):
            os.unlink(temporary_name, dir_fd=parent_fd)
            descriptor = os.open(
                temporary_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=parent_fd,
            )
            try:
                os.write(descriptor, b"substitute")
            finally:
                os.close(descriptor)
            substituted["name"] = temporary_name
            substituted["parent_fd"] = os.dup(parent_fd)

        self.addCleanup(
            lambda: (
                os.close(substituted["parent_fd"])
                if "parent_fd" in substituted
                else None
            )
        )
        with (
            patch(
                "analysis_tools.pregame_operations.cli."
                "_before_context_temp_commit",
                side_effect=substitute_temp,
                create=True,
            ),
            self.assertRaisesRegex(ValueError, "temporary.*changed"),
        ):
            _persist_context(
                self.root,
                GAME_DATE,
                expected_lineups=self.expected,
                confirmed_lineups=self.final,
                inputs_path=self.inputs,
            )

        self.assertEqual(
            os.stat(
                substituted["name"],
                dir_fd=substituted["parent_fd"],
                follow_symlinks=False,
            ).st_size,
            len(b"substitute"),
        )

    def test_input_parent_symlink_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        external = outside / "lineup.json"
        external.write_bytes(self.expected.read_bytes())
        linked_parent = self.root / "linked"
        linked_parent.symlink_to(outside, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "symlink"):
            _persist_context(
                self.root,
                GAME_DATE,
                expected_lineups=linked_parent / "lineup.json",
                confirmed_lineups=self.final,
                inputs_path=self.inputs,
            )

    def test_staging_symlink_is_rejected_before_resolve(self):
        external = self.root / "external-staging"
        external.mkdir()
        expected_parent = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "staging"
        )
        expected_parent.mkdir(parents=True)
        (expected_parent / "run-1").symlink_to(
            external, target_is_directory=True
        )
        v1_path = self.root / "v1.json"
        v1_path.write_text("{}", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "symlink"):
            _materialize_resume_v1(
                self.root,
                GAME_DATE,
                v1_path,
                OperationResult(
                    status="awaiting_v1",
                    state=_state(),
                    metrics={},
                    run_id="run-1",
                    staging_root=expected_parent / "run-1",
                ),
                clock=lambda: NOW,
            )

    def test_failed_final_preserves_previous_context(self):
        capture_root = self.root / "captures"
        capture_root.mkdir()
        (capture_root / "G1.json").write_text("{}", encoding="utf-8")
        previous = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        from analysis_tools.pregame_operations.cli import _persist_v1_context

        previous = _persist_v1_context(
            self.root, GAME_DATE, previous, capture_root
        )
        changed = self.root / "changed-final.json"
        changed.write_bytes(self.final.read_bytes() + b"\n")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                "analysis_tools.pregame_operations.cli.finalize_operation",
                side_effect=ValueError("operation failed"),
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(
                [
                    "final",
                    "--date",
                    GAME_DATE.isoformat(),
                    "--repo",
                    str(self.root),
                    "--expected-lineups",
                    str(self.expected),
                    "--lineups",
                    str(changed),
                    "--inputs",
                    str(self.inputs),
                ],
                factory=_FakeFactory(),
                clock=lambda: NOW,
            )

        self.assertEqual(code, 2)
        self.assertEqual(_load_context(self.root, GAME_DATE), previous)

    def test_invalid_final_result_preserves_previous_context(self):
        previous = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        changed = self.root / "changed-final.json"
        payload = _lineup_document(phase="FINAL")
        payload["captured_at"] = "2026-07-23T17:03:00+09:00"
        changed.write_bytes(canonical_json_bytes(payload))
        staging = self.root / "staging" / "run-1"
        staging.mkdir(parents=True)
        (staging / "pipeline-run.json").write_text(
            '{"duplicate":1,"duplicate":2}', encoding="utf-8"
        )
        result = OperationResult(
            status="awaiting_v1",
            state=_state(),
            metrics={},
            run_id="run-1",
            staging_root=staging,
        )

        code, response, _stderr = self.run_cli(
            "final",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            "--expected-lineups",
            str(self.expected),
            "--lineups",
            str(changed),
            "--inputs",
            str(self.inputs),
            result=result,
        )

        self.assertEqual(code, 2)
        self.assertEqual(response["status"], "invalid_contract")
        self.assertEqual(_load_context(self.root, GAME_DATE), previous)

    def test_identical_final_rerun_preserves_v1_context(self):
        capture_root = self.root / "captures"
        capture_root.mkdir()
        (capture_root / "G1.json").write_text("{}", encoding="utf-8")
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        from analysis_tools.pregame_operations.cli import _persist_v1_context

        _persist_v1_context(
            self.root, GAME_DATE, context, capture_root
        )
        factory = _FakeFactory()

        code, _payload, _stderr = self.run_cli(
            "final",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            "--expected-lineups",
            str(self.expected),
            "--lineups",
            str(self.final),
            "--inputs",
            str(self.inputs),
            factory=factory,
        )

        self.assertEqual(code, 3)
        reloaded = _load_context(self.root, GAME_DATE)
        self.assertIsNotNone(reloaded["v1_capture_root"])
        self.assertEqual(factory.calls[0][2], capture_root.resolve())

    def test_changed_final_rerun_clears_v1_context_after_success(self):
        capture_root = self.root / "captures"
        capture_root.mkdir()
        (capture_root / "G1.json").write_text("{}", encoding="utf-8")
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        from analysis_tools.pregame_operations.cli import _persist_v1_context

        _persist_v1_context(
            self.root, GAME_DATE, context, capture_root
        )
        changed = self.root / "changed-final.json"
        payload = _lineup_document(phase="FINAL")
        payload["captured_at"] = "2026-07-23T17:01:00+09:00"
        changed.write_bytes(canonical_json_bytes(payload))

        code, _payload, _stderr = self.run_cli(
            "final",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            "--expected-lineups",
            str(self.expected),
            "--lineups",
            str(changed),
            "--inputs",
            str(self.inputs),
        )

        self.assertEqual(code, 3)
        self.assertIsNone(
            _load_context(self.root, GAME_DATE)["v1_capture_root"]
        )

    def test_same_final_path_with_changed_hash_can_replace_context(self):
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        original_hash = context["confirmed_lineups"]["sha256"]
        payload = _lineup_document(phase="FINAL")
        payload["captured_at"] = "2026-07-23T17:02:00+09:00"
        self.final.write_bytes(canonical_json_bytes(payload))

        code, _payload, _stderr = self.run_cli(
            "final",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            "--expected-lineups",
            str(self.expected),
            "--lineups",
            str(self.final),
            "--inputs",
            str(self.inputs),
        )

        self.assertEqual(code, 3)
        updated = _load_context(self.root, GAME_DATE)
        self.assertNotEqual(
            updated["confirmed_lineups"]["sha256"], original_hash
        )

    def test_identical_hashes_at_new_paths_preserve_v1_context(self):
        capture_root = self.root / "captures"
        capture_root.mkdir()
        (capture_root / "G1.json").write_text("{}", encoding="utf-8")
        context = _persist_context(
            self.root,
            GAME_DATE,
            expected_lineups=self.expected,
            confirmed_lineups=self.final,
            inputs_path=self.inputs,
        )
        from analysis_tools.pregame_operations.cli import _persist_v1_context

        _persist_v1_context(
            self.root, GAME_DATE, context, capture_root
        )
        copied = self.root / "copied-final.json"
        copied.write_bytes(self.final.read_bytes())
        factory = _FakeFactory()

        code, _payload, _stderr = self.run_cli(
            "final",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            "--expected-lineups",
            str(self.expected),
            "--lineups",
            str(copied),
            "--inputs",
            str(self.inputs),
            factory=factory,
        )

        self.assertEqual(code, 3)
        self.assertEqual(factory.calls[0][2], capture_root.resolve())

    def test_actual_runner_final_awaiting_resume_complete_flow(self):
        staging = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "staging"
            / "run-1"
        )

        def pipeline_run(status):
            return PipelineRun(
                status=status,
                run_id="run-1",
                game_date=GAME_DATE,
                staging_root=staging,
                games={"G1": {"status": "completed", "issues": []}},
                counts={"completed": 1, "partial": 0, "blocked": 0},
                metrics={"v2_baseball_recomputes": 1},
                parity={"status": "passed"},
                baseball_hashes={"G1": HASH_2},
                threshold_hashes={"G1": HASH_3},
                v2_counts={
                    "projected": 1,
                    "blocked": 0,
                    "market_partial": 0,
                },
                hitter_count=18,
                generated_at="2026-07-23T17:51:00+09:00",
            )

        def finalize_boundary(_options):
            actual_staging, _frozen_hash, _artifact = (
                self.write_actual_v2_staging()
            )
            self.assertEqual(actual_staging, staging)
            return pipeline_run("v1_input_required")

        final_root = (
            self.root
            / "data"
            / "pregame"
            / GAME_DATE.isoformat()
            / "final"
        )
        final_root.mkdir(parents=True)
        compiled = SimpleNamespace(
            package_hash=HASH_2,
            content_hash=HASH_3,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=compiled,
            ) as compiler,
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=pipeline_run("prepared"),
            ) as prepare,
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                side_effect=finalize_boundary,
            ) as finalize,
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=SimpleNamespace(root=final_root, checksums={}),
            ) as publish,
            patch(
                "analysis_tools.pregame_operations.runner."
                "_publication_is_complete",
                return_value=True,
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            final_code = main(
                [
                    "final",
                    "--date",
                    GAME_DATE.isoformat(),
                    "--repo",
                    str(self.root),
                    "--expected-lineups",
                    str(self.expected),
                    "--lineups",
                    str(self.final),
                    "--inputs",
                    str(self.inputs),
                ],
                clock=lambda: NOW,
            )
            final_payload = json.loads(stdout.getvalue())
            stdout.seek(0)
            stdout.truncate()
            v1_path, _v1_payload = self.write_v1_slate(
                _verified_frozen_input_hash(staging)
            )
            resume_code = main(
                [
                    "resume",
                    "--date",
                    GAME_DATE.isoformat(),
                    "--repo",
                    str(self.root),
                    "--v1-slate",
                    str(v1_path),
                ],
                clock=lambda: NOW,
            )
            resume_payload = json.loads(stdout.getvalue())

        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(final_code, 3)
        self.assertEqual(final_payload["status"], "awaiting_v1")
        self.assertEqual(resume_code, 0)
        self.assertEqual(resume_payload["status"], "complete")
        self.assertEqual(compiler.call_count, 1)
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(finalize.call_count, 1)
        self.assertEqual(publish.call_count, 1)
        context = _load_context(self.root, GAME_DATE)
        self.assertIsNotNone(context["v1_capture_root"])

    def test_result_payload_rejects_malformed_existing_pipeline_run(self):
        staging = self.root / "staging/run-1"
        staging.mkdir(parents=True)
        (staging / "pipeline-run.json").write_text(
            '{"duplicate":1,"duplicate":2}', encoding="utf-8"
        )

        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            _result_payload(
                OperationResult(
                    status="awaiting_v1",
                    state=_state(),
                    metrics={},
                    run_id="run-1",
                    staging_root=staging,
                )
            )

    def test_parity_failure_is_reported_as_partial_exit_contract(self):
        payload = _result_payload(
            OperationResult(
                status="parity_failure",
                state=_state(),
                metrics={},
            )
        )

        self.assertEqual(payload["status"], "partial")
        self.assertEqual(payload["remaining_stage"], "analysis")

    def test_tool_entrypoint_imports_package_when_run_by_path(self):
        tool = Path(__file__).resolve().parents[2] / "tools/pregame_day.py"
        completed = subprocess.run(
            [
                sys.executable,
                str(tool),
                "status",
                "--date",
                GAME_DATE.isoformat(),
                "--repo",
                str(self.root),
            ],
            cwd=Path(__file__).resolve().parents[2],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertNotEqual(completed.returncode, 1)
        self.assertEqual(len(completed.stdout.splitlines()), 1)
        self.assertEqual(json.loads(completed.stdout)["status"], "not_started")


if __name__ == "__main__":
    unittest.main()
