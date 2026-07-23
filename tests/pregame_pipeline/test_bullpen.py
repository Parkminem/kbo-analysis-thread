import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from analysis_tools.pregame_pipeline.bullpen import (
    build_bullpen_ledger,
    build_team_bullpen_profile,
    update_bullpen_ledger,
)


class BullpenLedgerTest(unittest.TestCase):
    def test_blank_naver_numbers_do_not_abort_ledger(self):
        with TemporaryDirectory() as raw:
            path = Path(raw) / "20260722-HH-KIA" / "record.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"payload": {"result": {"recordData": {
                "pitchersBoxscore": {"away": [{
                    "name": "\ud14c\uc2a4\ud2b8", "pcode": "P1", "gameCount": "",
                    "s": "", "hld": "", "era": "", "bf": "12", "r": "",
                }], "home": []}
            }}}}), encoding="utf-8")
            ledger = build_bullpen_ledger(
                [path], season=2026, cutoff=date(2026, 7, 23)
            )
        pitcher = ledger["pitchers"]["P1"]
        self.assertIsNone(pitcher["appearances"])
        self.assertIsNone(pitcher["saves"])
        self.assertIsNone(pitcher["holds"])
        self.assertIsNone(pitcher["season_era"])
        self.assertEqual(pitcher["recent_appearances"][0]["pitches"], 12)
        self.assertIsNone(pitcher["recent_appearances"][0]["runs"])

    def test_malformed_record_is_reported_without_blocking_later_team(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            malformed = root / "20260720-HH-KIA" / "record.json"
            malformed.parent.mkdir()
            malformed.write_text("not-json", encoding="utf-8")
            valid = root / "20260721-NC-LG" / "record.json"
            valid.parent.mkdir()
            valid.write_text(json.dumps({"payload": {"result": {"recordData": {
                "pitchersBoxscore": {"away": [{
                    "name": "valid", "pcode": "P2", "gameCount": "4",
                    "s": "1", "hld": "2", "era": "2.50", "bf": "9", "r": "0",
                }], "home": []}
            }}}}), encoding="utf-8")

            ledger = build_bullpen_ledger(
                [malformed, valid], season=2026, cutoff=date(2026, 7, 23)
            )

        self.assertIn("P2", ledger["pitchers"])
        self.assertEqual(
            ledger["source_notes"]["issues"],
            [{
                "game_id": "20260720-HH-KIA",
                "source": "record.json",
                "reason": "malformed_record",
            }],
        )

    def test_semantic_record_failures_are_retryable_and_game_isolated(self):
        malformed_payloads = (
            {},
            {
                "payload": {
                    "result": {
                        "recordData": {
                            "pitchersBoxscore": {
                                "away": [
                                    {
                                        "name": "bad numeric",
                                        "pcode": "P-BAD",
                                        "gameCount": "not-a-number",
                                    }
                                ],
                                "home": [],
                            }
                        }
                    }
                }
            },
            {
                "payload": {
                    "result": {
                        "recordData": {
                            "pitchersBoxscore": {
                                "away": {"wrong": "shape"},
                                "home": [],
                            }
                        }
                    }
                }
            },
            {
                "payload": {
                    "result": {
                        "recordData": {
                            "pitchersBoxscore": {
                                "away": [{}],
                                "home": [],
                            }
                        }
                    }
                }
            },
        )
        for malformed_payload in malformed_payloads:
            with self.subTest(payload=malformed_payload), TemporaryDirectory() as raw:
                root = Path(raw)
                malformed = root / "20260720-HH-KIA" / "record.json"
                malformed.parent.mkdir()
                malformed.write_text(
                    json.dumps(malformed_payload), encoding="utf-8"
                )
                valid = root / "20260721-NC-LG" / "record.json"
                valid.parent.mkdir()
                valid.write_text(
                    json.dumps(self._record_payload("P-VALID")),
                    encoding="utf-8",
                )

                ledger = build_bullpen_ledger(
                    [malformed, valid],
                    season=2026,
                    cutoff=date(2026, 7, 23),
                )

                self.assertNotIn(
                    "20260720-HH-KIA",
                    ledger["processed_game_ids"],
                )
                self.assertIn(
                    "20260721-NC-LG",
                    ledger["processed_game_ids"],
                )
                self.assertIn("P-VALID", ledger["pitchers"])
                self.assertEqual(
                    ledger["source_notes"]["issues"],
                    [
                        {
                            "game_id": "20260720-HH-KIA",
                            "source": "record.json",
                            "reason": "malformed_record",
                        }
                    ],
                )

    def test_semantically_invalid_record_is_accepted_after_correction(self):
        with TemporaryDirectory() as raw:
            path = Path(raw) / "20260721-HH-KIA" / "record.json"
            path.parent.mkdir()
            path.write_text("{}", encoding="utf-8")
            existing = {
                "schema_version": "bullpen-ledger.v1",
                "season": 2026,
                "through_date": "2026-07-20",
                "processed_game_ids": [],
                "source_notes": {
                    "pitch_count_field": "Naver pitchersBoxscore.bf",
                    "blank_numeric_policy": "null_at_collection_boundary",
                    "issues": [],
                },
                "teams": {},
                "pitchers": {},
            }

            malformed = update_bullpen_ledger(
                existing, [path], cutoff=date(2026, 7, 23)
            )
            path.write_text(
                json.dumps(self._record_payload("P-CORRECTED")),
                encoding="utf-8",
            )
            corrected = update_bullpen_ledger(
                malformed, [path], cutoff=date(2026, 7, 23)
            )

        self.assertNotIn(
            "20260721-HH-KIA", malformed["processed_game_ids"]
        )
        self.assertIn(
            "20260721-HH-KIA", corrected["processed_game_ids"]
        )
        self.assertIn("P-CORRECTED", corrected["pitchers"])
        self.assertEqual(corrected["source_notes"]["issues"], [])

    def test_incremental_update_preserves_malformed_record_issue(self):
        with TemporaryDirectory() as raw:
            path = Path(raw) / "20260721-HH-KIA" / "record.json"
            path.parent.mkdir()
            path.write_text("not-json", encoding="utf-8")
            existing = {
                "schema_version": "bullpen-ledger.v1",
                "season": 2026,
                "through_date": "2026-07-20",
                "processed_game_ids": [],
                "source_notes": {
                    "pitch_count_field": "Naver pitchersBoxscore.bf",
                    "blank_numeric_policy": "null_at_collection_boundary",
                    "issues": [],
                },
                "teams": {},
                "pitchers": {},
            }

            updated = update_bullpen_ledger(
                existing, [path], cutoff=date(2026, 7, 23)
            )

        self.assertEqual(
            updated["source_notes"]["issues"],
            [{
                "game_id": "20260721-HH-KIA",
                "source": "record.json",
                "reason": "malformed_record",
            }],
        )

    def test_malformed_record_is_ingested_after_source_is_corrected(self):
        with TemporaryDirectory() as raw:
            path = Path(raw) / "20260721-HH-KIA" / "record.json"
            path.parent.mkdir()
            path.write_text("not-json", encoding="utf-8")
            existing = {
                "schema_version": "bullpen-ledger.v1",
                "season": 2026,
                "through_date": "2026-07-20",
                "processed_game_ids": [],
                "source_notes": {
                    "pitch_count_field": "Naver pitchersBoxscore.bf",
                    "blank_numeric_policy": "null_at_collection_boundary",
                    "issues": [],
                },
                "teams": {},
                "pitchers": {},
            }

            malformed = update_bullpen_ledger(
                existing, [path], cutoff=date(2026, 7, 23)
            )
            path.write_text(json.dumps({
                "payload": {"result": {"recordData": {
                    "pitchersBoxscore": {
                        "away": [{
                            "name": "corrected",
                            "pcode": "P-CORRECTED",
                            "gameCount": "5",
                            "s": "1",
                            "hld": "2",
                            "era": "2.70",
                            "bf": "13",
                            "r": "0",
                        }],
                        "home": [],
                    },
                }}},
            }), encoding="utf-8")
            corrected = update_bullpen_ledger(
                malformed, [path], cutoff=date(2026, 7, 23)
            )

        self.assertNotIn(
            "20260721-HH-KIA", malformed["processed_game_ids"]
        )
        self.assertIn(
            "20260721-HH-KIA", corrected["processed_game_ids"]
        )
        self.assertIn("P-CORRECTED", corrected["pitchers"])

    def test_unexpected_reader_error_is_not_swallowed(self):
        with TemporaryDirectory() as raw:
            path = Path(raw) / "20260721-HH-KIA" / "record.json"
            path.parent.mkdir()
            path.write_text("{}", encoding="utf-8")
            with patch(
                "analysis_tools.pregame_pipeline.bullpen.read_strict_json",
                side_effect=RuntimeError("programmer error"),
            ):
                with self.assertRaisesRegex(RuntimeError, "programmer error"):
                    build_bullpen_ledger(
                        [path], season=2026, cutoff=date(2026, 7, 23)
                    )

    def test_empty_current_roster_uses_latest_official_team_roster(self):
        ledger = {
            "teams": {"HH": {"latest_roster_player_ids": ["P1"]}},
            "pitchers": {"P1": {
                "name": "\ub9c8\ubb34\ub9ac", "team_id": "HH", "appearances": 40,
                "saves": 18, "holds": 0, "source_tier": "S",
                "recent_appearances": [{"game_date": "2026-07-22", "pitches": 14}],
            }},
        }
        profile = build_team_bullpen_profile(
            team_id="HH", current_roster=[], ledger=ledger,
            effective_date=date(2026, 7, 22),
        )
        self.assertEqual(profile["roster_source"], "latest_official")
        self.assertEqual(profile["relievers"][0]["role_tier"], "core")

    def test_processed_game_is_not_parsed_again(self):
        with TemporaryDirectory() as raw:
            path = Path(raw) / "20260722-HH-KIA" / "record.json"
            path.parent.mkdir()
            path.write_text("not-json", encoding="utf-8")
            existing = {
                "schema_version": "bullpen-ledger.v1",
                "season": 2026,
                "through_date": "2026-07-22",
                "processed_game_ids": ["20260722-HH-KIA"],
                "source_notes": {},
                "teams": {},
                "pitchers": {},
            }
            updated = update_bullpen_ledger(
                existing, [path], cutoff=date(2026, 7, 23)
            )
        self.assertEqual(updated, existing)

    def test_doubleheader_appearances_survive_incremental_merge(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            paths = []
            for game_id, pitches in (
                ("20260721-HH-KIA-1", "11"),
                ("20260721-HH-KIA-2", "17"),
            ):
                path = root / game_id / "record.json"
                path.parent.mkdir()
                path.write_text(json.dumps({"payload": {"result": {"recordData": {
                    "pitchersBoxscore": {"away": [{
                        "name": "doubleheader", "pcode": "P1", "gameCount": "20",
                        "s": "2", "hld": "3", "era": "3.10",
                        "bf": pitches, "r": "0",
                    }], "home": []}
                }}}}), encoding="utf-8")
                paths.append(path)

            existing = build_bullpen_ledger(
                paths[:1], season=2026, cutoff=date(2026, 7, 23)
            )
            updated = update_bullpen_ledger(
                existing, paths, cutoff=date(2026, 7, 23)
            )

        appearances = updated["pitchers"]["P1"]["recent_appearances"]
        self.assertEqual(
            [(row["game_id"], row["pitches"]) for row in appearances],
            [
                ("20260721-HH-KIA-1", 11),
                ("20260721-HH-KIA-2", 17),
            ],
        )
        self.assertEqual(updated["pitchers"]["P1"]["consecutive_days"], 1)

    def test_initial_build_keeps_latest_roster_across_path_ordering(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            records = []
            for source_root, game_id, player_id in (
                ("a", "20260722-HH-KIA", "P-NEW"),
                ("z", "20260721-HH-NC", "P-OLD"),
            ):
                path = root / source_root / game_id / "record.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({"payload": {"result": {"recordData": {
                    "pitchersBoxscore": {"away": [{
                        "name": player_id,
                        "pcode": player_id,
                        "gameCount": "1",
                        "s": "0",
                        "hld": "0",
                        "era": "0.00",
                        "bf": "10",
                        "r": "0",
                    }], "home": []}
                }}}}), encoding="utf-8")
                records.append(path)

            ledger = build_bullpen_ledger(
                records, season=2026, cutoff=date(2026, 7, 23)
            )

        self.assertEqual(
            ledger["teams"]["HH"],
            {
                "latest_roster_player_ids": ["P-NEW"],
                "roster_game_date": "2026-07-22",
            },
        )

    @staticmethod
    def _record_payload(player_id):
        return {
            "payload": {
                "result": {
                    "recordData": {
                        "pitchersBoxscore": {
                            "away": [
                                {
                                    "name": player_id,
                                    "pcode": player_id,
                                    "gameCount": "5",
                                    "s": "1",
                                    "hld": "2",
                                    "era": "2.70",
                                    "bf": "13",
                                    "r": "0",
                                }
                            ],
                            "home": [],
                        }
                    }
                }
            }
        }


if __name__ == "__main__":
    unittest.main()
