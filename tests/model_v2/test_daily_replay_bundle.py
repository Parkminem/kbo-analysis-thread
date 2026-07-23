import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.build_daily_v2_bundle import (
    build_game_context_bundle,
    build_bullpen_profile,
    choose_statiz_row,
    excluded_visual_names,
    index_naver_pitcher_history,
    innings_to_outs,
    stabilize_rate,
)


class DailyReplayBundleTest(unittest.TestCase):
    def test_converts_baseball_innings_to_outs(self):
        self.assertEqual(innings_to_outs("103.2"), 311)
        self.assertEqual(innings_to_outs("5.1"), 16)

    def test_stabilizes_small_samples_more_than_large_samples(self):
        small = stabilize_rate(0.500, 4, 0.330, 40)
        large = stabilize_rate(0.500, 400, 0.330, 40)
        self.assertLess(abs(small - 0.330), abs(large - 0.330))
        self.assertGreater(large, small)

    def test_disambiguates_same_name_by_team_position_hint(self):
        rows = [
            {"name": "박건우", "position": "RF", "PA": 340},
            {"name": "박건우", "position": "C", "PA": 14},
        ]
        self.assertEqual(choose_statiz_row(rows, "박건우", "NC", "DH")["position"], "RF")
        self.assertEqual(choose_statiz_row(rows, "박건우", "LT", "C")["position"], "C")

    def test_collects_visual_players_excluded_by_sample_policy(self):
        payload = {
            "teams": {
                "한화": {"excluded_samples": [{"name": "박정현", "reason": "tiny"}]},
                "NC": {"excluded_samples": [{"name": "블레인", "reason": "low_pa_new_import"}]},
                "LG": {"excluded_samples": []},
            }
        }
        self.assertEqual(excluded_visual_names(payload), {"박정현", "블레인"})

    def test_indexes_latest_season_sample_and_recent_pitch_counts(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            paths = []
            for game_id, game_count, saves, pitches in (
                ("20260716-HH-KIA", "", "", 18),
                ("20260721-HH-KIA", 25, 3, 12),
            ):
                path = root / game_id / "record.json"
                path.parent.mkdir(parents=True)
                path.write_text(
                    __import__("json").dumps(
                        {
                            "payload": {
                                "result": {
                                    "recordData": {
                                        "pitchersBoxscore": {
                                            "away": [
                                                {
                                                    "name": "테스트투수",
                                                    "pcode": "P1",
                                                    "gameCount": game_count,
                                                    "s": saves,
                                                    "era": "3.20",
                                                    "bf": pitches,
                                                    "r": 1,
                                                }
                                            ],
                                            "home": [],
                                        }
                                    }
                                }
                            }
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                paths.append(path)

            history = index_naver_pitcher_history(paths, "2026-07-22")

        self.assertEqual(history["P1"]["appearances"], 25)
        self.assertEqual(history["P1"]["save_opportunities"], 3)
        self.assertEqual(
            history["P1"]["recent_appearances"],
            [
                {"days_ago": 1, "pitches": 12, "runs": 1},
                {"days_ago": 6, "pitches": 18, "runs": 1},
            ],
        )

    def test_builds_bullpen_from_today_roster_and_season_history(self):
        preview_team = {
            "pitcherBullpen": [
                {"playerName": "마무리", "playerCode": "P1"},
                {"playerName": "중간", "playerCode": "P2"},
            ]
        }
        context = {
            "bullpen": {
                "status": "core_fresh",
                "latest_usage": [
                    {"name": "중간", "pitches": 11, "tier": "B"}
                ],
            }
        }
        history = {
            "P1": {
                "name": "마무리",
                "appearances": 40,
                "save_opportunities": 18,
                "era": 2.80,
                "source_date": "2026-07-21",
                "recent_appearances": [],
            },
            "P2": {
                "name": "중간",
                "appearances": 32,
                "save_opportunities": 0,
                "era": 3.40,
                "source_date": "2026-07-21",
                "recent_appearances": [
                    {"days_ago": 1, "pitches": 11, "runs": 0}
                ],
            },
        }
        roles = {"마무리": {"tier": "S", "holds": 0}}

        profile = build_bullpen_profile(
            "한화", "HH", context, preview_team, history, roles, "2026-07-22"
        )

        self.assertEqual([row["player_id"] for row in profile["relievers"]], ["P1", "P2"])
        closer = profile["relievers"][0]
        self.assertEqual(closer["appearances"], 40)
        self.assertEqual(closer["save_opportunities"], 18)
        self.assertEqual(closer["role_tier"], "core")
        self.assertEqual(profile["effective_date"], "2026-07-21T23:59:59+09:00")

    def test_builds_versioned_game_context_from_frozen_park_factor(self):
        strict = {
            "games": [
                {
                    "game_id": "20260722-SS-WO",
                    "away_team_id": "SS",
                    "home_team_id": "WO",
                    "scheduled_first_pitch": "2026-07-22T18:30:00+09:00",
                }
            ]
        }
        legacy = {
            "games": [
                {"game_id": "20260722-SS-WO", "park": "서울 고척스카이돔"}
            ]
        }
        factors = {
            "effective_at": "2026-01-01T00:00:00+09:00",
            "content_hash": "sha256:" + "a" * 64,
            "venues": {
                "GOCHEOK": {
                    "traffic_multiplier": 0.95,
                    "xbh_multiplier": 0.94,
                    "hr_multiplier": 0.88,
                }
            },
        }

        result = build_game_context_bundle(strict, legacy, factors)

        context = result["games"][0]["context"]
        self.assertEqual(context["venue_id"], "GOCHEOK")
        self.assertEqual(context["roof_state"], "closed")
        self.assertEqual(context["park_factor"]["hr_multiplier"], 0.88)
        self.assertNotIn("weather", context)


if __name__ == "__main__":
    unittest.main()
