import unittest
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from analysis_tools.model_v2.live_pipeline import project_live_slate
from tools.build_daily_v2_bundle import (
    _bullpen_role_history,
    build_game_context_bundle,
    build_bullpen_profile,
    choose_statiz_row,
    excluded_visual_names,
    index_naver_pitcher_history,
    innings_to_outs,
    stabilize_rate,
    build_bundle,
)
from tests.pregame_pipeline.support import write_legacy_daily_tree


class DailyReplayBundleTest(unittest.TestCase):
    def test_compatibility_cli_prints_finalize_deprecation_target(self):
        with TemporaryDirectory() as raw:
            fixture = write_legacy_daily_tree("2026-08-14", raw)
            completed = subprocess.run(
                [
                    sys.executable,
                    str(
                        Path(__file__).parents[2]
                        / "tools"
                        / "build_daily_v2_bundle.py"
                    ),
                    "--repo",
                    str(fixture["repo"]),
                    "--date-root",
                    str(fixture["date_root"]),
                    "--output",
                    str(Path(raw) / "cli-bundle"),
                    "--fitted",
                    str(fixture["fitted"]),
                ],
                text=True,
                capture_output=True,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn(
                "tools/pregame_pipeline.py finalize", completed.stderr
            )

    def test_compatibility_wrapper_builds_supplied_date_without_fixed_sources(self):
        with TemporaryDirectory() as raw:
            fixture = write_legacy_daily_tree("2026-08-14", raw)
            output = Path(raw) / "bundle"

            result = build_bundle(
                fixture["repo"],
                fixture["date_root"],
                output,
                fixture["fitted"],
            )

            self.assertEqual(
                set(result), {"manifest", "games", "generated_at"}
            )
            self.assertEqual(result["games"], 1)
            manifest = json.loads(
                Path(result["manifest"]).read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["game_date"], "2026-08-14")
            self.assertEqual(
                result["generated_at"], manifest["generated_at"]
            )
            self.assertNotIn(
                "2026-07-21",
                "".join(
                    path.read_text(encoding="utf-8")
                    for path in output.glob("*.json")
                ),
            )
            visual = json.loads(
                (output / "visual-response.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(visual["games"][0]["away"]["players"]), 9)
            self.assertEqual(len(visual["games"][0]["home"]["players"]), 9)
            projected = project_live_slate(
                result["manifest"],
                fixture["fitted"],
                Path(__file__).parents[2] / "config" / "model_v2.yaml",
                output,
                "replay",
                Path(raw) / "projection",
                Path(raw) / "reports",
            )
            self.assertEqual(projected["projected"], 1)
            self.assertEqual(projected["blocked"], 0)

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
        roles = {
            "P1": {"tier": "S", "holds": 0},
            "P2": {"tier": "B", "holds": 0},
        }

        profile = build_bullpen_profile(
            "한화", "HH", context, preview_team, history, roles, "2026-07-22"
        )

        self.assertEqual([row["player_id"] for row in profile["relievers"]], ["P1", "P2"])
        closer = profile["relievers"][0]
        self.assertEqual(closer["appearances"], 40)
        self.assertEqual(closer["save_opportunities"], 18)
        self.assertEqual(closer["role_tier"], "core")
        self.assertEqual(profile["effective_date"], "2026-07-21T23:59:59+09:00")

    def test_empty_preview_bullpen_uses_ledger_roster_with_legacy_shape(self):
        ledger = {
            "schema_version": "bullpen-ledger.v1",
            "season": 2026,
            "through_date": "2026-07-21",
            "processed_game_ids": ["20260721-HH-KIA"],
            "source_notes": {},
            "teams": {
                "HH": {
                    "latest_roster_player_ids": ["P1"],
                    "roster_game_date": "2026-07-21",
                }
            },
            "pitchers": {
                "P1": {
                    "name": "fallback",
                    "team_id": "HH",
                    "appearances": None,
                    "saves": None,
                    "holds": None,
                    "season_era": None,
                    "source_tier": "non_core",
                    "source_date": "2026-07-21",
                    "recent_appearances": [{
                        "game_date": "2026-07-21",
                        "game_id": "20260721-HH-KIA",
                        "pitches": 12,
                        "runs": None,
                    }],
                    "consecutive_days": 1,
                }
            },
        }
        context = {"bullpen": {"status": "core_fresh", "latest_usage": []}}

        profile = build_bullpen_profile(
            "한화",
            "HH",
            context,
            {"pitcherBullpen": []},
            ledger,
            {"P1": {"tier": "A", "holds": None}},
            "2026-07-22",
        )

        self.assertEqual(
            set(profile),
            {
                "team_id",
                "source_status",
                "effective_date",
                "season_profile_coverage",
                "roster_size",
                "relievers",
            },
        )
        reliever = profile["relievers"][0]
        self.assertEqual(
            set(reliever),
            {
                "player_id",
                "name",
                "role_tier",
                "source_tier",
                "holds",
                "component_quality",
                "appearances",
                "high_leverage_appearances",
                "save_opportunities",
                "recent_appearances",
                "season_era",
                "season_source_date",
            },
        )
        self.assertEqual(reliever["player_id"], "P1")
        self.assertEqual(reliever["role_tier"], "core")
        self.assertIsNone(reliever["appearances"])
        self.assertIsNone(reliever["save_opportunities"])
        self.assertIsNone(reliever["holds"])
        self.assertIsNone(reliever["high_leverage_appearances"])
        self.assertIsNone(reliever["season_era"])
        self.assertEqual(
            reliever["recent_appearances"],
            [{"days_ago": 1, "pitches": 12, "runs": None}],
        )

    def test_same_name_role_rows_bind_only_by_player_code(self):
        roles = _bullpen_role_history({
            "teams": {
                "한화": {
                    "usage_7_21": [
                        {"name": "동명이인", "code": "P1", "tier": "S", "hld": 8},
                        {"name": "동명이인", "code": "P2", "tier": "B", "hld": 2},
                    ]
                }
            }
        })["한화"]
        history = {
            player_id: {
                "name": "동명이인",
                "appearances": 10,
                "save_opportunities": 0,
                "era": 3.00,
                "source_date": "2026-07-21",
                "recent_appearances": [],
            }
            for player_id in ("P1", "P2")
        }

        profile = build_bullpen_profile(
            "한화",
            "HH",
            {"bullpen": {"status": "core_fresh", "latest_usage": []}},
            {"pitcherBullpen": [
                {"playerName": "동명이인", "playerCode": "P1"},
                {"playerName": "동명이인", "playerCode": "P2"},
            ]},
            history,
            roles,
            "2026-07-22",
        )

        tiers = {
            row["player_id"]: (row["source_tier"], row["holds"])
            for row in profile["relievers"]
        }
        self.assertEqual(tiers, {"P1": ("S", 8), "P2": ("B", 2)})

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
