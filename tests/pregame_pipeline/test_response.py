import unittest

from analysis_tools.pregame_pipeline.response import (
    compute_player_response,
    plan_response_work,
    starter_fingerprint,
)


class ResponseCacheTest(unittest.TestCase):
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
        self.assertAlmostEqual(result.pitch_avg, 0.2502, places=12)
        self.assertAlmostEqual(result.velocity_avg, 0.3012, places=12)
        self.assertEqual(result.pitch_types, ("스위퍼", "포크"))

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


if __name__ == "__main__":
    unittest.main()
