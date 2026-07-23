from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from analysis_tools.pregame_pipeline.orchestrator import (
    PipelineOptions,
    finalize_day,
    prepare_day,
)
from analysis_tools.pregame_pipeline.prepared_cache import (
    canonical_json_bytes,
)


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = (
    ROOT / "tests" / "pregame_pipeline" / "fixtures" / "2026-07-23"
)
GAME_DATE = date(2026, 7, 23)
FIRST_PITCH = "2026-07-23T18:30:00+09:00"


class NoRefresh:
    def refresh(self, **_kwargs):
        raise AssertionError("bounded local fixture must not refresh sources")


class RealLocalJuly23IntegrationTest(unittest.TestCase):
    def test_offline_frozen_sources_project_four_completed_games(self):
        with TemporaryDirectory() as raw:
            repository_root = Path(raw)
            expected_path, final_path = self._write_lineups(repository_root)
            self._write_frozen_sources(repository_root)
            self._write_raw_response_evidence(repository_root)
            self._write_response_envelopes(repository_root)
            self._write_exact_bullpen_usage(repository_root)
            options = PipelineOptions(
                repository_root=repository_root,
                game_date=GAME_DATE,
                lineup_path=None,
                expected_lineup_path=expected_path,
                v1_root=None,
                fitted_path=(
                    ROOT
                    / "tests"
                    / "fixtures"
                    / "model_v2"
                    / "live_slate"
                    / "fitted.json"
                ),
                config_path=ROOT / "config" / "model_v2.yaml",
                verify_full_recompute=True,
                targeted_refresher=NoRefresh(),
            )

            prepared = prepare_day(options)
            finalized = finalize_day(
                PipelineOptions(
                    **{
                        **options.__dict__,
                        "lineup_path": final_path,
                    }
                )
            )

            self.assertEqual(
                prepared.metrics["visual_player_recomputes"], 0
            )
            self.assertEqual(finalized.status, "v1_input_required")
            self.assertEqual(
                finalized.counts,
                {"completed": 4, "blocked": 0, "partial": 0},
            )
            self.assertEqual(finalized.parity["status"], "passed")
            self.assertEqual(
                finalized.metrics["parity_response_recomputes"], 62
            )
            self.assertEqual(
                finalized.metrics["cache"]["response_reads"], 0
            )
            self.assertEqual(finalized.v2_counts["projected"], 4)
            self.assertEqual(finalized.v2_counts["blocked"], 0)
            self.assertEqual(finalized.metrics["targeted_refreshes"], [])
            self.assertNotIn("20260723-OB-KT", finalized.games)

    def _write_raw_response_evidence(self, root):
        payload = self._fixture("raw-response.json")
        payload["source_kind"] = "visual_batter"
        self._write_json(
            root
            / "data"
            / "pregame"
            / GAME_DATE.isoformat()
            / "sources"
            / "visual-raw-response.json",
            payload,
        )

    def _write_lineups(self, root):
        fixture = self._fixture("lineups.json")
        contexts = {
            row["game_id"]: row["context"]
            for row in self._fixture("game-context.json")["games"]
        }
        games = []
        for row in fixture["games"]:
            games.append(
                {
                    "game_id": row["game_id"],
                    "away": row["away_team_id"],
                    "home": row["home_team_id"],
                    "away_starter": {
                        "player_id": row["away_starter"]["player_id"],
                        "name": row["away_starter"]["name"],
                        "hand": row["away_starter"]["handedness"],
                    },
                    "home_starter": {
                        "player_id": row["home_starter"]["player_id"],
                        "name": row["home_starter"]["name"],
                        "hand": row["home_starter"]["handedness"],
                    },
                    "away_lineup": [
                        self._lineup_player(player)
                        for player in row["away_lineup"]["players"]
                    ],
                    "home_lineup": [
                        self._lineup_player(player)
                        for player in row["home_lineup"]["players"]
                    ],
                    "first_pitch": "18:30",
                    "venue": contexts[row["game_id"]]["venue_id"],
                }
            )
        expected_path = root / "expected-lineups.json"
        final_path = root / "confirmed-lineups.json"
        self._write_json(
            expected_path,
            {
                "schema_version": "kbo-expected-lineups.v1",
                "game_date": GAME_DATE.isoformat(),
                "phase": "EXPECTED",
                "generated_at": "2026-07-23T00:00:00+09:00",
                "games": games,
            },
        )
        final_games = deepcopy(games)
        for game in final_games:
            game.pop("first_pitch")
            game.pop("venue")
        self._write_json(
            final_path,
            {
                "schema_version": "kbo-confirmed-lineups.v1",
                "game_date": GAME_DATE.isoformat(),
                "captured_at": "2026-07-23T17:36:17+09:00",
                "games": final_games,
            },
        )
        return expected_path, final_path

    def _write_frozen_sources(self, root):
        bundle_root = (
            root / "data" / "pregame" / GAME_DATE.isoformat() / "v2-input"
        )
        bundle_root.mkdir(parents=True)
        payloads = {
            "final-snapshot.json": self._fixture("lineups.json"),
            "baseball-evidence.json": self._fixture(
                "baseball-evidence.json"
            ),
            "visual-response.json": self._fixture(
                "visual-response.json"
            ),
            "game-context.json": self._fixture("game-context.json"),
            "thresholds.json": self._fixture("thresholds.json"),
        }
        captures = {
            "final-snapshot.json": "2026-07-23T17:36:17+09:00",
            "baseball-evidence.json": "2026-07-23T18:04:46+09:00",
            "visual-response.json": "2026-07-23T14:43:37+09:00",
            "game-context.json": "2026-07-23T18:04:46+09:00",
            "thresholds.json": "2026-07-23T15:14:14+09:00",
        }
        kinds = {
            "final-snapshot.json": "final_snapshot",
            "baseball-evidence.json": "baseball_evidence",
            "visual-response.json": "visual_response",
            "game-context.json": "game_context",
            "thresholds.json": "market_thresholds",
        }
        sources = []
        for filename, payload in payloads.items():
            path = bundle_root / filename
            path.write_bytes(canonical_json_bytes(payload))
            digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
            sources.append(
                {
                    "source_id": filename,
                    "kind": kinds[filename],
                    "path": filename,
                    "sha256": digest,
                    "captured_at": captures[filename],
                    "game_id": None,
                }
            )
        self._write_json(
            bundle_root / "manifest.json",
            {
                "schema_version": "live-source-manifest.v1",
                "game_date": GAME_DATE.isoformat(),
                "phase": "FINAL",
                "generated_at": "2026-07-23T18:04:46+09:00",
                "final_snapshot_source_id": "final-snapshot.json",
                "sources": sources,
            },
        )

    def _write_response_envelopes(self, root):
        lineups = self._fixture("lineups.json")
        visual = {
            row["game_id"]: row
            for row in self._fixture("visual-response.json")["games"]
        }
        teams = {}
        for game in lineups["games"]:
            response_game = visual[game["game_id"]]
            for side in ("away", "home"):
                team_id = game[f"{side}_team_id"]
                lineup_players = game[f"{side}_lineup"]["players"]
                response_players = response_game[side]["players"]
                response_ids = {
                    row["player_id"] for row in response_players
                }
                teams[team_id] = {
                    "game_id": game["game_id"],
                    "opposing_starter": game[
                        "home_starter" if side == "away" else "away_starter"
                    ],
                    "players": response_players,
                    "excluded_samples": [
                        {
                            "player_id": row["player_id"],
                            "name": row["name"],
                            "reason": "approved_frozen_sample_exclusion",
                        }
                        for row in lineup_players
                        if row["player_id"] not in response_ids
                    ],
                }
        expected_path = (
            root
            / "cache"
            / "visualbaseball"
            / GAME_DATE.isoformat()
            / "prelineup"
            / "expected_response.json"
        )
        self._write_json(
            expected_path,
            {
                "schema_version": "visual-response-expected.v3",
                "game_date": GAME_DATE.isoformat(),
                "phase": "EXPECTED",
                "teams": teams,
            },
        )
        timestamp = datetime.fromisoformat(
            "2026-07-23T14:43:37+09:00"
        ).timestamp()
        os.utime(expected_path, (timestamp, timestamp))
        confirmed_path = (
            root
            / "data"
            / "pregame"
            / GAME_DATE.isoformat()
            / "derived"
            / "confirmed-visual-response.json"
        )
        self._write_json(
            confirmed_path,
            {
                "schema_version": "kbo-confirmed-visual-response.v1",
                "game_date": GAME_DATE.isoformat(),
                "observed_at": "2026-07-23T14:43:37+09:00",
                "teams": teams,
            },
        )
        raw_starters = {}
        for game in lineups["games"]:
            for side in ("away", "home"):
                starter = game[f"{side}_starter"]
                raw_starters[starter["player_id"]] = {
                    "expected_name": starter["name"],
                    "heading": starter["name"],
                    "pitch_summary_row": ["legacy display row"],
                }
        self._write_json(
            root
            / "cache"
            / "visualbaseball"
            / GAME_DATE.isoformat()
            / "prelineup"
            / "raw"
            / "today_starter_profiles.json",
            {
                "schema_version": "visualbaseball-starter-profiles.v1",
                "game_date": GAME_DATE.isoformat(),
                "captured_at": "2026-07-23T05:42:32.858Z",
                "starters": raw_starters,
            },
        )

    def _write_exact_bullpen_usage(self, root):
        baseball = self._fixture("baseball-evidence.json")
        teams = {}
        for game in baseball["games"]:
            for side in ("away", "home"):
                team_id = game[f"{side}_team_id"]
                relievers = []
                for row in game[side]["bullpen"]["relievers"]:
                    usage = {}
                    for appearance in row.get("recent_appearances", ()):
                        appearance_date = (
                            GAME_DATE
                            - timedelta(days=int(appearance["days_ago"]))
                        ).isoformat()
                        usage[appearance_date] = {
                            "pitches": appearance["pitches"],
                            "runs": appearance["runs"],
                        }
                    relievers.append(
                        {
                            "name": row["name"],
                            "tier": row["source_tier"],
                            "usage": usage,
                        }
                    )
                teams[team_id] = {"relievers": relievers}
        path = (
            root
            / "data"
            / "pregame"
            / GAME_DATE.isoformat()
            / "sources"
            / "team-bullpen.json"
        )
        self._write_json(
            path,
            {
                "schema_version": "kbo-bullpen-pregame.v2",
                "game_date": GAME_DATE.isoformat(),
                "through": "2026-07-22",
                "teams": teams,
            },
        )
        timestamp = datetime.fromisoformat(
            "2026-07-23T18:03:36+09:00"
        ).timestamp()
        os.utime(path, (timestamp, timestamp))

    @staticmethod
    def _lineup_player(row):
        return {
            key: row[key]
            for key in ("slot", "player_id", "name", "position")
        }

    @classmethod
    def _fixture(cls, filename):
        payload = json.loads(
            (FIXTURE_ROOT / filename).read_text(encoding="utf-8")
        )
        return cls._without_fixture_metadata(payload)

    @classmethod
    def _without_fixture_metadata(cls, value):
        if isinstance(value, dict):
            return {
                key: cls._without_fixture_metadata(item)
                for key, item in value.items()
                if not key.startswith("_fixture_")
            }
        if isinstance(value, list):
            return [cls._without_fixture_metadata(item) for item in value]
        return value

    @staticmethod
    def _write_json(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(canonical_json_bytes(payload))


if __name__ == "__main__":
    unittest.main()
