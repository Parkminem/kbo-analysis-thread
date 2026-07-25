from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from analysis_tools.pregame_pipeline import orchestrator as orchestrator_module
from analysis_tools.pregame_pipeline.contracts import PipelineIssue, SourceRecord
from analysis_tools.pregame_pipeline.orchestrator import (
    DefaultTargetedRefresher,
    PipelineOptions,
    RefreshRequest,
    RefreshResult,
    compare_incremental_full,
    finalize_day,
    measured_stage,
    prepare_day,
    refresh_with_budget,
)
from analysis_tools.pregame_pipeline.prepared_cache import PreparedCache
from analysis_tools.model_v2.sources import (
    NaverSourceAdapter,
    SourceSnapshotCache,
)
from tests.pregame_pipeline.test_v1_adapter import write_valid_v1_fixture
from tests.model_v2.live_test_support import (
    batting_cycle,
    bullpen_profile,
    fitted_artifact,
    hitter_profiles,
    starter_profile,
    write_artifact,
)


GAME_DATE = date(2026, 7, 23)
CAPTURED_AT = "2026-07-23T17:00:00+09:00"
FIRST_PITCH = "2026-07-23T18:30:00+09:00"


class FixtureRefresher:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def refresh(self, *, source_kind, game_ids, player_ids):
        self.calls.append((source_kind, game_ids, player_ids))
        result = self.results[source_kind]
        return result() if callable(result) else result


class OrchestratorTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.fitted_path = write_artifact(
            self.root / "fitted.json", fitted_artifact()
        )
        self.config_path = (
            Path(__file__).resolve().parents[2] / "config" / "model_v2.yaml"
        )

    def test_one_game_identity_failure_does_not_block_other_game(self):
        valid = self._game("20260723-NC-LG", "NC", "LG")
        invalid = self._game("20260723-HH-KIA", "HH", "KIA")
        expected_path, final_path = self._write_lineups([valid, invalid])
        final_payload = json.loads(final_path.read_text(encoding="utf-8"))
        final_payload["games"][1]["home_lineup"][0]["name"] = "Wrong Identity"
        self._write_json(final_path, final_payload)
        self._write_prepared([valid, invalid])

        result = finalize_day(
            self._options(expected_path=expected_path, final_path=final_path)
        )

        self.assertEqual(
            result.counts, {"completed": 1, "blocked": 1, "partial": 0}
        )
        self.assertEqual(result.games["20260723-NC-LG"]["status"], "completed")
        self.assertEqual(result.games["20260723-HH-KIA"]["status"], "blocked")
        self.assertEqual(
            result.games["20260723-HH-KIA"]["issues"][0]["stage"],
            "validate_identities",
        )
        parity_state = json.loads(
            (
                self.root
                / "cache"
                / "pregame"
                / "shared"
                / "parity-state.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(parity_state["passed_final_dates"], [])

    def test_market_only_delta_reuses_baseball_projection(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game], total=8.5)

        first = finalize_day(
            self._options(expected_path=expected_path, final_path=final_path)
        )
        self._write_prepared([game], total=9.5)
        second = finalize_day(
            replace(
                self._options(
                    expected_path=expected_path,
                    final_path=final_path,
                ),
                clock=lambda: datetime.fromisoformat(
                    "2026-07-23T17:16:00+09:00"
                ),
            )
        )

        self.assertEqual(first.baseball_hashes, second.baseball_hashes)
        self.assertNotEqual(first.threshold_hashes, second.threshold_hashes)
        self.assertEqual(second.metrics["v2_baseball_recomputes"], 0)
        self.assertEqual(second.metrics["v2_market_retranslations"], 1)
        second_artifact = json.loads(
            (
                second.staging_root
                / "v2-output"
                / GAME_DATE.isoformat()
                / "20260723-NC-LG.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            second.baseball_hashes["20260723-NC-LG"],
            second_artifact["baseball_hash"],
        )

    def test_final_capture_at_first_pitch_is_slate_wide_contract_failure(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        payload = json.loads(final_path.read_text(encoding="utf-8"))
        payload["captured_at"] = FIRST_PITCH
        self._write_json(final_path, payload)
        self._write_prepared([game])

        with self.assertRaisesRegex(
            ValueError, "strictly before every first pitch"
        ):
            finalize_day(
                self._options(
                    expected_path=expected_path, final_path=final_path
                )
            )

    def test_final_inherits_expected_schedule_and_venue_but_not_cancelled_game(self):
        played = self._game("20260723-NC-LG", "NC", "LG")
        cancelled = self._game("20260723-OB-KT", "OB", "KT")
        expected_path, final_path = self._write_lineups(
            [played, cancelled]
        )
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        expected["games"][0].pop("scheduled_first_pitch")
        expected["games"][0]["first_pitch"] = "18:30"
        expected["games"][0]["venue"] = "EXPECTED-JAMSIL"
        self._write_json(expected_path, expected)
        final = json.loads(final_path.read_text(encoding="utf-8"))
        final["games"] = [final["games"][0]]
        final["games"][0].pop("scheduled_first_pitch")
        final["games"][0].pop("venue")
        self._write_json(final_path, final)
        self._write_prepared([played, cancelled])
        cache = PreparedCache(self.root / "cache" / "pregame")
        prepared_expected = cache.read(
            GAME_DATE, "expected-lineups"
        ).payload
        prepared_expected["document"] = expected
        cache.write(GAME_DATE, "expected-lineups", prepared_expected)

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
            )
        )

        self.assertEqual(
            result.counts,
            {"completed": 1, "blocked": 0, "partial": 0},
        )
        self.assertNotIn("20260723-OB-KT", result.games)
        packet = json.loads(
            (result.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        confirmed = packet["confirmed_lineups"]["20260723-NC-LG"]
        self.assertEqual(
            confirmed["scheduled_first_pitch"], FIRST_PITCH
        )
        self.assertEqual(confirmed["venue"], "EXPECTED-JAMSIL")

    def test_prepare_reuses_exact_precomputed_expected_responses(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, _final_path = self._write_lineups([game])
        self._write_source_documents([game])
        response_path = (
            self.root
            / "cache"
            / "visualbaseball"
            / GAME_DATE.isoformat()
            / "prelineup"
            / "expected_response.json"
        )
        teams = {}
        for side, team_id, opponent_starter in (
            ("away_lineup", "NC", game["home_starter"]),
            ("home_lineup", "LG", game["away_starter"]),
        ):
            teams[team_id] = {
                "game_id": game["game_id"],
                "opposing_starter": opponent_starter,
                "players": [
                    {
                        "player_id": row["player_id"],
                        "name": row["name"],
                        "slot": row["slot"],
                        "pitch_avg": 0.100 + row["slot"] / 1000,
                        "velocity_avg": 0.200 + row["slot"] / 1000,
                        "pitch_sample_sum": 100 + row["slot"],
                        "velocity_sample_sum": 50 + row["slot"],
                    }
                    for row in game[side]
                ],
            }
        self._write_json(
            response_path,
            {
                "schema_version": "visual-response-expected.v3",
                "game_date": GAME_DATE.isoformat(),
                "phase": "EXPECTED",
                "observed_at": "2026-07-23T14:43:37+09:00",
                "teams": teams,
            },
        )

        result = prepare_day(
            self._options(expected_path=expected_path, final_path=None)
        )

        self.assertEqual(result.metrics["visual_player_recomputes"], 0)
        prepared = PreparedCache(
            self.root / "cache" / "pregame"
        ).read(GAME_DATE, "expected-response").payload
        response = prepared["players"][
            "20260723-NC-LG:away:NC-H1"
        ]
        self.assertEqual(response["player_id"], "NC-H1")
        self.assertEqual(response["pitch_avg"], 0.101)
        self.assertEqual(response["velocity_avg"], 0.201)
        self.assertEqual(response["pitch_opportunities"], 101)
        self.assertEqual(response["velocity_opportunities"], 51)
        self.assertEqual(response["pitch_types"], [])
        self.assertEqual(response["velocity_bands"], [])

    def test_prepare_stages_and_starter_fallback_feed_finalize(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_source_documents([game])

        prepared = prepare_day(
            self._options(expected_path=expected_path, final_path=None)
        )
        final_payload = json.loads(final_path.read_text(encoding="utf-8"))
        del final_payload["games"][0]["away_starter"]
        del final_payload["games"][0]["home_starter"]
        self._write_json(final_path, final_payload)
        finalized = finalize_day(
            self._options(expected_path=expected_path, final_path=final_path)
        )

        self.assertEqual(
            [row["name"] for row in prepared.metrics["stages"]],
            [
                "discover_sources",
                "normalize_expected_lineups",
                "build_player_index",
                "build_starter_index",
                "update_bullpen_ledger",
                "prepare_market",
                "prepare_expected_responses",
                "write_prepared_state",
            ],
        )
        self.assertEqual(finalized.counts["completed"], 1)
        self.assertTrue(
            finalized.metrics["lineup_deltas"]["20260723-NC-LG"][
                "starter_changed"
            ]
        )
        packet = json.loads(
            (finalized.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            set(
                packet["starter_pitch_mixes"]["LG-SP"][
                    "full_pitch_mix"
                ][0]
            ),
            {"pitch_type", "usage", "velocity_kph"},
        )
        self.assertIn(
            "top3_velocity_mix",
            packet["starter_pitch_mixes"]["LG-SP"],
        )

    def test_incomplete_identity_only_hitter_requests_statiz_refresh(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        replacement = {
            "slot": 1,
            "player_id": "NC-NEW",
            "name": "NC New Hitter",
            "position": "CF",
        }
        game["away_lineup"][0] = replacement
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        player_index = cache.read(GAME_DATE, "player-index").payload
        player_index["players"]["NC-NEW"] = {
            "player_id": "NC-NEW",
            "name": "NC New Hitter",
            "team_id": "NC",
            "slot": 1,
        }
        player_index["visual_batters"]["NC-NEW"] = dict(
            player_index["visual_batters"]["NC-H1"],
            player_id="NC-NEW",
        )
        player_index["visual_source_hashes"]["NC-NEW"] = (
            "sha256:" + "d" * 64
        )
        cache.write(GAME_DATE, "player-index", player_index)
        refresher = FixtureRefresher(
            {
                "statiz": RefreshResult(
                    (),
                    (
                        PipelineIssue(
                            stage="statiz_delta",
                            game_id=game["game_id"],
                            player_id="NC-NEW",
                            reason="player_cache_miss",
                            retry="operator_source_session",
                            quality_impact="blocked_missing_hitter_profile",
                        ),
                    ),
                )
            }
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertIn(
            ("statiz", (game["game_id"],), ("NC-NEW",)),
            refresher.calls,
        )
        self.assertNotEqual(
            result.games[game["game_id"]]["status"], "completed"
        )

    def test_analysis_packet_is_complete_and_parity_date_is_idempotent(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])

        first = finalize_day(
            self._options(expected_path=expected_path, final_path=final_path)
        )
        second = finalize_day(
            self._options(expected_path=expected_path, final_path=final_path)
        )

        state = json.loads(
            (
                self.root
                / "cache"
                / "pregame"
                / "shared"
                / "parity-state.json"
            ).read_text(encoding="utf-8")
        )
        packet = json.loads(
            (second.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(state["passed_final_dates"], ["2026-07-23"])
        self.assertEqual(first.parity["status"], "passed")
        self.assertEqual(second.parity["status"], "passed")
        self.assertEqual(len(packet["hitter_responses"]), 18)
        self.assertEqual(
            set(next(iter(packet["hitter_responses"].values()))["pitch_types"]),
            {"forkball", "sweeper"},
        )
        self.assertEqual(
            set(packet["response_aggregates"]["20260723-NC-LG"]),
            {"away", "home"},
        )
        self.assertEqual(
            set(packet),
            {
                "schema_version",
                "game_date",
                "frozen_input_hash",
                "confirmed_lineups",
                "starter_pitch_mixes",
                "hitter_responses",
                "response_aggregates",
                "batting_cycles",
                "bullpen",
                "market_thresholds",
                "v2",
                "data_limitations",
                "parity",
            },
        )

    def test_missing_market_authority_blocks_game_before_frozen_bundle(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        market = cache.read(GAME_DATE, "market").payload
        market["authority"].pop(game["game_id"])
        cache.write(GAME_DATE, "market", market)
        refresher = FixtureRefresher(
            {"market": RefreshResult((), ())}
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertEqual(
            result.games[game["game_id"]]["status"],
            "blocked",
        )
        self.assertIn(
            "market authority",
            result.games[game["game_id"]]["issues"][0]["reason"],
        )
        self.assertNotEqual(result.status, "complete")
        self.assertEqual(result.counts["blocked"], 1)

    def test_five_game_visual_failure_stages_four_unaffected_games(self):
        games = [
            self._game(f"G{index}", f"A{index}", f"H{index}")
            for index in range(1, 6)
        ]
        expected_path, final_path = self._write_lineups(games)
        self._write_prepared(games)
        failed_player = "H5-H9"
        cache = PreparedCache(self.root / "cache" / "pregame")
        players = cache.read(GAME_DATE, "player-index").payload
        players["visual_batters"].pop(failed_player)
        players["visual_source_hashes"].pop(failed_player)
        cache.write(GAME_DATE, "player-index", players)
        refresher = FixtureRefresher(
            {
                "visual_batter": RefreshResult(
                    (),
                    (
                        PipelineIssue(
                            stage="visual_batter_delta",
                            game_id="G5",
                            player_id=failed_player,
                            reason="raw_profile_unavailable",
                            retry="operator_source_session",
                            quality_impact=(
                                "blocked_missing_visual_source"
                            ),
                        ),
                    ),
                )
            }
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertEqual(result.status, "partial")
        self.assertEqual(
            result.counts,
            {"completed": 4, "blocked": 1, "partial": 0},
        )
        self.assertEqual(result.games["G5"]["status"], "blocked")
        self.assertEqual(result.v2_counts["projected"], 4)
        thresholds = json.loads(
            (result.staging_root / "v2-input/thresholds.json").read_text()
        )
        self.assertEqual(
            {row["game_id"] for row in thresholds["games"]},
            {"G1", "G2", "G3", "G4"},
        )
        packet = json.loads(
            (result.staging_root / "analysis-packet.json").read_text()
        )
        self.assertEqual(
            set(packet["confirmed_lineups"]),
            {"G1", "G2", "G3", "G4"},
        )
        self.assertTrue(
            any(
                row["game_id"] == "G5"
                and row["player_id"] == failed_player
                for row in packet["data_limitations"]
            )
        )

    def test_full_verification_fails_when_raw_response_computation_fails(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        options = self._options(
            expected_path=expected_path, final_path=final_path
        )
        finalize_day(options)

        with patch.object(
            orchestrator_module,
            "compute_player_response",
            side_effect=ValueError("raw response sentinel"),
        ) as compute:
            result = finalize_day(
                replace(options, verify_full_recompute=True)
            )

        self.assertGreater(compute.call_count, 0)
        self.assertEqual(result.status, "parity_failure")
        self.assertEqual(result.parity["status"], "failed")
        self.assertIn("full recompute", result.parity["reason"])

    def test_full_verification_recomputes_every_nonexcluded_response(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        options = self._options(
            expected_path=expected_path, final_path=final_path
        )
        finalize_day(options)
        real_compute = orchestrator_module.compute_player_response

        with patch.object(
            orchestrator_module,
            "compute_player_response",
            wraps=real_compute,
        ) as compute:
            result = finalize_day(
                replace(options, verify_full_recompute=True)
            )

        self.assertEqual(result.parity["status"], "passed")
        self.assertEqual(compute.call_count, 18)
        self.assertEqual(
            result.metrics["parity_response_recomputes"], 18
        )

    def test_stale_final_precomputed_starter_runs_raw_recompute(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        player_index = cache.read(GAME_DATE, "player-index").payload
        player_index["precomputed_responses"] = {
            "FINAL:20260723-NC-LG:NC:NC-H1": {
                "player_id": "NC-H1",
                "opponent_starter_id": "OLD",
                "pitch_avg": 0.999,
                "velocity_avg": 0.999,
                "pitch_opportunities": 1,
                "velocity_opportunities": 1,
            }
        }
        cache.write(GAME_DATE, "player-index", player_index)
        real_compute = orchestrator_module.compute_player_response

        with patch.object(
            orchestrator_module,
            "compute_player_response",
            wraps=real_compute,
        ) as compute:
            result = finalize_day(
                self._options(
                    expected_path=expected_path,
                    final_path=final_path,
                )
            )

        self.assertGreater(compute.call_count, 0)
        packet = json.loads(
            (result.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotEqual(
            packet["hitter_responses"][
                "20260723-NC-LG:away:NC-H1"
            ]["pitch_avg"],
            0.999,
        )

    def test_stale_final_precomputed_exclusion_runs_raw_recompute(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        player_index = cache.read(GAME_DATE, "player-index").payload
        player_index["precomputed_response_exclusions"] = {
            "FINAL:20260723-NC-LG:NC:NC-H1": {
                "player_id": "NC-H1",
                "opponent_starter_id": "OLD",
                "reason": "stale",
            }
        }
        cache.write(GAME_DATE, "player-index", player_index)
        real_compute = orchestrator_module.compute_player_response

        with patch.object(
            orchestrator_module,
            "compute_player_response",
            wraps=real_compute,
        ) as compute:
            result = finalize_day(
                self._options(
                    expected_path=expected_path,
                    final_path=final_path,
                )
            )

        self.assertGreater(compute.call_count, 0)
        packet = json.loads(
            (result.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertIn(
            "20260723-NC-LG:away:NC-H1",
            packet["hitter_responses"],
        )

    def test_response_cache_metrics_count_only_actual_reads(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        player_index = cache.read(GAME_DATE, "player-index").payload
        player_index["precomputed_responses"] = {}
        player_index["precomputed_response_exclusions"] = {}
        player_index["approved_response_exclusions"] = {}
        for side, team_id, starter_id in (
            ("away_lineup", "NC", "LG-SP"),
            ("home_lineup", "LG", "NC-SP"),
        ):
            excluded = game[side][-1]
            key = (
                f"FINAL:{game['game_id']}:{team_id}:"
                f"{excluded['player_id']}"
            )
            player_index["approved_response_exclusions"][key] = {
                "player_id": excluded["player_id"],
                "opponent_starter_id": starter_id,
                "reason": "approved",
            }
        cache.write(GAME_DATE, "player-index", player_index)

        options = self._options(
            expected_path=expected_path,
            final_path=final_path,
        )
        finalize_day(options)
        result = finalize_day(options)

        self.assertEqual(result.metrics["cache"]["response_reads"], 16)
        self.assertEqual(result.metrics["cache"]["response_hits"], 16)
        self.assertEqual(result.metrics["cache"]["response_misses"], 0)

    def test_response_cache_metrics_survive_later_player_failure(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        options = self._options(
            expected_path=expected_path,
            final_path=final_path,
        )
        finalize_day(options)

        cache = PreparedCache(self.root / "cache" / "pregame")
        player_index = cache.read(GAME_DATE, "player-index").payload
        failing_id = game["home_lineup"][-1]["player_id"]
        player_index["visual_batters"][failing_id]["stuffStats"] = []
        player_index["visual_source_hashes"][failing_id] = (
            "sha256:" + "c" * 64
        )
        cache.write(GAME_DATE, "player-index", player_index)

        result = finalize_day(options)

        self.assertEqual(result.counts["blocked"], 1)
        self.assertEqual(result.metrics["cache"]["response_reads"], 18)
        self.assertEqual(result.metrics["cache"]["response_hits"], 17)
        self.assertEqual(result.metrics["cache"]["response_misses"], 1)

    def test_invalid_game_cannot_hide_at_or_after_first_pitch_capture(self):
        valid = self._game("20260723-NC-LG", "NC", "LG")
        invalid = self._game("20260723-HH-KIA", "HH", "KIA")
        expected_path, final_path = self._write_lineups([valid, invalid])
        payload = json.loads(final_path.read_text(encoding="utf-8"))
        payload["captured_at"] = FIRST_PITCH
        payload["games"][1]["home_lineup"][1]["slot"] = 1
        self._write_json(final_path, payload)
        self._write_prepared([valid, invalid])

        with self.assertRaisesRegex(
            ValueError, "strictly before every first pitch"
        ):
            finalize_day(
                self._options(
                    expected_path=expected_path, final_path=final_path
                )
            )

    def test_missing_bundle_source_blocks_only_its_game(self):
        valid = self._game("20260723-NC-LG", "NC", "LG")
        missing_market = self._game("20260723-HH-KIA", "HH", "KIA")
        expected_path, final_path = self._write_lineups(
            [valid, missing_market]
        )
        self._write_prepared([valid, missing_market])
        cache = PreparedCache(self.root / "cache" / "pregame")
        market = cache.read(GAME_DATE, "market").payload
        del market["games"]["20260723-HH-KIA"]
        cache.write(GAME_DATE, "market", market)
        issue = PipelineIssue(
            stage="market_delta",
            game_id="20260723-HH-KIA",
            reason="market_refresh_failed",
            retry="refresh_market",
            quality_impact="partial_market",
        )
        refresher = FixtureRefresher(
            {"market": RefreshResult((), (issue,))}
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertEqual(
            result.counts, {"completed": 1, "blocked": 1, "partial": 0}
        )
        self.assertEqual(result.games["20260723-NC-LG"]["status"], "completed")
        self.assertIn(
            "market_delta",
            {
                row["stage"]
                for row in result.games["20260723-HH-KIA"]["issues"]
            },
        )

    def test_symlinked_lineup_input_is_rejected_as_unsafe(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        alias = self.root / "final-alias.json"
        alias.symlink_to(final_path)
        self._write_prepared([game])

        with self.assertRaisesRegex(
            ValueError, "final lineup must be a real file"
        ):
            finalize_day(
                self._options(expected_path=expected_path, final_path=alias)
            )

    def test_declared_non_final_phase_is_slate_wide_contract_failure(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        payload = json.loads(final_path.read_text(encoding="utf-8"))
        payload["phase"] = "EXPECTED"
        self._write_json(final_path, payload)
        self._write_prepared([game])

        with self.assertRaisesRegex(ValueError, "phase must be FINAL"):
            finalize_day(
                self._options(
                    expected_path=expected_path, final_path=final_path
                )
            )

    def test_post_pitch_prepared_source_is_slate_wide_contract_failure(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        source_index = cache.read(GAME_DATE, "source-index").payload
        source_index["records"] = [
            {
                "source_kind": "visual_batter",
                "path": "cache/visual.json",
                "observed_at": FIRST_PITCH,
                "statistics_through": "2026-07-22",
                "content_hash": "sha256:" + "c" * 64,
                "freshness_status": "fresh",
            }
        ]
        cache.write(GAME_DATE, "source-index", source_index)

        with self.assertRaisesRegex(
            ValueError, "source timestamp must be strictly before"
        ):
            finalize_day(
                self._options(
                    expected_path=expected_path, final_path=final_path
                )
            )

    def test_naver_refresh_repairs_missing_starter_and_persists_source(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        starter_index = cache.read(GAME_DATE, "starter-index").payload
        repaired = starter_index["profiles"].pop("LG-SP")
        cache.write(GAME_DATE, "starter-index", starter_index)
        record = self._source_record(
            "naver-refresh.json",
            "naver",
            {"starter_profiles": {"LG-SP": repaired}},
        )
        refresher = FixtureRefresher(
            {"naver": RefreshResult((record,), ())}
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertEqual(result.counts["completed"], 1)
        self.assertEqual(refresher.calls[0][0], "naver")
        persisted = cache.read(GAME_DATE, "starter-index").payload
        self.assertIn("LG-SP", persisted["profiles"])
        selected = cache.read(GAME_DATE, "source-index").payload["records"]
        self.assertIn(record.content_hash, {row["content_hash"] for row in selected})

    def test_naver_refresh_repairs_from_cached_preview_envelope(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        starter_index = cache.read(GAME_DATE, "starter-index").payload
        starter_index["profiles"].pop("LG-SP")
        cache.write(GAME_DATE, "starter-index", starter_index)
        record = self._source_record(
            "naver-preview.json",
            "naver",
            {
                "payload": {
                    "result": {
                        "previewData": {
                            "homeStarter": {
                                "playerInfo": {
                                    "pCode": "LG-SP",
                                    "name": "LG Starter",
                                },
                                "currentSeasonStats": {
                                    "inn": "30.0",
                                    "bb": 8,
                                    "hp": 1,
                                    "hit": 24,
                                    "gameCount": 6,
                                    "hr": 3,
                                    "kk": 31,
                                    "r": 10,
                                    "gday": "2026-07-22",
                                },
                                "currentPitKindStats": [
                                    {
                                        "type": "FORK",
                                        "pit_rt": 40,
                                        "speed": 142,
                                    },
                                    {
                                        "type": "FAST",
                                        "pit_rt": 30,
                                        "speed": 151,
                                    },
                                    {
                                        "type": "CURV",
                                        "pit_rt": 20,
                                        "speed": 127,
                                    },
                                    {
                                        "type": "CHUP",
                                        "pit_rt": 10,
                                        "speed": 136,
                                    },
                                ],
                            }
                        }
                    }
                },
                "normalized": [{"game_id": game["game_id"]}],
            },
        )
        refresher = FixtureRefresher(
            {"naver": RefreshResult((record,), ())}
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertEqual(result.counts["completed"], 1)
        repaired = cache.read(GAME_DATE, "starter-index").payload[
            "profiles"
        ]["LG-SP"]
        self.assertEqual(len(repaired["full_pitch_mix"]), 4)
        self.assertEqual(len(repaired["top3_velocity_mix"]), 3)
        self.assertEqual(
            [row["usage"] for row in repaired["top3_velocity_mix"]],
            [0.4, 0.3, 0.2],
        )
        packet = json.loads(
            (result.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        packet_mix = packet["starter_pitch_mixes"]["LG-SP"]
        self.assertEqual(len(packet_mix["full_pitch_mix"]), 4)
        self.assertEqual(len(packet_mix["top3_velocity_mix"]), 3)

    def test_naver_refresh_repairs_starter_from_all_cache_hits(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        prepared_cache = PreparedCache(self.root / "cache" / "pregame")
        starter_index = prepared_cache.read(
            GAME_DATE, "starter-index"
        ).payload
        starter_index["profiles"].pop("LG-SP")
        prepared_cache.write(GAME_DATE, "starter-index", starter_index)

        source_cache = SourceSnapshotCache(
            self.root / "cache" / "model-v2-sources",
            clock=lambda: datetime.fromisoformat(
                "2026-07-23T16:00:00+09:00"
            ),
        )
        source_cache.store(
            source="naver",
            game_date=GAME_DATE,
            game_id="_daily",
            kind="schedule",
            endpoint="https://api-gw.sports.naver.com/schedule/games",
            params={},
            payload={"result": {}},
            http_metadata={},
            normalized=(
                {
                    "game_id": game["game_id"],
                    "source_game_id": "fixture-game-20260723-nc-lg",
                    "game_date": GAME_DATE.isoformat(),
                    "away_team_id": "NC",
                    "home_team_id": "LG",
                    "venue": "JAMSIL",
                    "first_pitch": FIRST_PITCH,
                    "official_status": "scheduled",
                },
            ),
        )
        source_cache.store(
            source="naver",
            game_date=GAME_DATE,
            game_id=game["game_id"],
            kind="lineup",
            endpoint="https://api-gw.sports.naver.com/game/lineup",
            params={},
            payload={"result": {"lineUpData": None}},
            http_metadata={},
            normalized=(),
        )
        source_cache.store(
            source="naver",
            game_date=GAME_DATE,
            game_id=game["game_id"],
            kind="preview",
            endpoint="https://api-gw.sports.naver.com/game/preview",
            params={},
            payload={
                "result": {
                    "previewData": {
                        "homeStarter": {
                            "playerInfo": {
                                "pCode": "LG-SP",
                                "name": "LG Starter",
                            },
                            "currentSeasonStats": {
                                "inn": "30.0",
                                "bb": 8,
                                "hp": 1,
                                "hit": 24,
                                "gameCount": 6,
                                "hr": 3,
                                "kk": 31,
                                "r": 10,
                                "gday": "2026-07-22",
                            },
                            "currentPitKindStats": [
                                {
                                    "type": "FORK",
                                    "pit_rt": 100,
                                    "speed": 142,
                                }
                            ],
                        }
                    }
                }
            },
            http_metadata={},
            normalized=({"game_id": game["game_id"]},),
        )

        class NoNetworkClient:
            def __init__(self):
                self.calls = 0

            def get_json(self, *_args, **_kwargs):
                self.calls += 1
                raise AssertionError("warm Naver refresh must not refetch")

        client = NoNetworkClient()
        refresher = DefaultTargetedRefresher(
            self.root,
            GAME_DATE,
            naver_adapter=NaverSourceAdapter(source_cache, client),
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertEqual(client.calls, 0)
        self.assertEqual(result.games[game["game_id"]]["status"], "completed")
        repaired = prepared_cache.read(
            GAME_DATE, "starter-index"
        ).payload["profiles"]["LG-SP"]
        self.assertEqual(repaired["pitch_mix"][0]["pitch_type"], "forkball")

    def test_market_refresh_repairs_missing_threshold_and_persists_source(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        market = cache.read(GAME_DATE, "market").payload
        threshold = market["games"].pop(game["game_id"])
        cache.write(GAME_DATE, "market", market)
        record = self._source_record(
            "market-refresh.json",
            "market",
            {"games": {game["game_id"]: threshold}},
        )
        refresher = FixtureRefresher(
            {"market": RefreshResult((record,), ())}
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertEqual(result.counts["completed"], 1)
        self.assertEqual(refresher.calls[0][0], "market")
        persisted = cache.read(GAME_DATE, "market").payload
        self.assertEqual(persisted["games"][game["game_id"]], threshold)

    def test_market_refresh_maps_team_pair_snapshot_to_canonical_game(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        market = cache.read(GAME_DATE, "market").payload
        market["games"].pop(game["game_id"])
        cache.write(GAME_DATE, "market", market)
        record = self._source_record(
            "market-team-pair.json",
            "market",
            {
                "metadata": {"fetched_at": CAPTURED_AT},
                "games": {
                    "LG:NC": {
                        "home": "LG",
                        "away": "NC",
                        "betman": {
                            "full_game_total": {"line": 8.5},
                            "first5_total": {"line": 4.5},
                        },
                        "oddsportal": {
                            "moneyline": {"favorite": "home"},
                            "asian_handicap_1_5": {
                                "-1.5": {"line": -1.5}
                            }
                        },
                    }
                },
            },
        )
        refresher = FixtureRefresher(
            {"market": RefreshResult((record,), ())}
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertEqual(result.counts["completed"], 1)
        threshold = cache.read(GAME_DATE, "market").payload["games"][
            game["game_id"]
        ]
        self.assertEqual(threshold["full_game_total"], 8.5)
        self.assertEqual(
            threshold["full_game_handicap"],
            {"team_id": "LG", "line": -1.5},
        )
        self.assertEqual(threshold["side"], {"team_id": "LG"})
        self.assertEqual(
            cache.read(GAME_DATE, "market").payload["authority"][
                game["game_id"]
            ]["fields"]["side"]["source_kind"],
            "oddsportal",
        )

    def test_market_refresh_canonicalizes_korean_team_alias_pairs(self):
        games = (
            self._game("20260723-HH-KIA", "HH", "KIA"),
            self._game("20260723-OB-KT", "OB", "KT"),
            self._game("20260723-SS-WO", "SS", "WO"),
            self._game("20260723-SSG-LT", "SSG", "LT"),
        )
        expected_path, final_path = self._write_lineups(games)
        self._write_prepared(games)
        cache = PreparedCache(self.root / "cache" / "pregame")
        market = cache.read(GAME_DATE, "market").payload
        market["games"] = {}
        cache.write(GAME_DATE, "market", market)
        market_pairs = (
            ("KIA:한화", "KIA", "한화"),
            ("KT:두산", "KT", "두산"),
            ("키움:삼성", "키움", "삼성"),
            ("롯데:SSG", "롯데", "SSG"),
        )
        record = self._source_record(
            "market-korean-aliases.json",
            "market",
            {
                "metadata": {"fetched_at": CAPTURED_AT},
                "games": {
                    key: {
                        "home": home,
                        "away": away,
                        "betman": {
                            "full_game_total": {"line": 8.5},
                            "first5_total": {"line": 4.5},
                        },
                        "oddsportal": {
                            "moneyline": {"favorite": "home"},
                            "asian_handicap_1_5": {
                                "-1.5": {"line": -1.5}
                            }
                        },
                    }
                    for key, home, away in market_pairs
                },
            },
        )
        refresher = FixtureRefresher(
            {"market": RefreshResult((record,), ())}
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertEqual(result.counts["completed"], 4)
        persisted = cache.read(GAME_DATE, "market").payload["games"]
        for game in games:
            with self.subTest(game_id=game["game_id"]):
                self.assertEqual(
                    persisted[game["game_id"]]["full_game_handicap"][
                        "team_id"
                    ],
                    game["home"],
                )

    def test_refresh_issue_is_attached_to_game_and_packet_limitations(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        market = cache.read(GAME_DATE, "market").payload
        del market["games"][game["game_id"]]
        cache.write(GAME_DATE, "market", market)
        issue = PipelineIssue(
            stage="market_delta",
            reason="market_refresh_failed",
            retry="refresh_market",
            quality_impact="partial_market",
        )
        refresher = FixtureRefresher(
            {"market": RefreshResult((), (issue,))}
        )

        result = finalize_day(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=refresher,
            )
        )

        self.assertIn(
            "market_delta",
            {row["stage"] for row in result.games[game["game_id"]]["issues"]},
        )
        self.assertIn(
            "market_refresh_failed",
            {
                row["reason"]
                for row in result.games[game["game_id"]]["issues"]
            },
        )
        packet = json.loads(
            (result.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertIn(
            "market_refresh_failed",
            {row["reason"] for row in packet["data_limitations"]},
        )

    def test_malformed_batter_response_blocks_only_its_game(self):
        valid = self._game("20260723-NC-LG", "NC", "LG")
        malformed = self._game("20260723-HH-KIA", "HH", "KIA")
        expected_path, final_path = self._write_lineups([valid, malformed])
        self._write_prepared([valid, malformed])
        cache = PreparedCache(self.root / "cache" / "pregame")
        players = cache.read(GAME_DATE, "player-index").payload
        players["visual_batters"]["HH-H1"]["stuffStats"][0]["avg"] = "bad"
        cache.write(GAME_DATE, "player-index", players)

        result = finalize_day(
            self._options(expected_path=expected_path, final_path=final_path)
        )

        self.assertEqual(
            result.counts, {"completed": 1, "blocked": 1, "partial": 0}
        )
        self.assertEqual(result.games[valid["game_id"]]["status"], "completed")
        self.assertEqual(
            result.games[malformed["game_id"]]["issues"][-1]["stage"],
            "calculate_responses",
        )

    def test_corrupt_response_cache_blocks_only_its_game(self):
        valid = self._game("20260723-NC-LG", "NC", "LG")
        corrupt = self._game("20260723-HH-KIA", "HH", "KIA")
        expected_path, final_path = self._write_lineups([valid, corrupt])
        self._write_prepared([valid, corrupt])
        options = self._options(
            expected_path=expected_path, final_path=final_path
        )
        finalize_day(options)
        response_root = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "prepared"
            / "responses"
        )
        for path in response_root.glob("*.json"):
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload["response"]["player_id"] == "HH-H1":
                payload["schema_version"] = "player-response.corrupt"
                self._write_json(path, payload)
                break

        result = finalize_day(options)

        self.assertEqual(result.games[valid["game_id"]]["status"], "completed")
        self.assertEqual(result.games[corrupt["game_id"]]["status"], "blocked")
        self.assertIn(
            "schema mismatch",
            result.games[corrupt["game_id"]]["issues"][-1]["reason"],
        )

    def test_cached_reprice_failure_blocks_only_unsupported_market_game(self):
        valid = self._game("20260723-NC-LG", "NC", "LG")
        unsupported = self._game("20260723-HH-KIA", "HH", "KIA")
        expected_path, final_path = self._write_lineups([valid, unsupported])
        self._write_prepared([valid, unsupported])
        options = self._options(
            expected_path=expected_path, final_path=final_path
        )
        finalize_day(options)
        self._write_parity_dates(5)
        cache = PreparedCache(self.root / "cache" / "pregame")
        market = cache.read(GAME_DATE, "market").payload
        market["games"][unsupported["game_id"]]["full_game_handicap"][
            "line"
        ] = -2.5
        cache.write(GAME_DATE, "market", market)
        options = replace(
            options,
            targeted_refresher=FixtureRefresher(
                {"market": RefreshResult((), ())}
            ),
        )

        result = finalize_day(options)

        self.assertEqual(result.metrics["v2_baseball_recomputes"], 0)
        self.assertEqual(result.games[valid["game_id"]]["status"], "completed")
        self.assertEqual(
            result.games[unsupported["game_id"]]["status"], "blocked"
        )
        self.assertEqual(result.v2_counts["projected"], 1)
        self.assertEqual(result.v2_counts["blocked"], 0)

    def test_null_and_empty_final_starters_use_fallback_and_remain_delta(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        payload = json.loads(final_path.read_text(encoding="utf-8"))
        payload["games"][0]["away_starter"] = None
        payload["games"][0]["home_starter"] = {}
        self._write_json(final_path, payload)

        result = finalize_day(
            self._options(expected_path=expected_path, final_path=final_path)
        )

        self.assertEqual(result.counts["completed"], 1)
        self.assertTrue(
            result.metrics["lineup_deltas"][game["game_id"]][
                "starter_changed"
            ]
        )

    def test_cold_budget_must_be_positive_and_at_most_five_minutes(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        baseline = self._options(
            expected_path=expected_path, final_path=final_path
        )
        for invalid in (0, -1, 300.0001):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                ValueError, "max_cold_seconds"
            ):
                finalize_day(replace(baseline, max_cold_seconds=invalid))

    def test_cached_baseball_reuse_with_v1_revalidates_comparison_and_citation(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        baseline = self._options(
            expected_path=expected_path, final_path=final_path
        )
        first = finalize_day(baseline)
        packet = json.loads(
            (first.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        v1_root = self.root / "v1"
        v1_root.mkdir()
        self._write_v1(
            v1_root,
            game_id=game["game_id"],
            frozen_input_hash=packet["frozen_input_hash"],
            home_team="LG",
        )
        self._write_parity_dates(5)

        result = finalize_day(replace(baseline, v1_root=v1_root))

        self.assertEqual(result.status, "complete")
        self.assertEqual(result.metrics["v2_baseball_recomputes"], 0)
        artifact = json.loads(
            (
                result.staging_root
                / "v2-output"
                / GAME_DATE.isoformat()
                / f"{game['game_id']}.json"
            ).read_text(encoding="utf-8")
        )
        self.assertTrue(
            artifact["comparison"]["authority"]["production_available"]
        )
        cited = json.loads(
            (v1_root / f"{game['game_id']}.json").read_text(encoding="utf-8")
        )["narrative"]["source_hash"]
        final_packet = json.loads(
            (result.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(cited, final_packet["frozen_input_hash"])
        self.assertEqual(cited, packet["frozen_input_hash"])

    def test_missing_bullpen_date_is_partial_and_does_not_advance_parity(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        bullpens = cache.read(GAME_DATE, "bullpen-index").payload
        exact = bullpens["teams"]["NC"]["relievers"][0]
        exact["recent_appearances"] = [
            {"game_date": "2026-07-19", "pitches": 11, "runs": 0}
        ]
        missing = bullpens["teams"]["LG"]["relievers"][0]
        missing["recent_appearances"][0].pop("game_date")
        cache.write(GAME_DATE, "bullpen-index", bullpens)

        result = finalize_day(
            self._options(expected_path=expected_path, final_path=final_path)
        )
        packet = json.loads(
            (result.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )

        self.assertEqual(
            packet["bullpen"]["NC"]["relievers"][0][
                "recent_appearances"
            ][0]["game_date"],
            "2026-07-19",
        )
        self.assertNotIn(
            "game_date",
            packet["bullpen"]["LG"]["relievers"][0][
                "recent_appearances"
            ][0],
        )
        self.assertIn(
            "bullpen appearance date unavailable",
            {row["reason"] for row in packet["data_limitations"]},
        )
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.games[game["game_id"]]["status"], "partial")
        parity_state = json.loads(
            (
                self.root
                / "cache"
                / "pregame"
                / "shared"
                / "parity-state.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(parity_state["passed_final_dates"], [])

    def test_stale_v2_cache_entry_recomputes_only_affected_game(self):
        games = [
            self._game("20260723-NC-LG", "NC", "LG"),
            self._game("20260723-HH-KIA", "HH", "KIA"),
        ]
        expected_path, final_path = self._write_lineups(games)
        self._write_prepared(games)
        options = self._options(
            expected_path=expected_path, final_path=final_path
        )
        first = finalize_day(options)
        self._write_parity_dates(5)
        target_id = games[0]["game_id"]
        target_artifact = json.loads(
            (
                first.staging_root
                / "v2-output"
                / GAME_DATE.isoformat()
                / f"{target_id}.json"
            ).read_text(encoding="utf-8")
        )
        cache_path = (
            self.root
            / "cache"
            / "pregame"
            / "shared"
            / "v2"
            / (
                orchestrator_module._v2_cache_record_key(
                    target_id,
                    target_artifact["baseball_input_hash"],
                )
                .removeprefix("sha256:")
                + ".json"
            )
        )

        for defect in ("wrong_game", "wrong_input_hash", "wrong_baseball_hash"):
            with self.subTest(defect=defect):
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if defect == "wrong_game":
                    cached["game_id"] = games[1]["game_id"]
                elif defect == "wrong_input_hash":
                    cached["baseball_input_hash"] = "sha256:" + "0" * 64
                else:
                    cached["baseball_hash"] = "sha256:" + "1" * 64
                cached["artifact_hash"] = (
                    orchestrator_module.canonical_json_hash(
                        {
                            key: value
                            for key, value in cached.items()
                            if key != "artifact_hash"
                        }
                    )
                )
                self._write_json(cache_path, cached)

                result = finalize_day(options)

                self.assertEqual(result.counts["completed"], 2)
                self.assertEqual(
                    result.metrics["cache"]["v2_artifact_hits"], 1
                )
                self.assertEqual(
                    result.metrics["cache"]["v2_artifact_misses"], 1
                )
                self.assertEqual(
                    result.metrics["v2_baseball_recomputes"], 1
                )

    def test_corrupt_v2_cache_index_is_treated_as_all_game_misses(self):
        games = [
            self._game("20260723-NC-LG", "NC", "LG"),
            self._game("20260723-HH-KIA", "HH", "KIA"),
        ]
        expected_path, final_path = self._write_lineups(games)
        self._write_prepared(games)
        options = self._options(
            expected_path=expected_path, final_path=final_path
        )
        finalize_day(options)
        self._write_parity_dates(5)
        index_path = (
            self.root
            / "cache"
            / "pregame"
            / "shared"
            / "v2"
            / "index.json"
        )
        index_path.write_text('{"broken":', encoding="utf-8")

        result = finalize_day(options)

        self.assertEqual(result.counts["completed"], 2)
        self.assertEqual(result.metrics["cache"]["v2_artifact_hits"], 0)
        self.assertEqual(result.metrics["cache"]["v2_artifact_misses"], 2)
        self.assertEqual(result.metrics["v2_baseball_recomputes"], 2)

    def test_parity_failure_retains_staging_and_prevents_final_eligibility(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        self._write_parity_dates(5)

        with patch.object(
            orchestrator_module,
            "compare_incremental_full",
            side_effect=ValueError("forced parity mismatch"),
        ):
            result = finalize_day(
                replace(
                    self._options(
                        expected_path=expected_path, final_path=final_path
                    ),
                    verify_full_recompute=True,
                )
            )

        self.assertEqual(result.status, "parity_failure")
        self.assertEqual(result.parity["status"], "failed")
        self.assertTrue(result.staging_root.is_dir())
        self.assertTrue((result.staging_root / "pipeline-run.json").is_file())
        state = json.loads(
            (
                self.root
                / "cache"
                / "pregame"
                / "shared"
                / "parity-state.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(state["passed_final_dates"], [])

    def test_bundle_preserves_selected_source_metadata_and_staging_checksum(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        records = (
            self._source_record(
                "statiz-selected.json",
                "statiz",
                {"player_profiles": {}},
            ),
            self._source_record(
                "visual-selected.json",
                "visual_batter",
                {"visual_batters": {}},
            ),
            self._source_record(
                "context-selected.json",
                "park_weather",
                {"contexts": {}},
            ),
            self._source_record(
                "market-selected.json",
                "market",
                {"games": {}},
            ),
        )
        records = tuple(
            replace(
                record,
                statistics_through=(
                    date(2026, 7, 20)
                    if record.source_kind == "statiz"
                    else None
                ),
            )
            for record in records
        )
        cache = PreparedCache(self.root / "cache" / "pregame")
        source_index = cache.read(GAME_DATE, "source-index").payload
        source_index["records"] = [
            orchestrator_module._source_record_dict(record)
            for record in records
        ]
        cache.write(GAME_DATE, "source-index", source_index)
        freeze_at = datetime.fromisoformat(
            "2026-07-23T17:15:00+09:00"
        )

        result = finalize_day(
            replace(
                self._options(
                    expected_path=expected_path, final_path=final_path
                ),
                clock=lambda: freeze_at,
            )
        )

        bundle_root = result.staging_root / "v2-input"
        manifest = json.loads(
            (bundle_root / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["generated_at"], freeze_at.isoformat())
        self.assertTrue(
            all("/" not in row["path"] for row in manifest["sources"])
        )
        baseball = json.loads(
            (bundle_root / "baseball-evidence.json").read_text(
                encoding="utf-8"
            )
        )
        selected = baseball["source_provenance"]["selected_sources"]
        statiz = next(
            row for row in selected if row["source_kind"] == "statiz"
        )
        self.assertEqual(statiz["path"], str(records[0].path))
        self.assertEqual(statiz["observed_at"], records[0].observed_at.isoformat())
        self.assertEqual(statiz["statistics_through"], "2026-07-20")
        self.assertEqual(statiz["content_hash"], records[0].content_hash)
        declared = {
            name: digest
            for digest, name in (
                line.split("  ", 1)
                for line in (
                    bundle_root / "SHA256SUMS"
                ).read_text(encoding="ascii").splitlines()
            )
        }
        actual = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in bundle_root.iterdir()
            if path.is_file() and path.name != "SHA256SUMS"
        }
        self.assertEqual(declared, actual)

    def test_preassembly_deadline_overrun_blocks_without_freezing(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        ticks = iter((0.0, 301.0))
        options = replace(
            self._options(
                expected_path=expected_path, final_path=final_path
            ),
            monotonic_clock=lambda: next(ticks),
        )

        with patch.object(
            orchestrator_module, "build_frozen_bundle"
        ) as build:
            result = finalize_day(options)

        build.assert_not_called()
        self.assertNotEqual(
            result.games[game["game_id"]]["status"], "completed"
        )
        self.assertIn(
            "cold_path_deadline_exceeded",
            {row["reason"] for row in result.metrics["limitations"]},
        )

    def test_market_refresh_deadline_stops_before_downstream_work(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        cache = PreparedCache(self.root / "cache" / "pregame")
        market = cache.read(GAME_DATE, "market").payload
        market["games"].pop(game["game_id"])
        cache.write(GAME_DATE, "market", market)
        now = [0.0]

        class CrossingMarketRefresher:
            def refresh(self, **_kwargs):
                now[0] = 301.0
                return RefreshResult((), ())

        options = replace(
            self._options(
                expected_path=expected_path,
                final_path=final_path,
                targeted_refresher=CrossingMarketRefresher(),
            ),
            monotonic_clock=lambda: now[0],
        )
        real_calculate = orchestrator_module._calculate_responses
        with patch.object(
            orchestrator_module,
            "_calculate_responses",
            wraps=real_calculate,
        ) as calculate:
            result = finalize_day(options)

        calculate.assert_not_called()
        self.assertEqual(result.status, "partial")
        self.assertEqual(
            result.games[game["game_id"]]["status"], "partial"
        )
        self.assertIn(
            "cold_path_deadline_exceeded",
            {row["reason"] for row in result.metrics["limitations"]},
        )

    def test_bundle_construction_crossing_deadline_skips_v2(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        now = [0.0]
        options = replace(
            self._options(
                expected_path=expected_path, final_path=final_path
            ),
            monotonic_clock=lambda: now[0],
        )
        real_build = orchestrator_module.build_frozen_bundle

        def crossing_build(*args, **kwargs):
            bundle = real_build(*args, **kwargs)
            now[0] = 301.0
            return bundle

        with (
            patch.object(
                orchestrator_module,
                "build_frozen_bundle",
                side_effect=crossing_build,
            ),
            patch.object(
                orchestrator_module,
                "_project_or_reprice",
                wraps=orchestrator_module._project_or_reprice,
            ) as project,
        ):
            result = finalize_day(options)

        project.assert_not_called()
        self.assertEqual(result.status, "partial")
        self.assertEqual(
            result.games[game["game_id"]]["status"], "partial"
        )

    def test_v2_projection_crossing_deadline_returns_partial(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        now = [0.0]
        options = replace(
            self._options(
                expected_path=expected_path, final_path=final_path
            ),
            monotonic_clock=lambda: now[0],
        )
        real_project = orchestrator_module._project_or_reprice

        def crossing_project(*args, **kwargs):
            result = real_project(*args, **kwargs)
            now[0] = 301.0
            return result

        with patch.object(
            orchestrator_module,
            "_project_or_reprice",
            side_effect=crossing_project,
        ):
            result = finalize_day(options)

        self.assertEqual(result.status, "partial")
        self.assertEqual(
            result.games[game["game_id"]]["status"], "partial"
        )
        self.assertIn(
            "cold_path_deadline_exceeded",
            {row["reason"] for row in result.metrics["limitations"]},
        )

    def test_parity_crossing_deadline_returns_partial(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        now = [0.0]
        options = replace(
            self._options(
                expected_path=expected_path, final_path=final_path
            ),
            monotonic_clock=lambda: now[0],
        )
        real_compare = orchestrator_module.compare_incremental_full

        def crossing_compare(*args, **kwargs):
            real_compare(*args, **kwargs)
            now[0] = 301.0

        with patch.object(
            orchestrator_module,
            "compare_incremental_full",
            side_effect=crossing_compare,
        ):
            result = finalize_day(options)

        self.assertEqual(result.status, "partial")
        self.assertEqual(
            result.games[game["game_id"]]["status"], "partial"
        )
        self.assertIn(
            "cold_path_deadline_exceeded",
            {row["reason"] for row in result.metrics["limitations"]},
        )

    def test_v1_input_required_crossing_final_deadline_invalidates_parity(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        now = [0.0]
        options = replace(
            self._options(
                expected_path=expected_path, final_path=final_path
            ),
            monotonic_clock=lambda: now[0],
        )
        real_v1_status = orchestrator_module._v1_status

        def crossing_v1_status(*args, **kwargs):
            status = real_v1_status(*args, **kwargs)
            self.assertEqual(status, "v1_input_required")
            now[0] = 301.0
            return status

        with patch.object(
            orchestrator_module,
            "_v1_status",
            side_effect=crossing_v1_status,
        ):
            result = finalize_day(options)

        packet = json.loads(
            (result.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        parity_state = json.loads(
            (
                self.root
                / "cache"
                / "pregame"
                / "shared"
                / "parity-state.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(result.status, "partial")
        self.assertEqual(
            result.games[game["game_id"]]["status"], "partial"
        )
        self.assertEqual(result.parity["status"], "incomplete")
        self.assertEqual(result.metrics["parity"]["status"], "incomplete")
        self.assertEqual(packet["parity"]["status"], "incomplete")
        self.assertIn(
            "cold_path_deadline_exceeded",
            {row["reason"] for row in result.metrics["limitations"]},
        )
        self.assertEqual(parity_state["passed_final_dates"], [])

    def test_corrupted_duplicate_parity_dates_are_rejected(self):
        game = self._game("20260723-NC-LG", "NC", "LG")
        expected_path, final_path = self._write_lineups([game])
        self._write_prepared([game])
        self._write_json(
            self.root
            / "cache"
            / "pregame"
            / "shared"
            / "parity-state.json",
            {
                "schema_version": "pregame-parity-state.v1",
                "passed_final_dates": ["2026-07-20", "2026-07-20"],
            },
        )

        with self.assertRaisesRegex(ValueError, "duplicate"):
            finalize_day(
                self._options(
                    expected_path=expected_path, final_path=final_path
                )
            )

    def _options(
        self,
        *,
        expected_path,
        final_path,
        targeted_refresher=None,
        v1_root=None,
    ):
        return PipelineOptions(
            repository_root=self.root,
            game_date=GAME_DATE,
            lineup_path=final_path,
            expected_lineup_path=expected_path,
            v1_root=v1_root,
            fitted_path=self.fitted_path,
            config_path=self.config_path,
            verify_full_recompute=False,
            targeted_refresher=targeted_refresher,
            clock=lambda: datetime.fromisoformat(
                "2026-07-23T17:15:00+09:00"
            ),
            monotonic_clock=time.perf_counter,
        )

    def _write_source_documents(self, games):
        components = self._components(games)
        source_root = (
            self.root
            / "data"
            / "pregame"
            / GAME_DATE.isoformat()
            / "sources"
        )
        documents = (
            (
                "statiz.json",
                "statiz_batters",
                {
                    "player_profiles": components["player_profiles"],
                    "starter_profiles": components["starter_profiles"],
                },
            ),
            (
                "visual.json",
                "visual_batter",
                {"visual_batters": components["visual_batters"]},
            ),
            (
                "cycles.json",
                "batting_cycle",
                {"batting_cycles": components["cycles"]},
            ),
            (
                "bullpen.json",
                "bullpen",
                {"bullpen_profiles": components["bullpen_profiles"]},
            ),
            (
                "market-lines.json",
                "market",
                {
                    "games": components["thresholds"],
                    "market_authority": components["market_authority"],
                },
            ),
            (
                "weather.json",
                "park_weather",
                {"contexts": components["contexts"]},
            ),
        )
        for filename, source_kind, values in documents:
            self._write_json(
                source_root / filename,
                {
                    "schema_version": f"fixture-{source_kind}.v1",
                    "source_kind": source_kind,
                    "observed_at": "2026-07-23T12:00:00+09:00",
                    "statistics_through": "2026-07-22",
                    **values,
                },
            )

    def _write_lineups(self, games):
        expected = self.root / "expected-lineups.json"
        final = self.root / "final-lineups.json"
        self._write_json(
            expected,
            {
                "game_date": GAME_DATE.isoformat(),
                "captured_at": "2026-07-23T12:00:00+09:00",
                "games": games,
            },
        )
        self._write_json(
            final,
            {
                "game_date": GAME_DATE.isoformat(),
                "captured_at": CAPTURED_AT,
                "games": games,
            },
        )
        return expected, final

    def _write_prepared(self, games, *, total=8.5):
        cache = PreparedCache(self.root / "cache" / "pregame")
        components = self._components(games, total=total)
        player_profiles = components["player_profiles"]
        visual_batters = components["visual_batters"]
        starter_profiles = components["starter_profiles"]
        starter_games = components["starter_games"]
        bullpen_profiles = components["bullpen_profiles"]
        cycles = components["cycles"]
        contexts = components["contexts"]
        thresholds = components["thresholds"]
        market_authority = components["market_authority"]
        source_records = []
        for source_kind in (
            "statiz",
            "batting_cycle",
            "bullpen",
            "visual_batter",
            "park_weather",
            "market",
        ):
            record = self._source_record(
                f"prepared-{source_kind}.json",
                source_kind,
                {},
            )
            if source_kind in {
                "visual_batter",
                "park_weather",
                "market",
            }:
                record = replace(record, statistics_through=None)
            source_records.append(
                orchestrator_module._source_record_dict(record)
            )

        payloads = {
            "source-index": {
                "schema_version": "pregame-source-index.v1",
                "records": source_records,
                "contexts": contexts,
                "batting_cycles": cycles,
            },
            "player-index": {
                "schema_version": "pregame-player-index.v1",
                "players": player_profiles,
                "visual_batters": visual_batters,
                "visual_source_hashes": {
                    player_id: "sha256:" + "b" * 64
                    for player_id in visual_batters
                },
            },
            "starter-index": {
                "schema_version": "pregame-starter-index.v1",
                "games": starter_games,
                "profiles": starter_profiles,
            },
            "bullpen-index": {
                "schema_version": "pregame-bullpen-index.v1",
                "teams": bullpen_profiles,
            },
            "market": {
                "schema_version": "pregame-market.v1",
                "games": thresholds,
                "authority": market_authority,
            },
            "expected-lineups": {
                "schema_version": "pregame-lineups.v1",
                "document": json.loads(
                    (self.root / "expected-lineups.json").read_text(
                        encoding="utf-8"
                    )
                ),
            },
            "expected-response": {
                "schema_version": "pregame-response-index.v1",
                "players": {},
                "games": {},
            },
            "timing": {
                "schema_version": "pregame-timing.v1",
                "prepared_at": "2026-07-23T12:05:00+09:00",
            },
        }
        for name, payload in payloads.items():
            cache.write(GAME_DATE, name, payload)

    def _source_record(self, filename, source_kind, payload):
        path = self.root / "refresh" / filename
        observed_at = "2026-07-23T16:00:00+09:00"
        self._write_json(
            path,
            {
                "schema_version": f"fixture-{source_kind}.v1",
                "source_kind": source_kind,
                "observed_at": observed_at,
                "statistics_through": "2026-07-22",
                **payload,
            },
        )
        content_hash = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        return SourceRecord(
            source_kind=source_kind,
            path=path,
            observed_at=datetime.fromisoformat(observed_at),
            statistics_through=date(2026, 7, 22),
            content_hash=content_hash,
            freshness_status="fresh",
        )

    def _write_parity_dates(self, count):
        first = GAME_DATE - timedelta(days=count)
        self._write_json(
            self.root
            / "cache"
            / "pregame"
            / "shared"
            / "parity-state.json",
            {
                "schema_version": "pregame-parity-state.v1",
                "passed_final_dates": [
                    (first + timedelta(days=offset)).isoformat()
                    for offset in range(count)
                ],
            },
        )

    def _write_v1(self, root, *, game_id, frozen_input_hash, home_team):
        path = root / f"{game_id}.json"
        write_valid_v1_fixture(
            root,
            game_id=game_id,
            frozen_input_hash=frozen_input_hash,
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload = json.loads(
            json.dumps(payload, ensure_ascii=False).replace('"DOO"', f'"{home_team}"')
        )
        self._write_json(path, payload)

    def _components(self, games, *, total=8.5):
        player_profiles = {}
        visual_batters = {}
        starter_profiles = {}
        starter_games = {}
        bullpen_profiles = {}
        cycles = {}
        contexts = {}
        thresholds = {}
        market_authority = {}
        for game in games:
            game_id = game["game_id"]
            starter_games[game_id] = {
                "away_starter": game["away_starter"],
                "home_starter": game["home_starter"],
            }
            contexts[game_id] = {
                "venue_id": "JAMSIL",
                "roof_state": "open",
                "first_pitch": FIRST_PITCH,
            }
            thresholds[game_id] = {
                "full_game_total": total,
                "first_five_total": 4.5,
                "full_game_handicap": {
                    "team_id": game["home"],
                    "line": -1.5,
                },
                "side": {"team_id": game["home"]},
            }
            market_authority[game_id] = self._market_authority()
            for team_id, starter in (
                (game["away"], game["away_starter"]),
                (game["home"], game["home_starter"]),
            ):
                for row in hitter_profiles(team_id=team_id)["players"]:
                    player_profiles[row["player_id"]] = row
                    visual_batters[row["player_id"]] = {
                        "player_id": row["player_id"],
                        "stuffStats": [
                            {"stuff": "forkball", "avg": 0.270, "total": 45},
                            {"stuff": "sweeper", "avg": 0.290, "total": 30},
                        ],
                        "velocityAvg": [
                            {"label": "135~150", "avg": 0.275, "abs": 60},
                            {"label": "150+", "avg": 0.300, "abs": 20},
                        ],
                    }
                profile = starter_profile(team_id)
                profile["starter_id"] = starter["player_id"]
                profile["player_id"] = starter["player_id"]
                profile["name"] = starter["name"]
                profile["handedness"] = starter["hand"]
                profile["pitch_mix"] = [
                    {
                        "pitch_type": "forkball",
                        "usage": 0.60,
                        "velocity_kph": 142.0,
                    },
                    {
                        "pitch_type": "sweeper",
                        "usage": 0.40,
                        "velocity_kph": 151.0,
                    },
                ]
                starter_profiles[starter["player_id"]] = profile
                bullpen = bullpen_profile(team_id)
                for reliever in bullpen["relievers"]:
                    reliever["recent_appearances"] = [
                        {
                            "game_date": f"2026-07-{22 - index:02d}",
                            "pitches": pitches,
                            "runs": reliever["recent_runs"][index],
                        }
                        for index, pitches in enumerate(
                            reliever["recent_pitches"]
                        )
                    ]
                bullpen_profiles[team_id] = bullpen
                cycles[team_id] = batting_cycle(team_id)
        return {
            "player_profiles": player_profiles,
            "visual_batters": visual_batters,
            "starter_profiles": starter_profiles,
            "starter_games": starter_games,
            "bullpen_profiles": bullpen_profiles,
            "cycles": cycles,
            "contexts": contexts,
            "thresholds": thresholds,
            "market_authority": market_authority,
        }

    @staticmethod
    def _market_authority():
        betman_hash = "sha256:" + "b" * 64
        oddsportal_hash = "sha256:" + "c" * 64
        fetched_at = "2026-07-23T16:00:00+09:00"
        return {
            "fetched_at": fetched_at,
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
                    "fetched_at": fetched_at,
                    "content_hash": betman_hash,
                },
                "oddsportal": {
                    "fetched_at": fetched_at,
                    "content_hash": oddsportal_hash,
                },
            },
        }

    @staticmethod
    def _game(game_id, away, home):
        def lineup(team_id):
            return [
                {
                    "slot": slot,
                    "player_id": f"{team_id}-H{slot}",
                    "name": f"{team_id} Hitter {slot}",
                    "position": "CF",
                }
                for slot in range(1, 10)
            ]

        return {
            "game_id": game_id,
            "away": away,
            "home": home,
            "away_starter": {
                "player_id": f"{away}-SP",
                "name": f"{away} Starter",
                "hand": "L",
            },
            "home_starter": {
                "player_id": f"{home}-SP",
                "name": f"{home} Starter",
                "hand": "R",
            },
            "away_lineup": lineup(away),
            "home_lineup": lineup(home),
            "scheduled_first_pitch": FIRST_PITCH,
            "venue": "JAMSIL",
        }

    @staticmethod
    def _write_json(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )


class OrchestratorContractTest(unittest.TestCase):
    def test_measured_stage_records_failure_and_elapsed_time(self):
        metrics = {}
        ticks = iter((10.0, 10.25))
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with measured_stage(metrics, "explode", clock=lambda: next(ticks)):
                raise RuntimeError("boom")
        self.assertEqual(metrics["stages"][0]["status"], "failed")
        self.assertEqual(metrics["stages"][0]["elapsed_seconds"], 0.25)

    def test_cold_budget_uses_at_most_two_attempts_and_does_not_extend(self):
        class Refresher:
            def __init__(self):
                self.calls = 0

            def refresh(self, **_kwargs):
                self.calls += 1
                return RefreshResult(
                    (),
                    (
                        PipelineIssue(
                            stage="visual_batter_delta",
                            reason="player_cache_miss",
                            retry="operator_source_session",
                            quality_impact="partial_visual_batter_player",
                        ),
                    ),
                )

        refresher = Refresher()
        result = refresh_with_budget(
            refresher,
            RefreshRequest("visual_batter", ("G1",), ("P1",)),
            deadline=10.0,
            clock=lambda: 9.0,
        )
        self.assertEqual(refresher.calls, 2)
        self.assertEqual(result.issues[0].retry, "none")

        expired = Refresher()
        result = refresh_with_budget(
            expired,
            RefreshRequest("statiz", ("G1",), ("P1",)),
            deadline=10.0,
            clock=lambda: 10.0,
        )
        self.assertEqual(expired.calls, 0)
        self.assertEqual(result.issues[0].reason, "cold_path_deadline_exceeded")

    def test_refresh_overrun_discards_late_records_and_reports_deadline(self):
        record = SourceRecord(
            source_kind="statiz",
            path=Path("/unused"),
            observed_at=datetime.fromisoformat(
                "2026-07-23T16:00:00+09:00"
            ),
            statistics_through=date(2026, 7, 22),
            content_hash="sha256:" + "a" * 64,
            freshness_status="fresh",
        )

        class Refresher:
            def refresh(self, **_kwargs):
                return RefreshResult((record,), ())

        ticks = iter((9.0, 11.0))
        result = refresh_with_budget(
            Refresher(),
            RefreshRequest("statiz", ("G1",), ("P1",)),
            deadline=10.0,
            clock=lambda: next(ticks),
        )

        self.assertEqual(result.records, ())
        self.assertEqual(
            result.issues[0].reason, "cold_path_deadline_exceeded"
        )

    def test_refresh_receives_remaining_timeout_when_supported(self):
        class Refresher:
            def __init__(self):
                self.timeout_seconds = None

            def refresh(self, *, timeout_seconds, **_kwargs):
                self.timeout_seconds = timeout_seconds
                return RefreshResult((), ())

        refresher = Refresher()
        ticks = iter((8.0, 8.25))
        result = refresh_with_budget(
            refresher,
            RefreshRequest("market", ("G1",), ()),
            deadline=10.0,
            clock=lambda: next(ticks),
        )

        self.assertEqual(result, RefreshResult((), ()))
        self.assertEqual(refresher.timeout_seconds, 2.0)

    def test_default_network_adapters_receive_the_remaining_timeout(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            snapshot_path = root / "naver-preview.json"
            snapshot_path.write_text(
                json.dumps(
                    {
                        "fetched_at": "2026-07-23T16:00:00+09:00",
                        "payload": {
                            "result": {
                                "previewData": {
                                    "awayStarter": {
                                        "currentSeasonStats": {
                                            "gday": "20260722"
                                        }
                                    }
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            class Adapter:
                def __init__(self):
                    self.timeout_seconds = None

                def cache_date_result(
                    self, game_date, *, timeout_seconds=None
                ):
                    self.timeout_seconds = timeout_seconds
                    return SimpleNamespace(
                        snapshots=(SimpleNamespace(path=snapshot_path),)
                    )

            adapter = Adapter()
            DefaultTargetedRefresher(
                root, GAME_DATE, naver_adapter=adapter
            ).refresh(
                source_kind="naver",
                game_ids=("G1",),
                player_ids=(),
                timeout_seconds=12.5,
            )
            self.assertEqual(adapter.timeout_seconds, 12.5)

            market_path = root / "market.json"
            market_path.write_text('{"games": {}}\n', encoding="utf-8")
            with patch.object(
                orchestrator_module,
                "fetch_or_load_market_lines",
                return_value=(
                    {
                        "metadata": {
                            "fetched_at": (
                                "2026-07-23T16:00:00+09:00"
                            )
                        },
                        "games": {},
                    },
                    market_path,
                    False,
                ),
            ) as loader:
                DefaultTargetedRefresher(root, GAME_DATE).refresh(
                    source_kind="market",
                    game_ids=("G1",),
                    player_ids=(),
                    timeout_seconds=9.25,
                )

            loader.assert_called_once_with(
                game_date=GAME_DATE.isoformat(),
                cache_root=root / "cache" / "market-lines",
                refresh=True,
                timeout_seconds=9.25,
            )

    def test_visual_miss_requires_one_operator_session_without_browser_fanout(self):
        result = DefaultTargetedRefresher(
            Path("/unused"), GAME_DATE
        ).refresh(
            source_kind="visual_batter",
            game_ids=("G1",),
            player_ids=("P1", "P2"),
        )
        self.assertEqual(len(result.issues), 2)
        self.assertEqual(
            {issue.retry for issue in result.issues},
            {"operator_source_session"},
        )

    def test_default_naver_refresher_uses_adapter_and_source_timestamp(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            snapshot_path = root / "naver.json"
            snapshot_path.write_text(
                json.dumps(
                    {
                        "fetched_at": "2026-07-23T16:00:00+09:00",
                        "payload": {"result": {}},
                    }
                ),
                encoding="utf-8",
            )

            class Adapter:
                def __init__(self):
                    self.dates = []

                def cache_date_result(self, game_date):
                    self.dates.append(game_date)
                    return SimpleNamespace(
                        snapshots=(SimpleNamespace(path=snapshot_path),)
                    )

            adapter = Adapter()
            result = DefaultTargetedRefresher(
                root, GAME_DATE, naver_adapter=adapter
            ).refresh(
                source_kind="naver",
                game_ids=("G1",),
                player_ids=(),
            )

            self.assertEqual(adapter.dates, [GAME_DATE])
            self.assertEqual(len(result.records), 1)
            self.assertEqual(
                result.records[0].observed_at.isoformat(),
                "2026-07-23T16:00:00+09:00",
            )

    def test_naver_statistical_coverage_uses_declared_dates_not_observation(self):
        cases = (
            (
                "earlier-gday",
                {
                    "result": {
                        "previewData": {
                            "awayStarter": {
                                "currentSeasonStats": {
                                    "gday": "20260721"
                                }
                            }
                        }
                    }
                },
                date(2026, 7, 21),
            ),
            (
                "conservative-multiple",
                {
                    "result": {
                        "previewData": {
                            "awayStarter": {
                                "currentSeasonStats": {
                                    "gday": "2026-07-22"
                                }
                            },
                            "homeStarter": {
                                "currentSeasonStats": {
                                    "gday": "20260720"
                                }
                            },
                        }
                    }
                },
                date(2026, 7, 20),
            ),
            (
                "non-statistical",
                {"result": {"lineUpData": []}},
                None,
            ),
            (
                "schedule-game-info-lineup-gday",
                {
                    "result": {
                        "schedule": {"gday": "20260719"},
                        "gameInfo": {"gday": "20260720"},
                        "lineUpData": [{"gday": "20260721"}],
                    }
                },
                None,
            ),
            (
                "explicit-coverage",
                {
                    "result": {
                        "schedule": {"gday": "20260723"},
                        "metadata": {
                            "statisticsDate": "2026-07-22"
                        },
                    },
                    "sourceAsOf": "20260721",
                },
                date(2026, 7, 21),
            ),
        )
        for label, payload, expected in cases:
            with self.subTest(label=label), TemporaryDirectory() as temporary:
                path = Path(temporary) / f"{label}.json"
                path.write_text(
                    json.dumps(
                        {
                            "fetched_at": (
                                "2026-07-23T16:00:00+09:00"
                            ),
                            "payload": payload,
                        }
                    ),
                    encoding="utf-8",
                )

                record = (
                    orchestrator_module._source_record_from_cached_snapshot(
                        SimpleNamespace(path=path)
                    )
                )

                self.assertEqual(
                    record.observed_at.isoformat(),
                    "2026-07-23T16:00:00+09:00",
                )
                self.assertEqual(record.statistics_through, expected)

    def test_default_market_refresher_returns_loader_record(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            snapshot_path = root / "market.json"
            snapshot_path.write_text('{"games": {}}\n', encoding="utf-8")
            with patch.object(
                orchestrator_module,
                "fetch_or_load_market_lines",
                return_value=(
                    {
                        "metadata": {
                            "fetched_at": "2026-07-23T16:00:00+09:00"
                        },
                        "games": {},
                    },
                    snapshot_path,
                    False,
                ),
            ) as loader:
                result = DefaultTargetedRefresher(root, GAME_DATE).refresh(
                    source_kind="market",
                    game_ids=("G1",),
                    player_ids=(),
                )

            loader.assert_called_once_with(
                game_date=GAME_DATE.isoformat(),
                cache_root=root / "cache" / "market-lines",
                refresh=True,
            )
            self.assertEqual(len(result.records), 1)
            self.assertEqual(
                result.records[0].observed_at.isoformat(),
                "2026-07-23T16:00:00+09:00",
            )
            self.assertIsNone(result.records[0].statistics_through)

    def test_first_five_unique_final_dates_force_parity_and_sixth_is_optional(self):
        for count in range(5):
            with self.subTest(count=count):
                self.assertTrue(
                    orchestrator_module._effective_parity_verify(
                        False,
                        [f"2026-07-{day:02d}" for day in range(1, count + 1)],
                    )
                )
        self.assertFalse(
            orchestrator_module._effective_parity_verify(
                False,
                [f"2026-07-{day:02d}" for day in range(1, 6)],
            )
        )
        self.assertTrue(
            orchestrator_module._effective_parity_verify(
                True,
                [f"2026-07-{day:02d}" for day in range(1, 6)],
            )
        )

    def test_nonconsecutive_parity_dates_do_not_disable_full_verification(self):
        self.assertTrue(
            orchestrator_module._effective_parity_verify(
                False,
                [
                    "2026-07-01",
                    "2026-07-03",
                    "2026-07-04",
                    "2026-07-05",
                    "2026-07-06",
                ],
            )
        )

    def test_parity_success_streak_resets_on_gap_and_rerun_is_idempotent(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = {
                "schema_version": "pregame-parity-state.v1",
                "passed_final_dates": ["2026-07-20"],
            }

            orchestrator_module._record_passed_date(
                root, state, date(2026, 7, 22)
            )
            orchestrator_module._record_passed_date(
                root, state, date(2026, 7, 22)
            )
            orchestrator_module._record_passed_date(
                root, state, date(2026, 7, 23)
            )

            self.assertEqual(
                state["passed_final_dates"],
                ["2026-07-22", "2026-07-23"],
            )

    def test_parity_failure_resets_success_streak(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = {
                "schema_version": "pregame-parity-state.v1",
                "passed_final_dates": [
                    "2026-07-18",
                    "2026-07-19",
                    "2026-07-20",
                    "2026-07-21",
                    "2026-07-22",
                ],
            }

            orchestrator_module._record_parity_result(
                root,
                state,
                date(2026, 7, 23),
                passed=False,
            )

            self.assertEqual(state["passed_final_dates"], [])

    def test_parity_structural_mismatch_raises_explicit_value_error(self):
        baseline = orchestrator_module._ParitySnapshot(
            lineup_identity={"G1": {"team": "NC"}},
            source_hashes={"source": "same"},
            response={},
            v2_input_hashes={"G1": "input"},
            v2_projection_hashes={"G1": "projection"},
        )
        mismatched = replace(
            baseline, source_hashes={"source": "different"}
        )

        with self.assertRaisesRegex(
            ValueError, "parity mismatch: source hashes"
        ):
            compare_incremental_full(baseline, mismatched)

    def test_incremental_full_comparison_enforces_one_e_minus_nine(self):
        response = {
            "G1": {
                side: {
                    scope: {"pitch_avg": 0.25, "velocity_avg": 0.30}
                    for scope in ("all", "top_six")
                }
                for side in ("away", "home")
            }
        }
        incremental = SimpleNamespace(
            lineup_identity={"G1": {}},
            source_hashes={"source": "same"},
            response=response,
            v2_input_hashes={"G1": "input"},
            v2_projection_hashes={"G1": "projection"},
        )
        full_response = json.loads(json.dumps(response))
        full_response["G1"]["home"]["top_six"]["pitch_avg"] += 1.1e-9
        full = SimpleNamespace(
            lineup_identity=incremental.lineup_identity,
            source_hashes=incremental.source_hashes,
            response=full_response,
            v2_input_hashes=incremental.v2_input_hashes,
            v2_projection_hashes=incremental.v2_projection_hashes,
        )
        with self.assertRaisesRegex(ValueError, "parity mismatch"):
            compare_incremental_full(incremental, full)


if __name__ == "__main__":
    unittest.main()
