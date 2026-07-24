import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from analysis_tools.pregame_operations.compiler import CompileInputs
from analysis_tools.pregame_operations.contracts import TimeBudget
from analysis_tools.pregame_operations.runner import (
    OperationOptions,
    finalize_operation,
    operation_status,
    prepare_operation,
    resume_operation,
)
from analysis_tools.pregame_operations.visual import (
    assess_visual_readiness,
    build_visual_manifest,
)
from analysis_tools.pregame_pipeline.lineups import normalize_lineup_document
from analysis_tools.pregame_pipeline.orchestrator import PipelineRun
from analysis_tools.pregame_pipeline.publisher import PublishedRun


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
        "observed_at": OBSERVED_AT,
        "pitch_avg": 0.300,
        "velocity_avg": 0.280,
    }


def lineup_document(*, away="AWAY", phase="EXPECTED"):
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
        "captured_at": "2026-07-24T17:00:00+09:00",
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

    def compile_inputs(self, *, missing=("H9",), away="AWAY"):
        document = lineup_document(away=away, phase="FINAL")
        slate = normalize_lineup_document(
            document,
            game_date=GAME_DATE,
            phase="FINAL",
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
        v1_slate=None,
        budget=TimeBudget(),
    ):
        return OperationOptions(
            repository_root=self.root,
            game_date=GAME_DATE,
            expected_lineups=self.expected_path,
            confirmed_lineups=self.confirmed_path,
            v1_slate=v1_slate,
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

    def compiled_sources(self):
        source_root = self.root / "data/pregame/2026-07-24/sources"
        return SimpleNamespace(
            source_root=source_root,
            raw_response_path=source_root / "visual-raw-response.json",
            baseball_evidence_path=source_root / "baseball-evidence.json",
            market_path=source_root / "market-lines.json",
            context_path=source_root / "game-context.json",
            content_hash="sha256:" + "c" * 64,
        )

    def test_prepare_merges_provider_results_in_one_batch_before_pipeline(self):
        provider = CountingProvider(
            {"H8": raw_profile("H8"), "H9": raw_profile("H9")}
        )
        inputs = self.compile_inputs(missing=("H8", "H9"))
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
        self.assertEqual(provider.timeouts, [480.0])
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
        published = PublishedRun(
            root=self.root / "data/pregame/2026-07-24/final",
            run_id="run-1",
            checksums={"pipeline-run.json": "f" * 64},
        )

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
                    v1_slate=self.v1_root,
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

        status = operation_status(
            self.options(
                provider=provider,
                compile_inputs=inputs,
                v1_slate=self.v1_root,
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


if __name__ == "__main__":
    unittest.main()
