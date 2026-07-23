from __future__ import annotations

from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest

from analysis_tools.pregame_pipeline.contracts import PipelineIssue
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
            self._options(expected_path=expected_path, final_path=final_path)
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
            set(packet["starter_pitch_mixes"]["LG-SP"][0]),
            {"pitch_type", "usage", "velocity_kph"},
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
        self.assertTrue(packet["bullpen"]["NC"]["relievers"][0]["recent_appearances"])
        self.assertEqual(
            packet["frozen_input_hash"],
            json.loads(
                (second.staging_root / "pipeline-run.json").read_text(
                    encoding="utf-8"
                )
            )["metrics"]["parity"].get(
                "frozen_input_hash", packet["frozen_input_hash"]
            ),
        )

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

        result = finalize_day(
            self._options(expected_path=expected_path, final_path=final_path)
        )

        self.assertEqual(
            result.counts, {"completed": 1, "blocked": 1, "partial": 0}
        )
        self.assertEqual(result.games["20260723-NC-LG"]["status"], "completed")
        self.assertEqual(
            result.games["20260723-HH-KIA"]["issues"][-1]["stage"],
            "assemble_frozen_bundle",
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

    def _options(self, *, expected_path, final_path):
        return PipelineOptions(
            repository_root=self.root,
            game_date=GAME_DATE,
            lineup_path=final_path,
            expected_lineup_path=expected_path,
            v1_root=None,
            fitted_path=self.fitted_path,
            config_path=self.config_path,
            verify_full_recompute=False,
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
                {"games": components["thresholds"]},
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

        payloads = {
            "source-index": {
                "schema_version": "pregame-source-index.v1",
                "records": [],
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

    def _components(self, games, *, total=8.5):
        player_profiles = {}
        visual_batters = {}
        starter_profiles = {}
        starter_games = {}
        bullpen_profiles = {}
        cycles = {}
        contexts = {}
        thresholds = {}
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
                bullpen_profiles[team_id] = bullpen_profile(team_id)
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
