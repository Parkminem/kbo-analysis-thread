import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from analysis_tools.pregame_operations import runner as runner_module
from analysis_tools.pregame_operations.compiler import CompileInputs
from analysis_tools.pregame_operations.contracts import TimeBudget
from analysis_tools.pregame_operations.runner import (
    OperationOptions,
    finalize_operation,
    operation_status,
    prepare_operation,
    resume_operation,
)
from analysis_tools.pregame_operations.report import render_confirmed_report
from analysis_tools.pregame_operations.visual import (
    assess_visual_readiness,
    build_visual_manifest,
)
from analysis_tools.pregame_pipeline.lineups import normalize_lineup_document
from analysis_tools.pregame_pipeline.orchestrator import PipelineRun
from analysis_tools.pregame_pipeline import publisher as publisher_module
from analysis_tools.pregame_pipeline.publisher import PublishedRun, publish_run


GAME_DATE = date(2026, 7, 24)
OBSERVED_AT = "2026-07-24T16:00:00+09:00"
FIRST_PITCH = "2026-07-24T18:30:00+09:00"


def raw_profile(player_id):
    return {
        "player_id": player_id,
        "name": f"Player {player_id}",
        "season": 2026,
        "observed_at": OBSERVED_AT,
        "stuffStats": [
            {"stuff": "fastball", "total": 12, "avg": 0.300},
            {"stuff": "slider", "total": 4, "avg": 0.250},
        ],
        "velocityAvg": [
            {"label": "~120", "abs": 1, "avg": 0.000},
            {"label": "120~135", "abs": 3, "avg": 0.333},
            {"label": "135~150", "abs": 10, "avg": 0.300},
            {"label": "150+", "abs": 2, "avg": 0.500},
        ],
    }


def weighted_profile(player_id):
    return {
        "player_id": player_id,
        "season": 2026,
        "observed_at": OBSERVED_AT,
        "pitch_avg": 0.300,
        "velocity_avg": 0.280,
    }


def lineup_document(
    *,
    away="AWAY",
    phase="EXPECTED",
    captured_at="2026-07-24T17:00:00+09:00",
):
    def players(prefix):
        return [
            {
                "slot": index,
                "player_id": f"{prefix}{index}",
                "name": f"{prefix} Player {index}",
                "position": "CF",
            }
            for index in range(1, 10)
        ]

    return {
        "schema_version": "fixture.v1",
        "game_date": GAME_DATE.isoformat(),
        "phase": phase,
        "captured_at": captured_at,
        "games": [
            {
                "game_id": "G1",
                "away": away,
                "home": "HOME",
                "away_lineup": players("A"),
                "home_lineup": players("H"),
                "away_starter": {
                    "player_id": "ASP",
                    "name": "Away Starter",
                    "hand": "R",
                },
                "home_starter": {
                    "player_id": "HSP",
                    "name": "Home Starter",
                    "hand": "L",
                },
                "scheduled_first_pitch": FIRST_PITCH,
                "venue": "Fixture Park",
            }
        ],
    }


class CountingProvider:
    def __init__(self, profiles=None, *, always_fail=False, advance=None):
        self.profiles = profiles or {}
        self.always_fail = always_fail
        self.advance = advance
        self.batches = []
        self.timeouts = []

    def fetch_many(self, player_ids, *, timeout_seconds):
        self.batches.append(player_ids)
        self.timeouts.append(timeout_seconds)
        if self.advance is not None:
            self.advance()
        if self.always_fail:
            return {}
        return {
            player_id: self.profiles[player_id]
            for player_id in player_ids
            if player_id in self.profiles
        }


