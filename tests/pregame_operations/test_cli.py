from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.pregame_operations.cli import (
    _DescriptorOperationFactory,
    _load_context,
    _materialize_resume_v1,
    _persist_context,
    _result_payload,
    _verified_frozen_input_hash,
    main,
)
from analysis_tools.pregame_operations.contracts import OperationState
from analysis_tools.pregame_operations.runner import OperationResult
from analysis_tools.pregame_operations.visual import build_visual_manifest
from analysis_tools.pregame_pipeline.prepared_cache import canonical_json_bytes


GAME_DATE = date(2026, 7, 24)
FIRST_PITCH = "2026-07-24T18:30:00+09:00"
NOW = datetime.fromisoformat("2026-07-24T17:55:00+09:00")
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
        "captured_at": "2026-07-24T17:00:00+09:00",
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
        "observed_at": "2026-07-24T17:00:00+09:00",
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
        request_received_at="2026-07-24T17:48:00+09:00",
        lineup_captured_at="2026-07-24T17:49:00+09:00",
        prepare_ready_at="2026-07-24T17:50:00+09:00",
        analysis_ready_at="2026-07-24T17:52:00+09:00",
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
        staging = self.root / "cache/pregame/2026-07-24/staging/run-1"
        (staging / "v2-input").mkdir(parents=True)
        v2_root = staging / "v2-output/2026-07-24"
        v2_root.mkdir(parents=True)
        packet = {
            "schema_version": "pregame-analysis-packet.v1",
            "game_date": GAME_DATE.isoformat(),
            "frozen_input_hash": None,
            "confirmed_lineups": {"G1": {"game_id": "G1"}},
        }
        snapshot = {
            "schema_version": "final-snapshot.v1",
            "games": [
                {
                    "game_id": "G1",
                    "away_team_id": "NC",
                    "home_team_id": "LG",
                    "scheduled_first_pitch": FIRST_PITCH,
                }
            ],
        }
        artifact = {
            "schema_version": "v2-live-game.v1",
            "game_id": "G1",
            "status": "projected",
            "v1_freeze_hash": HASH_2,
            "threshold_snapshot_hash": HASH_3,
            "artifact_store_revision": HASH_2,
        }
        artifact["artifact_hash"] = canonical_json_hash(artifact)
        artifact_path = v2_root / "G1.json"
        artifact_path.write_bytes(canonical_json_bytes(artifact))
        slate = {
            "schema_version": "v2-live-slate.v1",
            "game_date": GAME_DATE.isoformat(),
            "games": {
                "G1": {
                    "game_id": "G1",
                    "status": "projected",
                    "artifact_path": str(artifact_path),
                    "artifact_hash": artifact["artifact_hash"],
                }
            },
        }
        slate["slate_hash"] = canonical_json_hash(slate)
        (staging / "analysis-packet.json").write_bytes(
            canonical_json_bytes({"pending": True})
        )
        snapshot_path = staging / "v2-input/final-snapshot.json"
        snapshot_path.write_bytes(canonical_json_bytes(snapshot))
        snapshot_digest = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
        (staging / "v2-input/SHA256SUMS").write_text(
            f"{snapshot_digest}  final-snapshot.json\n", encoding="ascii"
        )
        frozen_hash = _verified_frozen_input_hash(staging)
        packet["frozen_input_hash"] = frozen_hash
        (staging / "analysis-packet.json").write_bytes(
            canonical_json_bytes(packet)
        )
        (staging / "pipeline-run.json").write_bytes(
            canonical_json_bytes(
                {
                    "schema_version": "pregame-pipeline-run.v1",
                    "game_date": GAME_DATE.isoformat(),
                    "run_id": "run-1",
                    "status": "v1_input_required",
                    "staging_root": str(staging.resolve()),
                }
            )
        )
        (v2_root / "slate.json").write_bytes(canonical_json_bytes(slate))
        v1_slate = {
            "schema_version": "v1-pregame-slate.v1",
            "game_date": GAME_DATE.isoformat(),
            "frozen_input_hash": frozen_hash,
            "generated_at": "2026-07-24T17:50:00+09:00",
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
        self.assertEqual(capture["v1_freeze_hash"], HASH_2)
        self.assertEqual(capture["threshold_snapshot_hash"], HASH_3)
        self.assertEqual(capture["artifact_store"]["revision"], HASH_2)

    def test_resume_rejects_v2_artifact_without_binding_fields(self):
        staging = self.root / "cache/pregame/2026-07-24/staging/run-1"
        (staging / "v2-input").mkdir(parents=True)
        (staging / "v2-output/2026-07-24").mkdir(parents=True)
        (staging / "analysis-packet.json").write_bytes(
            canonical_json_bytes({"pending": True})
        )
        snapshot_path = staging / "v2-input/final-snapshot.json"
        snapshot_path.write_bytes(
            canonical_json_bytes(
                {
                    "games": [
                        {
                            "game_id": "G1",
                            "away_team_id": "NC",
                            "home_team_id": "LG",
                            "scheduled_first_pitch": FIRST_PITCH,
                        }
                    ]
                }
            )
        )
        snapshot_digest = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
        (staging / "v2-input/SHA256SUMS").write_text(
            f"{snapshot_digest}  final-snapshot.json\n", encoding="ascii"
        )
        frozen_hash = _verified_frozen_input_hash(staging)
        (staging / "analysis-packet.json").write_bytes(
            canonical_json_bytes(
                {
                    "schema_version": "pregame-analysis-packet.v1",
                    "game_date": GAME_DATE.isoformat(),
                    "frozen_input_hash": frozen_hash,
                    "confirmed_lineups": {"G1": {"game_id": "G1"}},
                }
            )
        )
        (staging / "pipeline-run.json").write_bytes(
            canonical_json_bytes(
                {
                    "schema_version": "pregame-pipeline-run.v1",
                    "game_date": GAME_DATE.isoformat(),
                    "run_id": "run-1",
                    "status": "v1_input_required",
                    "staging_root": str(staging.resolve()),
                }
            )
        )
        artifact = {
            "schema_version": "v2-live-game.v1",
            "game_id": "G1",
            "status": "projected",
        }
        artifact["artifact_hash"] = canonical_json_hash(artifact)
        path = staging / "v2-output/2026-07-24/G1.json"
        path.write_bytes(canonical_json_bytes(artifact))
        slate = {
            "schema_version": "v2-live-slate.v1",
            "game_date": GAME_DATE.isoformat(),
            "games": {
                "G1": {
                    "game_id": "G1",
                    "status": "projected",
                    "artifact_path": str(path),
                    "artifact_hash": artifact["artifact_hash"],
                }
            },
        }
        slate["slate_hash"] = canonical_json_hash(slate)
        (staging / "v2-output/2026-07-24/slate.json").write_bytes(
            canonical_json_bytes(slate)
        )
        v1_path = self.root / "v1.json"
        v1_path.write_text("{}", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "V2 binding fields"):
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

    def test_usage_error_emits_one_json_and_exit_two(self):
        code, payload, stderr = self.run_cli("prepare")

        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "invalid_contract")
        self.assertTrue(payload["error"])
        self.assertEqual(stderr, "")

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
