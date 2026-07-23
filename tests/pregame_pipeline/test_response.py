import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.response import (
    PlayerResponse,
    ResponseCache,
    aggregate_team_response,
    compute_player_response,
    plan_response_work,
    response_key,
    starter_fingerprint,
)


class ResponseCacheTest(unittest.TestCase):
    def test_starter_fingerprint_is_invariant_to_complete_row_order(self):
        first = {
            "player_id": "SP1",
            "pitch_mix": [
                {
                    "pitch_type": "forkball",
                    "usage": 0.20,
                    "velocity_kph": 142.0,
                    "spin_rpm": 1800,
                },
                {
                    "pitch_type": "forkball",
                    "usage": 0.30,
                    "velocity_kph": 142.0,
                    "spin_rpm": 1900,
                },
                {
                    "pitch_type": "sweeper",
                    "usage": 0.50,
                    "velocity_kph": 151.0,
                    "spin_rpm": 2500,
                },
            ],
        }
        reordered = {
            "player_id": "SP1",
            "pitch_mix": [
                first["pitch_mix"][1],
                first["pitch_mix"][2],
                first["pitch_mix"][0],
            ],
        }

        self.assertEqual(
            starter_fingerprint(first),
            starter_fingerprint(reordered),
        )

    def test_response_key_is_deterministic_and_invalidates_each_baseball_input(self):
        inputs = {
            "batter_id": "P1",
            "starter_fingerprint": "sha256:" + "a" * 64,
            "visual_source_hash": "sha256:" + "b" * 64,
        }
        baseline = response_key(**inputs)
        self.assertEqual(baseline, response_key(**inputs))

        replacements = {
            "batter_id": "P2",
            "starter_fingerprint": "sha256:" + "c" * 64,
            "visual_source_hash": "sha256:" + "d" * 64,
        }
        for field, replacement in replacements.items():
            with self.subTest(field=field):
                changed = {**inputs, field: replacement}
                self.assertNotEqual(baseline, response_key(**changed))

    def test_response_cache_round_trip_and_rejects_invalid_key_paths(self):
        game_date = date(2026, 7, 23)
        key = "a" * 64
        response = self._response("P1", 0.275, 0.300)
        with TemporaryDirectory() as raw:
            cache = ResponseCache(Path(raw))
            path = cache.write(
                game_date,
                key,
                response,
                source_hashes=("sha256:" + "b" * 64, "sha256:" + "a" * 64),
            )

            self.assertEqual(cache.read(game_date, key), response)
            self.assertEqual(
                path,
                Path(raw)
                / "2026-07-23"
                / "prepared"
                / "responses"
                / f"{key}.json",
            )
            for invalid_key in ("../escape", "A" * 64, "a" * 63):
                with self.subTest(key=invalid_key), self.assertRaisesRegex(
                    ValueError, "invalid response cache key"
                ):
                    cache.path_for(game_date, invalid_key)

    def test_response_cache_rejects_schema_and_key_mismatch(self):
        game_date = date(2026, 7, 23)
        key = "a" * 64
        response = self._response("P1", 0.275, 0.300)
        with TemporaryDirectory() as raw:
            cache = ResponseCache(Path(raw))
            path = cache.write(
                game_date,
                key,
                response,
                source_hashes=("sha256:" + "b" * 64,),
            )
            payload = json.loads(path.read_text(encoding="utf-8"))

            payload["schema_version"] = "player-response.v2"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "schema mismatch"):
                cache.read(game_date, key)

            payload["schema_version"] = "player-response.v1"
            payload["cache_key"] = "b" * 64
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "key mismatch"):
                cache.read(game_date, key)

    def test_aggregate_team_response_uses_lineup_order_for_top_six(self):
        players = {
            f"P{slot}": self._response(
                f"P{slot}",
                float(slot),
                float(slot * 10),
            )
            for slot in range(1, 10)
        }
        slots = {
            7: "P3",
            2: "P8",
            9: "P1",
            4: "P6",
            1: "P9",
            8: "P2",
            6: "P4",
            3: "P7",
            5: "P5",
        }

        result = aggregate_team_response(players, slots)

        self.assertEqual(result["all"], {"pitch_avg": 5.0, "velocity_avg": 50.0})
        self.assertEqual(
            result["top_six"],
            {"pitch_avg": 6.5, "velocity_avg": 65.0},
        )

    def test_weights_fork_and_sweeper_and_velocity_bands(self):
        batter = {
            "player_id": "66606",
            "stuffStats": [
                {"stuff": "포크", "avg": 0.217, "total": 23},
                {"stuff": "스위퍼", "avg": 0.300, "total": 10},
            ],
            "velocityAvg": [
                {"label": "135~150", "avg": 0.280, "abs": 40},
                {"label": "150+", "avg": 0.333, "abs": 12},
            ],
        }
        starter = {
            "player_id": "SP1",
            "pitch_mix": [
                {"pitch_type": "포크", "usage": 0.60, "velocity_kph": 142.0},
                {"pitch_type": "스위퍼", "usage": 0.40, "velocity_kph": 151.0},
            ],
        }
        result = compute_player_response(batter, starter)
        self.assertEqual(result.pitch_avg, 0.250)
        self.assertEqual(result.velocity_avg, 0.301)
        self.assertEqual(result.pitch_types, ("스위퍼", "포크"))

    def test_explicit_pitch_and_velocity_mixes_are_weighted_separately(self):
        batter = {
            "player_id": "P1",
            "stuffStats": [
                {"stuff": "forkball", "avg": 0.200, "total": 20},
                {"stuff": "sweeper", "avg": 0.300, "total": 30},
                {"stuff": "cutter", "avg": 0.500, "total": 50},
            ],
            "velocityAvg": [
                {"label": "120~135", "avg": 0.250, "abs": 40},
                {"label": "135~150", "avg": 0.400, "abs": 60},
            ],
        }
        starter = {
            "player_id": "SP1",
            "full_pitch_mix": [
                {"pitch_type": "forkball", "usage": 0.50},
                {"pitch_type": "sweeper", "usage": 0.30},
                {"pitch_type": "cutter", "usage": 0.20},
            ],
            "top3_velocity_mix": [
                {
                    "pitch_type": "forkball",
                    "usage": 0.60,
                    "velocity_kph": 132.0,
                },
                {
                    "pitch_type": "sweeper",
                    "usage": 0.40,
                    "velocity_kph": 142.0,
                },
            ],
        }

        result = compute_player_response(batter, starter)

        self.assertAlmostEqual(result.pitch_avg, 0.29, places=12)
        self.assertAlmostEqual(result.velocity_avg, 0.31, places=12)
        self.assertEqual(result.pitch_opportunities, 50)
        self.assertEqual(result.velocity_opportunities, 100)
        self.assertEqual(result.pitch_types, ("cutter", "forkball", "sweeper"))

    def test_explicit_mix_fingerprint_invalidates_each_response_mix(self):
        starter = {
            "player_id": "SP1",
            "full_pitch_mix": [
                {"pitch_type": "forkball", "usage": 0.60},
                {"pitch_type": "sweeper", "usage": 0.40},
            ],
            "top_three_velocity_mix": [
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
            ],
        }
        baseline = starter_fingerprint(starter)

        changed_pitch = json.loads(json.dumps(starter))
        changed_pitch["full_pitch_mix"][0]["usage"] = 0.50
        changed_velocity = json.loads(json.dumps(starter))
        changed_velocity["top_three_velocity_mix"][0]["velocity_kph"] = 133.0

        self.assertNotEqual(baseline, starter_fingerprint(changed_pitch))
        self.assertNotEqual(baseline, starter_fingerprint(changed_velocity))

    def test_explicit_velocity_mix_longer_than_three_is_rejected_consistently(self):
        batter = {
            "player_id": "P1",
            "stuffStats": [
                {"stuff": f"pitch-{index}", "avg": 0.250, "total": 10}
                for index in range(4)
            ],
            "velocityAvg": [
                {"label": "135~150", "avg": 0.275, "abs": 40},
            ],
        }
        starter = {
            "player_id": "SP1",
            "full_pitch_mix": [
                {"pitch_type": "pitch-0", "usage": 1.0},
            ],
            "top_three_velocity_mix": [
                {
                    "pitch_type": f"pitch-{index}",
                    "usage": 0.25,
                    "velocity_kph": 140.0,
                }
                for index in range(4)
            ],
        }

        for operation in (
            lambda: starter_fingerprint(starter),
            lambda: compute_player_response(batter, starter),
        ):
            with self.subTest(operation=operation), self.assertRaisesRegex(
                ValueError, "top-three velocity mix must contain at most three rows"
            ):
                operation()

    def test_legacy_pitch_mix_longer_than_three_is_rejected_consistently(self):
        batter = {
            "player_id": "P1",
            "stuffStats": [
                {"stuff": f"pitch-{index}", "avg": 0.250, "total": 10}
                for index in range(4)
            ],
            "velocityAvg": [
                {"label": "135~150", "avg": 0.275, "abs": 40},
            ],
        }
        starter = {
            "player_id": "SP1",
            "pitch_mix": [
                {
                    "pitch_type": f"pitch-{index}",
                    "usage": 0.25,
                    "velocity_kph": 140.0,
                }
                for index in range(4)
            ],
        }

        for operation in (
            lambda: starter_fingerprint(starter),
            lambda: compute_player_response(batter, starter),
        ):
            with self.subTest(operation=operation), self.assertRaisesRegex(
                ValueError, "legacy starter pitch mix is ambiguous"
            ):
                operation()

    def test_compact_legacy_pitch_mix_remains_supported(self):
        batter = {
            "player_id": "P1",
            "stuffStats": [
                {"stuff": "forkball", "avg": 0.200, "total": 20},
                {"stuff": "sweeper", "avg": 0.300, "total": 30},
            ],
            "velocityAvg": [
                {"label": "135~150", "avg": 0.250, "abs": 40},
                {"label": "150+", "avg": 0.400, "abs": 60},
            ],
        }
        starter = {
            "player_id": "SP1",
            "pitch_mix": [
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
            ],
        }

        result = compute_player_response(batter, starter)

        self.assertTrue(starter_fingerprint(starter).startswith("sha256:"))
        self.assertAlmostEqual(result.pitch_avg, 0.24, places=12)
        self.assertAlmostEqual(result.velocity_avg, 0.31, places=12)

    def test_opportunity_metadata_never_supplies_response_averages(self):
        batter = {
            "player_id": "P1",
            "stuffStats": [
                {"stuff": "forkball", "avg": 0.200},
                {"stuff": "sweeper", "avg": 0.300},
            ],
            "velocityAvg": [
                {"label": "120~135", "avg": 0.250},
                {"label": "135~150", "avg": 0.400},
            ],
            "opportunity_metadata": {
                "pitch_opportunities": 123,
                "velocity_opportunities": 45,
            },
        }
        starter = {
            "player_id": "SP1",
            "full_pitch_mix": [
                {"pitch_type": "forkball", "usage": 0.50},
                {"pitch_type": "sweeper", "usage": 0.50},
            ],
            "top_three_velocity_mix": [
                {
                    "pitch_type": "forkball",
                    "usage": 0.60,
                    "velocity_kph": 132.0,
                },
                {
                    "pitch_type": "sweeper",
                    "usage": 0.40,
                    "velocity_kph": 142.0,
                },
            ],
        }

        result = compute_player_response(batter, starter)

        self.assertAlmostEqual(result.pitch_avg, 0.25, places=12)
        self.assertAlmostEqual(result.velocity_avg, 0.31, places=12)
        self.assertEqual(result.pitch_opportunities, 123)
        self.assertEqual(result.velocity_opportunities, 45)

    def test_reorder_reaggregates_without_recomputing_players(self):
        work = plan_response_work(
            final_player_ids=("P2", "P1"),
            added_player_ids=(),
            starter_changed=False,
            cached_player_ids=frozenset({"P1", "P2"}),
        )
        self.assertEqual(work.compute_player_ids, ())
        self.assertTrue(work.aggregate_team)

    def test_starter_change_recomputes_every_final_batter(self):
        work = plan_response_work(
            final_player_ids=("P1", "P2"),
            added_player_ids=(),
            starter_changed=True,
            cached_player_ids=frozenset({"P1", "P2"}),
        )
        self.assertEqual(work.compute_player_ids, ("P1", "P2"))

    @staticmethod
    def _response(player_id, pitch_avg, velocity_avg):
        return PlayerResponse(
            player_id=player_id,
            pitch_avg=pitch_avg,
            velocity_avg=velocity_avg,
            pitch_opportunities=10,
            velocity_opportunities=12,
            pitch_types=("forkball",),
            velocity_bands=("135~150",),
        )


if __name__ == "__main__":
    unittest.main()
