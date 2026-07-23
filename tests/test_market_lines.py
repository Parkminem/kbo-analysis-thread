import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from analysis_tools.market_lines import (
    MarketLinesCache,
    build_market_lines_snapshot,
    extract_betman_kbo_markets,
    fetch_betman_kbo_markets,
    parse_oddsportal_asian_handicap_rows,
    parse_oddsportal_home_away_rows,
)
from analysis_tools.model_v2.market import (
    build_threshold_snapshot,
    load_threshold_snapshot,
    write_threshold_snapshot,
)


class MarketLinesTest(unittest.TestCase):
    def test_betman_extracts_totals_without_full_game_handicap(self):
        rows = [
            {
                "leagueName": "KBO",
                "protoStatus": "2",
                "gameKey": "LG:삼성",
                "homeName": "LG 트윈스",
                "awayName": "삼성 라이온즈",
                "betId": "7",
                "betNm": "야구 핸디캡",
                "winHandi": 2.5,
                "loseHandi": -2.5,
                "winAllot": 1.33,
                "loseAllot": 2.60,
            },
            {
                "leagueName": "KBO",
                "protoStatus": "2",
                "gameKey": "LG:삼성",
                "homeName": "LG 트윈스",
                "awayName": "삼성 라이온즈",
                "betId": "79",
                "betNm": "야구 언더오버",
                "winHandi": 8.5,
                "loseHandi": 8.5,
                "winTxt": "언더",
                "loseTxt": "오버",
                "winAllot": 1.77,
                "loseAllot": 1.75,
            },
            {
                "leagueName": "KBO",
                "protoStatus": "2",
                "gameKey": "LG:삼성",
                "homeName": "LG 트윈스",
                "awayName": "삼성 라이온즈",
                "betId": "114",
                "betNm": "야구 전반 언더오버",
                "winHandi": 4.5,
                "loseHandi": 4.5,
                "winTxt": "언더",
                "loseTxt": "오버",
                "winAllot": 1.82,
                "loseAllot": 1.70,
            },
            {
                "leagueName": "KBO",
                "protoStatus": "2",
                "gameKey": "LG:삼성",
                "homeName": "LG 트윈스",
                "awayName": "삼성 라이온즈",
                "betId": "127",
                "betNm": "야구 전반 핸디캡",
                "winHandi": 1.5,
                "loseHandi": -1.5,
                "winAllot": 1.37,
                "loseAllot": 2.46,
            },
        ]

        markets = extract_betman_kbo_markets(rows)

        game = markets["LG:삼성"]
        self.assertEqual(game["full_game_total"]["line"], 8.5)
        self.assertEqual(game["first5_total"]["line"], 4.5)
        self.assertNotIn("full_game_handicap", game)
        self.assertNotIn("first5_handicap", game)

    def test_oddsportal_parses_moneyline_and_exact_one_and_half_handicap(self):
        home_away_text = """
Bookmakers

1

2

Payout

10x10bet
CLAIM BONUS
1.73
2.12
95.3%

1xBet
CLAIM BONUS
1.77
2.17
97.5%

My coupon
"""
        handicap_text = """
Handicap
1
2
Payout
Asian Handicap -2.5
2
3.38
1.31
94.4%
Asian Handicap -1.5
3
2.45
1.58
96.1%
Asian Handicap +1.5
2
1.47
2.72
95.4%
Asian Handicap +2.5
2
1.30
3.40
94.0%
"""

        moneyline = parse_oddsportal_home_away_rows(home_away_text)
        handicaps = parse_oddsportal_asian_handicap_rows(handicap_text)

        self.assertEqual(moneyline["home_odds"], 1.77)
        self.assertEqual(moneyline["away_odds"], 2.17)
        self.assertEqual(moneyline["favorite"], "home")
        self.assertEqual(set(handicaps), {"-1.5", "+1.5"})
        self.assertEqual(handicaps["-1.5"]["home_odds"], 2.45)
        self.assertEqual(handicaps["+1.5"]["away_odds"], 2.72)

    def test_market_lines_cache_round_trips_snapshot(self):
        payload = {
            "metadata": {"date": "2026-06-25", "fetched_at": "2026-06-25T17:40:00+09:00"},
            "games": {"KT:SSG": {"home": "KT", "away": "SSG"}},
        }

        with tempfile.TemporaryDirectory() as tmp:
            cache = MarketLinesCache(Path(tmp))
            path = cache.save("2026-06-25", payload)

            self.assertTrue(path.exists())
            self.assertEqual(cache.load("2026-06-25"), payload)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), payload)

    def test_market_snapshot_uses_one_total_deadline_across_sources(self):
        now = [0.0]

        def slow_betman(*, timeout_seconds):
            self.assertEqual(timeout_seconds, 5.0)
            now[0] = 5.1
            return {}, {}

        with (
            patch(
                "analysis_tools.market_lines.fetch_betman_kbo_markets",
                side_effect=slow_betman,
            ),
            patch(
                "analysis_tools.market_lines.fetch_oddsportal_kbo_markets"
            ) as oddsportal,
            self.assertRaisesRegex(
                TimeoutError, "market refresh deadline exceeded"
            ),
        ):
            build_market_lines_snapshot(
                "2026-07-23",
                timeout_seconds=5.0,
                monotonic_clock=lambda: now[0],
            )

        oddsportal.assert_not_called()

    def test_betman_requests_share_one_total_deadline(self):
        now = [0.0]
        post_calls = []
        test_case = self

        class Response:
            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

        class Session:
            def get(self, *_args, **kwargs):
                test_case.assertEqual(kwargs["timeout"], 5.0)
                now[0] = 2.0
                return Response({})

            def post(self, *_args, **kwargs):
                post_calls.append(kwargs["timeout"])
                now[0] = 5.1
                return Response(
                    {
                        "currentLottery": {
                            "gmId": "1",
                            "gmTs": "2",
                        }
                    }
                )

        session = Session()
        with (
            patch(
                "analysis_tools.market_lines.requests.Session",
                return_value=session,
            ),
            self.assertRaisesRegex(
                TimeoutError, "market refresh deadline exceeded"
            ),
        ):
            fetch_betman_kbo_markets(
                timeout_seconds=5.0,
                monotonic_clock=lambda: now[0],
            )

        self.assertEqual(post_calls, [3.0])

    def test_threshold_snapshot_keeps_only_exact_handicap_and_fills_missing_total_manually(self):
        market_snapshot = {
            "metadata": {
                "fetched_at": "2026-07-17T17:40:00+09:00",
                "oddsportal_page": "https://www.oddsportal.com/kbo/",
            },
            "games": {
                "LG:DOO": {
                    "home": "LG",
                    "away": "DOO",
                    "betman": {
                        "full_game_total": {"line": 8.5, "under_odds": 1.80, "over_odds": 1.92}
                    },
                    "oddsportal": {
                        "moneyline": {"home_odds": 1.72, "away_odds": 2.18},
                        "asian_handicap_1_5": {
                            "-2.5": {"line": -2.5},
                            "-1.5": {"line": -1.5, "home_odds": 2.30, "away_odds": 1.60},
                            "+1.5": {"line": 1.5, "home_odds": 1.50, "away_odds": 2.60},
                        },
                    },
                }
            },
        }

        snapshot = build_threshold_snapshot(
            market_snapshot,
            game_id="LG:DOO",
            manual_totocan={"first_five_total": 4.5},
        )

        self.assertEqual(
            snapshot["thresholds"],
            {
                "full_game_total": 8.5,
                "first_five_total": 4.5,
                "full_game_handicap": {"team_id": "LG", "line": -1.5},
            },
        )
        self.assertIn("prices", snapshot["provenance"])
        self.assertIn("content_hash", snapshot["provenance"])
        self.assertIn("moneyline", snapshot["provenance"])
        self.assertNotIn("moneyline", snapshot)

    def test_threshold_snapshot_write_is_immutable_and_content_addressed(self):
        payload = {
            "schema_version": "market-thresholds.v1",
            "game_id": "LG:DOO",
            "thresholds": {"full_game_total": 8.5},
            "provenance": {"fetched_at": "2026-07-17T17:40:00+09:00"},
        }

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "market-thresholds.json"
            write_threshold_snapshot(path, payload)
            same = load_threshold_snapshot(path)
            self.assertEqual(same["thresholds"], payload["thresholds"])
            self.assertIn("snapshot_hash", same["provenance"])
            with self.assertRaises(FileExistsError):
                write_threshold_snapshot(path, {**payload, "thresholds": {"full_game_total": 9.5}})


if __name__ == "__main__":
    unittest.main()
