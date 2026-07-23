import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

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
                    "s": "", "era": "", "bf": "12", "r": "",
                }], "home": []}
            }}}}), encoding="utf-8")
            ledger = build_bullpen_ledger(
                [path], season=2026, cutoff=date(2026, 7, 23)
            )
        self.assertEqual(ledger["pitchers"]["P1"]["recent_appearances"][0]["pitches"], 12)
        self.assertIsNone(ledger["pitchers"]["P1"]["season_era"])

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


if __name__ == "__main__":
    unittest.main()