class MutableMonotonic:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class MutableClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class OperationRunnerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "data/fitted").mkdir(parents=True)
        (self.root / "config").mkdir()
        (self.root / "data/fitted/v2-initial.json").write_text("{}")
        (self.root / "config/model_v2.yaml").write_text("{}")
        self.expected_path = self.root / "expected.json"
        self.confirmed_path = self.root / "confirmed.json"
        self.expected_document = lineup_document()
        self.confirmed_document = lineup_document(phase="FINAL")
        self.expected_path.write_text(json.dumps(self.expected_document))
        self.confirmed_path.write_text(json.dumps(self.confirmed_document))
        self.v1_root = self.root / "v1"
        self.v1_root.mkdir()
        (self.v1_root / "G1.json").write_text("{}")
        self.clock = lambda: datetime.fromisoformat(
            "2026-07-24T17:00:00+09:00"
        )
        self.monotonic = MutableMonotonic()

    def compile_inputs(
        self,
        *,
        missing=("H9",),
        away="AWAY",
        phase="FINAL",
        captured_at="2026-07-24T17:00:00+09:00",
    ):
        document = lineup_document(
            away=away,
            phase=phase,
            captured_at=captured_at,
        )
        slate = normalize_lineup_document(
            document,
            game_date=GAME_DATE,
            phase=phase,
        )
        player_game_ids = {
            player.player_id: ("G1",)
            for game in slate.games
            for team in (game.away, game.home)
            for player in team.players
        }
        profiles = {
            player_id: (
                weighted_profile(player_id)
                if player_id in missing
                else raw_profile(player_id)
            )
            for player_id in player_game_ids
        }
        manifest = build_visual_manifest(
            profiles,
            player_game_ids=player_game_ids,
            game_first_pitches={"G1": FIRST_PITCH},
        )
        return CompileInputs(
            repository_root=self.root,
            game_date=GAME_DATE,
            slate=slate,
            reliable_player_ids=tuple(
                sorted(set(player_game_ids) - set(missing))
            ),
            visual_manifest=manifest,
            starter_profiles={},
            baseball_evidence={},
            market_thresholds={},
            game_context={},
            approved_exclusions=(),
        )

    def options(
        self,
        *,
        provider=None,
        compile_inputs=None,
        v1_capture_root=None,
        budget=TimeBudget(),
    ):
        return OperationOptions(
            repository_root=self.root,
            game_date=GAME_DATE,
            expected_lineups=self.expected_path,
            confirmed_lineups=self.confirmed_path,
            v1_capture_root=v1_capture_root,
            visual_provider=provider or CountingProvider(),
            compile_inputs=compile_inputs or self.compile_inputs(),
            budget=budget,
            clock=self.clock,
            monotonic_clock=self.monotonic,
        )

    def pipeline_run(self, status, *, v2_recomputes=1):
        staging = (
            self.root
            / "cache/pregame"
            / GAME_DATE.isoformat()
            / "staging/run-1"
        )
        return PipelineRun(
            status=status,
            run_id="run-1",
            game_date=GAME_DATE,
            staging_root=staging,
            games={"G1": {"status": "completed", "issues": []}},
            counts={"completed": 1, "partial": 0, "blocked": 0},
            metrics={"v2_baseball_recomputes": v2_recomputes},
            parity={"status": "passed"},
            baseball_hashes={"G1": "sha256:" + "1" * 64},
            threshold_hashes={"G1": "sha256:" + "2" * 64},
            v2_counts={"projected": 1, "blocked": 0, "market_partial": 0},
            hitter_count=18,
            generated_at="2026-07-24T17:01:00+09:00",
        )

    def compiled_sources(self, *, package_hash=None):
        source_root = self.root / "data/pregame/2026-07-24/sources"
        return SimpleNamespace(
            source_root=source_root,
            raw_response_path=source_root / "visual-raw-response.json",
            baseball_evidence_path=source_root / "baseball-evidence.json",
            market_path=source_root / "market-lines.json",
            context_path=source_root / "game-context.json",
            content_hash="sha256:" + "c" * 64,
            package_hash=package_hash or "sha256:" + "d" * 64,
        )

    def valid_published_run(self):
        staging = self.root / "publication-source"
        staging.mkdir(exist_ok=True)
        (staging / "evidence.json").write_text("complete", encoding="utf-8")
        final_root = (
            self.root
            / "data"
            / "pregame"
            / GAME_DATE.isoformat()
            / "final"
        )
        input_contract = {
            "schema_version": "pregame-publication-inputs.v1",
            "game_date": GAME_DATE.isoformat(),
            "run_id": "run-1",
            "source_tree_hash": "sha256:" + "1" * 64,
            "v1_capture_hashes": {"G1": "sha256:" + "2" * 64},
            "frozen_input_hash": "sha256:" + "3" * 64,
            "fitted_artifact_hash": "sha256:" + "4" * 64,
            "config_hash": "sha256:" + "5" * 64,
        }
        build_key = hashlib.sha256(
            publisher_module.canonical_json_bytes(input_contract)
        ).hexdigest()
        (staging / "pipeline-run.json").write_bytes(
            publisher_module.canonical_json_bytes(
                {
                    "schema_version": "pregame-pipeline-run.v1",
                    "status": "complete",
                    "run_id": "run-1",
                    "game_date": GAME_DATE.isoformat(),
                    "staging_root": str(final_root),
                    "publication": {
                        "immutable_root": (
                            f"data/pregame/{GAME_DATE.isoformat()}/final"
                        ),
                        "published_at": (
                            "2026-07-24T17:01:00+09:00"
                        ),
                        "frozen_input_hash": input_contract[
                            "frozen_input_hash"
                        ],
                        "build_key": build_key,
                        "build_input_hash": publisher_module._hash_json(
                            input_contract
                        ),
                        "source_tree_hash": input_contract[
                            "source_tree_hash"
                        ],
                        "v1_capture_hashes": input_contract[
                            "v1_capture_hashes"
                        ],
                        "fitted_artifact_hash": input_contract[
                            "fitted_artifact_hash"
                        ],
                        "config_hash": input_contract["config_hash"],
                    },
                }
            )
        )
        (staging / "PUBLICATION-BUILD.json").write_bytes(
            publisher_module.canonical_json_bytes(
                {
                    "schema_version": "pregame-publication-build.v1",
                    "build_key": build_key,
                    "inputs": input_contract,
                    "artifact_checksums": publisher_module._tree_checksums(
                        staging,
                        excluded_root_names={"PUBLICATION-BUILD.json"},
                    ),
                }
            )
        )
        return publish_run(
            replace(
                self.pipeline_run("complete"),
                staging_root=staging,
                publication={
                    "published_at": "2026-07-24T17:01:00+09:00"
                },
            ),
            repository_root=self.root,
        )

    def test_prepare_merges_provider_results_in_one_batch_before_pipeline(self):
        provider = CountingProvider(
            {"H8": raw_profile("H8"), "H9": raw_profile("H9")}
        )
        inputs = self.compile_inputs(missing=("H8", "H9"))
        inputs = replace(
            inputs,
            slate=normalize_lineup_document(
                self.expected_document,
                game_date=GAME_DATE,
                phase="EXPECTED",
            ),
        )
        events = []

        def compile_sources(actual):
            events.append("compile")
            self.assertTrue(
                assess_visual_readiness(
                    actual.visual_manifest,
                    ("H8", "H9"),
                ).ready
            )
            self.assertEqual(
                actual.visual_manifest["players"]["H8"]["observed_at"],
                OBSERVED_AT,
            )
            return self.compiled_sources()

        def prepare_day(options):
            events.append("prepare")
            self.assertEqual(options.expected_lineup_path, self.expected_path)
            self.assertIsNone(options.lineup_path)
            return self.pipeline_run("prepared", v2_recomputes=0)

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                side_effect=compile_sources,
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                side_effect=prepare_day,
            ),
        ):
            result = prepare_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )

        self.assertEqual(result.status, "prepared")
        self.assertEqual(provider.batches, [("H8", "H9")])
        self.assertEqual(events, ["compile", "prepare"])
        self.assertEqual(result.state.source_retry_count, 0)

    def test_prepare_prefetches_candidate_and_final_reuses_raw_profile(self):
        expected_inputs = self.compile_inputs(
            missing=(),
            phase="EXPECTED",
        )
        profiles = {
            player_id: {
                key: value
                for key, value in row.items()
                if key not in {"status", "content_hash", "game_ids"}
            }
            for player_id, row in
            expected_inputs.visual_manifest["players"].items()
        }
        profiles["C1"] = weighted_profile("C1")
        candidate_manifest = build_visual_manifest(
            profiles,
            player_game_ids={
                **{
                    player_id: ("G1",)
                    for player_id in
                    expected_inputs.visual_manifest["players"]
                },
                "C1": ("G1",),
            },
            game_first_pitches={"G1": FIRST_PITCH},
        )
        expected_inputs = replace(
            expected_inputs,
            visual_manifest=candidate_manifest,
        )
        provider = CountingProvider({"C1": raw_profile("C1")})
        candidate_roster = (("C1", ("G1",)),)
        prepare_options = replace(
            self.options(
                provider=provider,
                compile_inputs=expected_inputs,
            ),
            candidate_player_game_ids=candidate_roster,
        )

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
        ):
            prepared = prepare_operation(prepare_options)

        self.assertEqual(prepared.status, "prepared")
        self.assertEqual(provider.batches, [("C1",)])
        operation_root = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "operations"
        )
        roster = json.loads(
            (operation_root / "candidate-roster.json").read_text()
        )
        self.assertEqual(
            roster["players"],
            [{"player_id": "C1", "game_ids": ["G1"]}],
        )
        readiness = json.loads(
            (operation_root / "source-readiness.json").read_text()
        )
        self.assertIn("C1", readiness["required_player_ids"])
        self.assertIn("C1", readiness["raw_ready_ids"])
        self.assertEqual(readiness["weighted_only_ids"], [])
        alternate_options = replace(
            prepare_options,
            candidate_player_game_ids=(("C2", ("G1",)),),
        )
        self.assertNotEqual(
            runner_module._operation_input_hash(
                prepare_options,
                expected_path=self.expected_path,
                confirmed_path=None,
            ),
            runner_module._operation_input_hash(
                alternate_options,
                expected_path=self.expected_path,
                confirmed_path=None,
            ),
        )

        final_document = lineup_document(phase="FINAL")
        final_document["games"][0]["home_lineup"][-1] = {
            "slot": 9,
            "player_id": "C1",
            "name": "Candidate One",
            "position": "CF",
        }
        self.confirmed_path.write_text(json.dumps(final_document))
        final_inputs = replace(
            expected_inputs,
            slate=normalize_lineup_document(
                final_document,
                game_date=GAME_DATE,
                phase="FINAL",
            ),
        )
        final_options = replace(
            prepare_options,
            compile_inputs=final_inputs,
        )
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            finalized = finalize_operation(final_options)

        self.assertEqual(finalized.status, "awaiting_v1")
        self.assertEqual(provider.batches, [("C1",)])

    def test_same_visual_failure_retries_once(self):
        provider = CountingProvider(always_fail=True)

        with patch(
            "analysis_tools.pregame_operations.runner."
            "compile_operation_sources"
        ) as compiler:
            result = finalize_operation(self.options(provider=provider))

        self.assertEqual(provider.batches, [("H9",), ("H9",)])
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.state.source_retry_count, 1)
        compiler.assert_not_called()

    def test_five_game_source_failure_continues_four_unaffected_games(self):
        expected_document = lineup_document(phase="EXPECTED")
        final_document = lineup_document(phase="FINAL")
        expected_document["games"] = []
        final_document["games"] = []
        for index in range(1, 6):
            for document, phase in (
                (expected_document, "EXPECTED"),
                (final_document, "FINAL"),
            ):
                game = lineup_document(phase=phase)["games"][0]
                game["game_id"] = f"G{index}"
                game["away"] = f"A{index}"
                game["home"] = f"H{index}"
                game["away_starter"]["player_id"] = f"ASP{index}"
                game["home_starter"]["player_id"] = f"HSP{index}"
                for side, prefix in (
                    ("away_lineup", f"A{index}P"),
                    ("home_lineup", f"H{index}P"),
                ):
                    for slot, player in enumerate(
                        game[side], start=1
                    ):
                        player["player_id"] = f"{prefix}{slot}"
                document["games"].append(game)
        self.expected_path.write_text(json.dumps(expected_document))
        self.confirmed_path.write_text(json.dumps(final_document))
        slate = normalize_lineup_document(
            final_document,
            game_date=GAME_DATE,
            phase="FINAL",
        )
        player_game_ids = {
            player.player_id: (game.game_id,)
            for game in slate.games
            for team in (game.away, game.home)
            for player in team.players
        }
        failed_player = "H5P9"
        profiles = {
            player_id: (
                weighted_profile(player_id)
                if player_id == failed_player
                else raw_profile(player_id)
            )
            for player_id in player_game_ids
        }
        compile_inputs = CompileInputs(
            repository_root=self.root,
            game_date=GAME_DATE,
            slate=slate,
            reliable_player_ids=tuple(
                sorted(set(player_game_ids) - {failed_player})
            ),
            visual_manifest=build_visual_manifest(
                profiles,
                player_game_ids=player_game_ids,
                game_first_pitches={
                    game.game_id: game.scheduled_first_pitch
                    for game in slate.games
                },
            ),
            starter_profiles={},
            baseball_evidence={},
            market_thresholds={},
            game_context={},
            approved_exclusions=(),
        )
        provider = CountingProvider(always_fail=True)
        compiled_failures = []

        def compile_sources(actual):
            compiled_failures.extend(actual.visual_source_failures)
            return self.compiled_sources()

        def multi_run(status, *, affected_status):
            games = {
                f"G{index}": {
                    "status": (
                        affected_status if index == 5 else "completed"
                    ),
                    "issues": (
                        [
                            {
                                "stage": "visual_batter_delta",
                                "game_id": "G5",
                                "player_id": failed_player,
                                "reason": "raw_profile_unavailable",
                                "retry": "operator_source_session",
                                "quality_impact": (
                                    "blocked_missing_visual_source"
                                ),
                            }
                        ]
                        if index == 5
                        else []
                    ),
                }
                for index in range(1, 6)
            }
            counts = {
                key: sum(
                    row["status"] == key for row in games.values()
                )
                for key in ("completed", "blocked", "partial")
            }
            return replace(
                self.pipeline_run(status),
                games=games,
                counts=counts,
                v2_counts={
                    "projected": 4,
                    "blocked": 1,
                    "market_partial": 0,
                },
                hitter_count=72,
            )

        def finalize(options):
            self.assertIsNotNone(options.targeted_refresher)
            return multi_run("partial", affected_status="blocked")

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                side_effect=compile_sources,
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=multi_run(
                    "partial", affected_status="partial"
                ),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                side_effect=finalize,
            ),
        ):
            result = finalize_operation(
                self.options(
                    provider=provider,
                    compile_inputs=compile_inputs,
                )
            )

        self.assertEqual(result.status, "partial")
        self.assertEqual(provider.batches, [(failed_player,), (failed_player,)])
        self.assertEqual(len(compiled_failures), 1)
        self.assertEqual(compiled_failures[0].player_id, failed_player)
        self.assertEqual(compiled_failures[0].game_ids, ("G5",))
        self.assertEqual(
            result.metrics["counts"],
            {"completed": 4, "blocked": 1, "partial": 0},
        )
        self.assertEqual(
            result.metrics["games"]["G5"]["issues"][0]["player_id"],
            failed_player,
        )

    def test_initial_and_retry_share_one_ninety_second_source_deadline(self):
        class InitialThenRetryProvider:
            def __init__(inner_self):
                inner_self.calls = 0
                inner_self.timeouts = []

            def fetch_many(inner_self, player_ids, *, timeout_seconds):
                inner_self.calls += 1
                inner_self.timeouts.append(timeout_seconds)
                if inner_self.calls == 1:
                    self.monotonic.advance(70.0)
                    return {}
                self.monotonic.advance(19.0)
                return {"H9": raw_profile("H9")}

        provider = InitialThenRetryProvider()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            result = finalize_operation(self.options(provider=provider))

        self.assertEqual(result.status, "awaiting_v1")
        self.assertEqual(provider.timeouts, [90.0, 20.0])

    def test_retry_result_after_shared_source_deadline_is_discarded(self):
        class LateRetryProvider:
            def __init__(inner_self):
                inner_self.calls = 0
                inner_self.timeouts = []

            def fetch_many(inner_self, player_ids, *, timeout_seconds):
                inner_self.calls += 1
                inner_self.timeouts.append(timeout_seconds)
                if inner_self.calls == 1:
                    self.monotonic.advance(85.0)
                    return {}
                self.monotonic.advance(6.0)
                return {"H9": raw_profile("H9")}

        provider = LateRetryProvider()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ) as compiler,
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            result = finalize_operation(self.options(provider=provider))

        self.assertEqual(result.status, "blocked")
        self.assertEqual(provider.timeouts, [90.0, 5.0])
        compiler.assert_not_called()

    def test_absolute_budget_stops_before_retry_and_pipeline(self):
        provider = CountingProvider(
            always_fail=True,
            advance=lambda: self.monotonic.advance(600.0),
        )

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources"
            ) as compiler,
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day"
            ) as finalize,
        ):
            result = finalize_operation(self.options(provider=provider))

        self.assertEqual(result.status, "blocked")
        self.assertEqual(provider.batches, [("H9",)])
        self.assertEqual(provider.timeouts, [90.0])
        self.assertEqual(result.state.source_retry_count, 0)
        self.assertEqual(result.metrics["budget"]["remaining_seconds"], 0.0)
        compiler.assert_not_called()
        finalize.assert_not_called()

    def test_compile_slate_identity_must_match_final_lineup_snapshot(self):
        divergent = self.compile_inputs(away="OTHER")
        provider = CountingProvider({"H9": raw_profile("H9")})

        with patch(
            "analysis_tools.pregame_operations.runner."
            "compile_operation_sources"
        ) as compiler:
            with self.assertRaisesRegex(
                ValueError,
                "compile_inputs slate does not match final lineup snapshot",
            ):
                finalize_operation(
                    self.options(
                        provider=provider,
                        compile_inputs=divergent,
                    )
                )

        self.assertEqual(provider.batches, [])
        compiler.assert_not_called()

    def test_v1_wait_resumes_at_publish_without_v2_recompute(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        finalize = self.pipeline_run("v1_input_required")
        published = self.valid_published_run()

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ) as compiler,
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ) as prepare,
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=finalize,
            ) as finalize_api,
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=published,
            ) as publish,
        ):
            first = finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            second = resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )

        self.assertEqual(first.status, "awaiting_v1")
        self.assertEqual(second.status, "complete")
        self.assertEqual(second.metrics["v2_recomputes_after_resume"], 0)
        self.assertEqual(second.reused_stages, ("analysis",))
        self.assertEqual(second.published_root, published.root)
        self.assertEqual(second.state.resume_count, 1)
        self.assertEqual(compiler.call_count, 1)
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(finalize_api.call_count, 1)
        self.assertEqual(provider.batches, [("H9",)])
        publish.assert_called_once()
        publish_options = publish.call_args.args[0]
        self.assertEqual(publish_options.run_id, "run-1")
        self.assertEqual(publish_options.v1_root, self.v1_root)
        self.assertEqual(
            publish_options.precomputed_v2_result_path,
            finalize.staging_root
            / "v2-output"
            / GAME_DATE.isoformat()
            / "slate.json",
        )
        self.assertIs(
            publish_options.report_renderer,
            render_confirmed_report,
        )

        status = operation_status(
            self.options(
                provider=provider,
                compile_inputs=inputs,
                v1_capture_root=self.v1_root,
            )
        )
        self.assertEqual(status.status, "complete")
        self.assertEqual(status.published_root, published.root)

    def test_analysis_checkpoint_invalidates_when_source_input_changes(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        original = self.compile_inputs()
        changed_manifest = build_visual_manifest(
            {
                player_id: raw_profile(player_id)
                for player_id in original.visual_manifest["players"]
            },
            player_game_ids={
                player_id: ("G1",)
                for player_id in original.visual_manifest["players"]
            },
            game_first_pitches={"G1": FIRST_PITCH},
        )
        changed = replace(original, visual_manifest=changed_manifest)

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ) as compiler,
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ) as finalize_api,
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=original)
            )
            resume_operation(
                self.options(provider=provider, compile_inputs=changed)
            )

        self.assertEqual(compiler.call_count, 2)
        self.assertEqual(finalize_api.call_count, 2)

    def test_prepare_reuse_is_bound_to_complete_compiled_package(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        original = self.compile_inputs()
        changed = replace(
            original,
            market_thresholds={"revision": "changed-nonvisual-source"},
        )

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                side_effect=(
                    self.compiled_sources(package_hash="sha256:" + "d" * 64),
                    self.compiled_sources(package_hash="sha256:" + "e" * 64),
                ),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ) as prepare,
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=original)
            )
            resume_operation(
                self.options(provider=provider, compile_inputs=changed)
            )

        self.assertEqual(prepare.call_count, 2)

    def test_nonterminal_analysis_is_recomputed_on_resume(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                side_effect=(
                    self.pipeline_run("partial"),
                    self.pipeline_run("v1_input_required"),
                ),
            ) as finalize_api,
        ):
            first = finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            second = resume_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )

        self.assertEqual(first.status, "partial")
        self.assertEqual(second.status, "awaiting_v1")
        self.assertEqual(finalize_api.call_count, 2)

    def test_malformed_visual_id_does_not_refetch_successful_ids(self):
        class PerIdProvider:
            def __init__(inner_self):
                inner_self.batches = []

            def fetch_many(inner_self, player_ids, *, timeout_seconds):
                inner_self.batches.append(player_ids)
                if len(inner_self.batches) == 1:
                    return {
                        "H8": raw_profile("H8"),
                        "H9": {"player_id": "H9"},
                    }
                return {"H9": raw_profile("H9")}

        provider = PerIdProvider()
        inputs = self.compile_inputs(missing=("H8", "H9"))

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            result = finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )

        self.assertEqual(result.status, "awaiting_v1")
        self.assertEqual(provider.batches, [("H8", "H9"), ("H9",)])
        self.assertEqual(result.state.source_retry_count, 1)

    def test_unexpected_provider_keys_do_not_discard_requested_successes(self):
        class UnexpectedKeyProvider:
            def __init__(inner_self):
                inner_self.batches = []

            def fetch_many(inner_self, player_ids, *, timeout_seconds):
                inner_self.batches.append(player_ids)
                if len(inner_self.batches) == 1:
                    return {
                        "H8": raw_profile("H8"),
                        "H9": {"player_id": "H9"},
                        "EXTRA": raw_profile("EXTRA"),
                        7: raw_profile("SEVEN"),
                    }
                return {"H9": raw_profile("H9")}

        provider = UnexpectedKeyProvider()
        inputs = self.compile_inputs(missing=("H8", "H9"))
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            result = finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )

        progress = json.loads(
            (
                self.root
                / "cache/pregame/2026-07-24/operations/visual-progress.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(result.status, "awaiting_v1")
        self.assertEqual(provider.batches, [("H8", "H9"), ("H9",)])
        self.assertEqual(
            progress["unexpected_provider_keys"], ["EXTRA", "int:7"]
        )

    def test_partial_public_prepare_is_retried_until_prepared(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs(phase="EXPECTED")
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                side_effect=(
                    self.pipeline_run("partial", v2_recomputes=0),
                    self.pipeline_run("prepared", v2_recomputes=0),
                ),
            ) as prepare,
        ):
            first = prepare_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            second = prepare_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )

        self.assertEqual(first.status, "partial")
        self.assertEqual(second.status, "prepared")
        self.assertEqual(prepare.call_count, 2)
        self.assertFalse(
            any(
                row.stage == "prepare" and row.status == "complete"
                for row in first.state.checkpoints
            )
        )

    def test_partial_finalize_prepare_stops_and_retries_prepare_day(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                side_effect=(
                    self.pipeline_run("partial", v2_recomputes=0),
                    self.pipeline_run("prepared", v2_recomputes=0),
                ),
            ) as prepare,
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ) as finalize,
        ):
            first = finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            second = resume_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )

        self.assertEqual(first.status, "partial")
        self.assertEqual(second.status, "awaiting_v1")
        self.assertEqual(prepare.call_count, 2)
        self.assertEqual(finalize.call_count, 1)

    def test_public_prepare_is_reused_by_finalize_with_identical_lineage(self):
        provider = CountingProvider()
        prepare_inputs = self.compile_inputs(missing=(), phase="EXPECTED")
        final_inputs = self.compile_inputs(missing=())
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ) as prepare,
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            prepared = prepare_operation(
                self.options(
                    provider=provider,
                    compile_inputs=prepare_inputs,
                )
            )
            finalized = finalize_operation(
                self.options(
                    provider=provider,
                    compile_inputs=final_inputs,
                )
            )

        self.assertEqual(prepared.status, "prepared")
        self.assertEqual(finalized.status, "awaiting_v1")
        self.assertEqual(prepare.call_count, 1)

    def test_status_preserves_awaiting_v1_after_finalize(self):
        provider = CountingProvider()
        inputs = self.compile_inputs(missing=())
        options = self.options(
            provider=provider,
            compile_inputs=inputs,
        )
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            finalized = finalize_operation(options)
            status = operation_status(options)

        self.assertEqual(finalized.status, "awaiting_v1")
        self.assertEqual(status.status, "awaiting_v1")

    def test_finalize_rejects_tampered_persisted_prepare_result(self):
        provider = CountingProvider()
        prepare_inputs = self.compile_inputs(missing=(), phase="EXPECTED")
        final_inputs = self.compile_inputs(missing=())
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ) as prepare,
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            prepare_operation(
                self.options(
                    provider=provider,
                    compile_inputs=prepare_inputs,
                )
            )
            result_path = (
                self.root
                / "cache/pregame/2026-07-24/operations/prepare-result.json"
            )
            result = json.loads(result_path.read_text(encoding="utf-8"))
            result["run_id"] = "tampered"
            result_path.write_text(json.dumps(result), encoding="utf-8")
            finalized = finalize_operation(
                self.options(
                    provider=provider,
                    compile_inputs=final_inputs,
                )
            )

        self.assertEqual(finalized.status, "awaiting_v1")
        self.assertEqual(prepare.call_count, 2)

    def test_cached_prepare_verification_crossing_budget_is_not_complete(self):
        provider = CountingProvider()
        inputs = self.compile_inputs(missing=(), phase="EXPECTED")
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ) as prepare,
        ):
            prepare_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            real_read = runner_module._read_verified_result

            def read_and_expire(*args, **kwargs):
                payload = real_read(*args, **kwargs)
                self.monotonic.advance(600.0)
                return payload

            with patch.object(
                runner_module,
                "_read_verified_result",
                side_effect=read_and_expire,
            ):
                cached = prepare_operation(
                    self.options(provider=provider, compile_inputs=inputs)
                )

        self.assertEqual(cached.status, "partial")
        self.assertEqual(prepare.call_count, 1)

    def test_prepare_only_status_expiring_after_result_verification_is_partial(self):
        provider = CountingProvider()
        inputs = self.compile_inputs(missing=(), phase="EXPECTED")
        options = replace(
            self.options(provider=provider, compile_inputs=inputs),
            confirmed_lineups=None,
        )
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
        ):
            prepared = prepare_operation(options)

        self.assertEqual(prepared.status, "prepared")
        real_verify = runner_module._has_verified_checkpoint

        def verify_and_expire(*args, **kwargs):
            verified = real_verify(*args, **kwargs)
            if args[1] == "prepare":
                self.monotonic.advance(600.0)
            return verified

        with patch.object(
            runner_module,
            "_has_verified_checkpoint",
            side_effect=verify_and_expire,
        ):
            status = operation_status(options)

        self.assertEqual(status.status, "partial")
        self.assertEqual(
            status.metrics["budget"]["exceeded_stage"], "prepare"
        )

    def test_cached_publish_verification_crossing_budget_is_not_complete(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        published = self.valid_published_run()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=published,
            ) as publish,
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )
            real_read = runner_module._read_verified_result

            def read_and_expire(*args, **kwargs):
                payload = real_read(*args, **kwargs)
                if kwargs.get("stage") == "publish":
                    self.monotonic.advance(600.0)
                return payload

            with patch.object(
                runner_module,
                "_read_verified_result",
                side_effect=read_and_expire,
            ):
                cached = resume_operation(
                    self.options(
                        provider=provider,
                        compile_inputs=inputs,
                        v1_capture_root=self.v1_root,
                    )
                )

        self.assertEqual(cached.status, "partial")
        self.assertEqual(publish.call_count, 1)

    def test_publish_day_result_is_revalidated_before_checkpoint_completion(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        published = self.valid_published_run()
        marker_path = published.root / "FINALIZED"
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        marker["run_id"] = "other-run"
        marker_path.write_bytes(
            publisher_module.canonical_json_bytes(marker)
        )
        self.assertTrue(publisher_module.verify_checksums(published.root))

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=published,
            ),
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            with self.assertRaisesRegex(
                FileExistsError,
                "published output failed immutable validation",
            ):
                resume_operation(
                    self.options(
                        provider=provider,
                        compile_inputs=inputs,
                        v1_capture_root=self.v1_root,
                    )
                )

        state = runner_module._operation_store(
            self.options(
                provider=provider,
                compile_inputs=inputs,
                v1_capture_root=self.v1_root,
            )
        ).load()
        self.assertFalse(
            any(
                row.stage == "publish" and row.status == "complete"
                for row in state.checkpoints
            )
        )
        self.assertEqual(state.checkpoints[-1].stage, "publish")
        self.assertEqual(state.checkpoints[-1].status, "failed")

    def test_status_rejects_missing_or_misbound_final_publication(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        published = self.valid_published_run()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=published,
            ),
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )

        marker_path = published.root / "FINALIZED"
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        marker["run_id"] = "other-run"
        marker_path.write_bytes(publisher_module.canonical_json_bytes(marker))
        checksums = publisher_module._checksums_for(published.root)
        (published.root / "SHA256SUMS").write_bytes(
            publisher_module._checksum_bytes(checksums)
        )
        self.assertTrue(publisher_module.verify_checksums(published.root))

        misbound = operation_status(
            self.options(
                provider=provider,
                compile_inputs=inputs,
                v1_capture_root=self.v1_root,
            )
        )
        self.assertNotEqual(misbound.status, "complete")
        self.assertIsNone(misbound.published_root)

        publisher_module.shutil.rmtree(published.root)
        missing = operation_status(
            self.options(
                provider=provider,
                compile_inputs=inputs,
                v1_capture_root=self.v1_root,
            )
        )
        self.assertNotEqual(missing.status, "complete")
        self.assertIsNone(missing.published_root)

    def test_missing_final_publication_is_republished_not_reused(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        published = self.valid_published_run()

        def publish_current(_options):
            if not published.root.exists():
                return self.valid_published_run()
            return published

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                side_effect=publish_current,
            ) as publish,
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )
            publisher_module.shutil.rmtree(published.root)
            republished = resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )

        self.assertEqual(republished.status, "complete")
        self.assertEqual(publish.call_count, 2)
        self.assertNotIn("publish", republished.reused_stages)

    def test_visual_attempts_and_successes_are_durable_across_resume(self):
        class ResumeProvider:
            def __init__(inner_self):
                inner_self.batches = []

            def fetch_many(inner_self, player_ids, *, timeout_seconds):
                inner_self.batches.append(player_ids)
                if len(inner_self.batches) == 1:
                    self.monotonic.advance(90.0)
                    return {"H8": raw_profile("H8")}
                return {"H9": raw_profile("H9")}

        provider = ResumeProvider()
        inputs = self.compile_inputs(missing=("H8", "H9"))
        with patch(
            "analysis_tools.pregame_operations.runner."
            "compile_operation_sources",
            return_value=self.compiled_sources(),
        ), patch(
            "analysis_tools.pregame_operations.runner.prepare_day",
            return_value=self.pipeline_run("prepared", v2_recomputes=0),
        ), patch(
            "analysis_tools.pregame_operations.runner.finalize_day",
            return_value=self.pipeline_run("v1_input_required"),
        ):
            first = finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            second = resume_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )

        self.assertEqual(first.status, "partial")
        self.assertEqual(second.status, "awaiting_v1")
        self.assertEqual(provider.batches, [("H8", "H9"), ("H9",)])
        self.assertEqual(second.state.source_retry_count, 1)

    def test_interrupted_source_attempt_keeps_original_ninety_second_window(self):
        wall_clock = MutableClock(
            datetime.fromisoformat("2026-07-24T17:00:00+09:00")
        )

        class InterruptedProvider:
            def __init__(inner_self):
                inner_self.timeouts = []

            def fetch_many(inner_self, player_ids, *, timeout_seconds):
                inner_self.timeouts.append(timeout_seconds)
                if len(inner_self.timeouts) == 1:
                    self.monotonic.advance(85.0)
                    wall_clock.advance(85.0)
                    raise KeyboardInterrupt("simulated process interruption")
                self.monotonic.advance(6.0)
                wall_clock.advance(6.0)
                return {"H9": raw_profile("H9")}

        provider = InterruptedProvider()
        inputs = self.compile_inputs()
        options = replace(
            self.options(provider=provider, compile_inputs=inputs),
            clock=wall_clock,
        )
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
        ):
            with self.assertRaisesRegex(
                KeyboardInterrupt, "simulated process interruption"
            ):
                finalize_operation(options)
            resumed = resume_operation(options)

        self.assertEqual(provider.timeouts, [90.0, 5.0])
        self.assertEqual(resumed.status, "blocked")

    def test_status_binds_current_snapshot_and_verified_publish_result(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        published = self.valid_published_run()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=published,
            ),
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )

        changed_at = "2026-07-24T17:02:00+09:00"
        self.confirmed_path.write_text(
            json.dumps(
                lineup_document(phase="FINAL", captured_at=changed_at)
            )
        )
        changed_inputs = self.compile_inputs(captured_at=changed_at)
        status = operation_status(
            self.options(
                provider=provider,
                compile_inputs=changed_inputs,
                v1_capture_root=self.v1_root,
            )
        )
        self.assertNotEqual(status.status, "complete")
        self.assertIsNone(status.published_root)

        self.confirmed_path.write_text(json.dumps(self.confirmed_document))
        publish_path = (
            self.root
            / "cache/pregame/2026-07-24/operations/publish-result.json"
        )
        tampered = json.loads(publish_path.read_text())
        tampered["published_root"] = str(self.root / "tampered")
        publish_path.write_text(json.dumps(tampered))
        tampered_status = operation_status(
            self.options(
                provider=provider,
                compile_inputs=inputs,
                v1_capture_root=self.v1_root,
            )
        )
        self.assertNotEqual(tampered_status.status, "complete")
        self.assertIsNone(tampered_status.published_root)

    def test_publish_result_hash_mismatch_forces_idempotent_republish(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        published = self.valid_published_run()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=published,
            ) as publish,
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )
            publish_path = (
                self.root
                / "cache/pregame/2026-07-24/operations/publish-result.json"
            )
            payload = json.loads(publish_path.read_text())
            payload["checksums"] = {"tampered": "0" * 64}
            publish_path.write_text(json.dumps(payload))
            result = resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )

        self.assertEqual(result.status, "complete")
        self.assertEqual(publish.call_count, 2)

    def test_exact_snapshot_phase_captured_at_and_final_flags_are_required(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        expected_phase = self.compile_inputs(phase="EXPECTED")
        with self.assertRaisesRegex(
            ValueError,
            "compile_inputs slate does not match final lineup snapshot",
        ):
            finalize_operation(
                self.options(
                    provider=provider,
                    compile_inputs=expected_phase,
                )
            )

        changed_capture = self.compile_inputs(
            captured_at="2026-07-24T16:59:00+09:00"
        )
        with self.assertRaisesRegex(
            ValueError,
            "compile_inputs slate does not match final lineup snapshot",
        ):
            finalize_operation(
                self.options(
                    provider=provider,
                    compile_inputs=changed_capture,
                )
            )

    def test_v1_capture_root_must_be_a_directory(self):
        capture_file = self.root / "v1.json"
        capture_file.write_text("{}")
        with self.assertRaisesRegex(
            ValueError,
            "v1_capture_root must be a directory",
        ):
            operation_status(
                self.options(v1_capture_root=capture_file)
            )

    def test_budget_contract_enforces_caps_and_allows_zero_retries(self):
        for budget in (
            TimeBudget(normal_seconds=300.1),
            TimeBudget(targeted_seconds=480.1),
            TimeBudget(targeted_source_seconds=90.1),
            TimeBudget(absolute_seconds=600.1),
            TimeBudget(source_retry_limit=2),
        ):
            with self.subTest(budget=budget):
                with self.assertRaises(ValueError):
                    operation_status(self.options(budget=budget))

        status = operation_status(
            self.options(budget=TimeBudget(source_retry_limit=0))
        )
        self.assertEqual(status.status, "not_started")

    def test_delayed_v1_resume_preserves_final_epoch_and_operator_wait(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        wall_clock = MutableClock(
            datetime.fromisoformat("2026-07-24T17:00:00+09:00")
        )
        options = replace(
            self.options(provider=provider, compile_inputs=inputs),
            clock=wall_clock,
        )
        published = self.valid_published_run()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=published,
            ),
        ):
            first = finalize_operation(options)
            wall_clock.advance(420.0)
            self.monotonic.advance(420.0)
            status = operation_status(options)
            resumed = resume_operation(
                replace(options, v1_capture_root=self.v1_root)
            )

        self.assertEqual(first.status, "awaiting_v1")
        self.assertEqual(status.metrics["budget"]["remaining_seconds"], 180.0)
        self.assertEqual(resumed.status, "complete")
        self.assertEqual(resumed.metrics["budget"]["remaining_seconds"], 180.0)
        self.assertEqual(
            resumed.state.final_request_received_at,
            "2026-07-24T17:00:00+09:00",
        )
        self.assertEqual(resumed.metrics["user_wait_seconds"], 420.0)
        self.assertEqual(resumed.metrics["operator_wait_seconds"], 420.0)
        self.assertEqual(resumed.metrics["external_wait_seconds"], 0.0)
        self.assertEqual(resumed.metrics["compute_seconds"], 0.0)

    def test_repeated_final_preserves_original_operator_wait_start(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        wall_clock = MutableClock(
            datetime.fromisoformat("2026-07-24T17:00:00+09:00")
        )
        options = replace(
            self.options(provider=provider, compile_inputs=inputs),
            clock=wall_clock,
        )
        published = self.valid_published_run()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=published,
            ),
        ):
            first = finalize_operation(options)
            wall_clock.advance(120.0)
            self.monotonic.advance(120.0)
            repeated = finalize_operation(options)
            wall_clock.advance(300.0)
            self.monotonic.advance(300.0)
            resumed = resume_operation(
                replace(options, v1_capture_root=self.v1_root)
            )

        self.assertEqual(first.status, "awaiting_v1")
        self.assertEqual(repeated.status, "awaiting_v1")
        self.assertEqual(resumed.status, "complete")
        self.assertEqual(resumed.metrics["operator_wait_seconds"], 420.0)
        awaiting = [
            row
            for row in resumed.state.checkpoints
            if row.stage == "awaiting_v1"
        ]
        self.assertEqual(len(awaiting), 1)
        self.assertEqual(
            awaiting[0].started_at,
            "2026-07-24T17:00:00+09:00",
        )

    def test_resume_after_original_absolute_deadline_cannot_publish(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        wall_clock = MutableClock(
            datetime.fromisoformat("2026-07-24T17:00:00+09:00")
        )
        options = replace(
            self.options(provider=provider, compile_inputs=inputs),
            clock=wall_clock,
        )
        published = self.valid_published_run()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                return_value=published,
            ) as publish,
        ):
            first = finalize_operation(options)
            wall_clock.advance(601.0)
            self.monotonic.advance(601.0)
            resumed = resume_operation(
                replace(options, v1_capture_root=self.v1_root)
            )

        self.assertEqual(first.status, "awaiting_v1")
        self.assertEqual(resumed.status, "partial")
        self.assertEqual(resumed.metrics["budget"]["remaining_seconds"], 0.0)
        publish.assert_not_called()

    def test_deadline_crossing_during_v1_hashing_prevents_publication(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner._path_hash",
                side_effect=lambda path: (
                    self.monotonic.advance(600.0)
                    or "sha256:" + "9" * 64
                ),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day"
            ) as publish,
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            result = resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )

        self.assertEqual(result.status, "partial")
        publish.assert_not_called()

    def test_deadline_crossing_during_publication_never_returns_complete(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()
        published = PublishedRun(
            root=self.root / "data/pregame/2026-07-24/final",
            run_id="run-1",
            checksums={"pipeline-run.json": "f" * 64},
        )

        def publish_and_expire(options):
            self.monotonic.advance(600.0)
            return published

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                return_value=self.pipeline_run("v1_input_required"),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.publish_day",
                side_effect=publish_and_expire,
            ),
        ):
            finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )
            result = resume_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                    v1_capture_root=self.v1_root,
                )
            )

        self.assertEqual(result.status, "partial")
        self.assertFalse(
            any(
                row.stage == "publish" and row.status == "complete"
                for row in result.state.checkpoints
            )
        )

    def test_deadline_crossing_during_prepare_never_completes_checkpoint(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs(phase="EXPECTED")

        def prepare_and_expire(options):
            self.monotonic.advance(600.0)
            return self.pipeline_run("prepared", v2_recomputes=0)

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                side_effect=prepare_and_expire,
            ),
        ):
            result = prepare_operation(
                self.options(
                    provider=provider,
                    compile_inputs=inputs,
                )
            )

        self.assertEqual(result.status, "partial")
        self.assertFalse(
            any(
                row.stage == "prepare" and row.status == "complete"
                for row in result.state.checkpoints
            )
        )

    def test_deadline_crossing_during_analysis_never_completes_checkpoint(self):
        provider = CountingProvider({"H9": raw_profile("H9")})
        inputs = self.compile_inputs()

        def finalize_and_expire(options):
            self.monotonic.advance(600.0)
            return self.pipeline_run("v1_input_required")

        with (
            patch(
                "analysis_tools.pregame_operations.runner."
                "compile_operation_sources",
                return_value=self.compiled_sources(),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.prepare_day",
                return_value=self.pipeline_run("prepared", v2_recomputes=0),
            ),
            patch(
                "analysis_tools.pregame_operations.runner.finalize_day",
                side_effect=finalize_and_expire,
            ),
        ):
            result = finalize_operation(
                self.options(provider=provider, compile_inputs=inputs)
            )

        self.assertEqual(result.status, "partial")
        self.assertFalse(
            any(
                row.stage == "analysis" and row.status == "complete"
                for row in result.state.checkpoints
            )
        )


if __name__ == "__main__":
    unittest.main()
