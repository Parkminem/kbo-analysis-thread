import unittest
from datetime import date

from analysis_tools.pregame_pipeline.lineups import (
    diff_lineups,
    normalize_lineup_document,
)


class LineupNormalizationTest(unittest.TestCase):
    def test_normalizes_final_lineup_and_rejects_duplicate_slots(self):
        payload = {
            "game_date": "2026-07-23",
            "captured_at": "2026-07-23T17:36:17+09:00",
            "games": [{
                "game_id": "20260723-NC-LG",
                "away": "NC",
                "home": "LG",
                "away_starter": {"player_id": "56966", "name": "테일러", "hand": "R"},
                "home_starter": {"player_id": "55348", "name": "웰스", "hand": "L"},
                "away_lineup": [
                    {"slot": slot, "player_id": f"A{slot}", "name": f"A{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
                "home_lineup": [
                    {"slot": slot, "player_id": f"H{slot}", "name": f"H{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
            }],
        }
        slate = normalize_lineup_document(
            payload, game_date=date(2026, 7, 23), phase="FINAL"
        )
        self.assertEqual(slate.games[0].away.players[0].player_id, "A1")
        self.assertTrue(slate.games[0].away.final_lineup)

        payload["games"][0]["home_lineup"][8]["slot"] = 8
        with self.assertRaisesRegex(ValueError, "slots must be exactly 1 through 9"):
            normalize_lineup_document(
                payload, game_date=date(2026, 7, 23), phase="FINAL"
            )

    def test_delta_distinguishes_reorder_new_batter_starter_and_market(self):
        expected = self._slate(home_order=("H1", "H2"), home_starter="SP1")
        final = self._slate(home_order=("H2", "NEW"), home_starter="SP2")
        delta = diff_lineups(expected, final)
        game = delta.games["20260723-NC-LG"]
        self.assertEqual(game.reordered_player_ids, ("H2",))
        self.assertEqual(game.added_player_ids, ("NEW",))
        self.assertEqual(game.removed_player_ids, ("H1",))
        self.assertTrue(game.starter_changed)
        self.assertTrue(game.recompute_both_team_responses)

    def test_final_batting_order_can_use_prepared_starter_fallback(self):
        payload = self._payload_without_starters()
        slate = normalize_lineup_document(
            payload,
            game_date=date(2026, 7, 23),
            phase="FINAL",
            starter_fallbacks={"20260723-NC-LG": {
                "away_starter": {"player_id": "ASP", "name": "Away", "hand": "R"},
                "home_starter": {"player_id": "HSP", "name": "Home", "hand": "L"},
            }},
        )
        self.assertEqual(slate.games[0].away_starter.player_id, "ASP")
        self.assertEqual(slate.games[0].home_starter.player_id, "HSP")

    def _slate(self, *, home_order, home_starter):
        # The helper supplies seven unchanged players so every lineup remains complete.
        home_ids = (*home_order, "H3", "H4", "H5", "H6", "H7", "H8", "H9")
        return normalize_lineup_document({
            "game_date": "2026-07-23",
            "captured_at": "2026-07-23T17:00:00+09:00",
            "games": [{
                "game_id": "20260723-NC-LG",
                "away": "NC",
                "home": "LG",
                "away_starter": {"player_id": "ASP", "name": "Away", "hand": "R"},
                "home_starter": {"player_id": home_starter, "name": "Home", "hand": "L"},
                "away_lineup": [
                    {"slot": slot, "player_id": f"A{slot}", "name": f"A{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
                "home_lineup": [
                    {"slot": slot, "player_id": player_id, "name": player_id, "position": "CF"}
                    for slot, player_id in enumerate(home_ids, 1)
                ],
            }],
        }, game_date=date(2026, 7, 23), phase="FINAL")

    def _payload_without_starters(self):
        return {
            "game_date": "2026-07-23",
            "captured_at": "2026-07-23T17:00:00+09:00",
            "games": [{
                "game_id": "20260723-NC-LG",
                "away": "NC",
                "home": "LG",
                "away_lineup": [
                    {"slot": slot, "player_id": f"A{slot}", "name": f"A{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
                "home_lineup": [
                    {"slot": slot, "player_id": f"H{slot}", "name": f"H{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
            }],
        }


if __name__ == "__main__":
    unittest.main()
