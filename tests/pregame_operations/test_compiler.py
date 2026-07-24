import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime
from pathlib import Path

from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.pregame_operations.compiler import (
    CompileInputs,
    compile_operation_sources,
)
from analysis_tools.pregame_operations.visual import build_visual_manifest
from analysis_tools.pregame_pipeline.contracts import (
    CanonicalGame,
    CanonicalPlayer,
    CanonicalSlate,
    CanonicalStarter,
    CanonicalTeamLineup,
)
from analysis_tools.pregame_pipeline.prepared_cache import canonical_json_bytes


GAME_DATE = date(2026, 7, 24)
OBSERVED_AT = "2026-07-24T16:00:00+09:00"
PITCH_TRANSLATIONS = {
    "포심": "fastball",
    "투심": "two_seam",
    "싱커": "sinker",
    "슬라이더": "slider",
    "스위퍼": "sweeper",
    "커터": "cutter",
    "체인지업": "changeup",
    "포크": "forkball",
    "커브": "curveball",
}


def raw_profile(player_id):
    return {
        "player_id": player_id,
        "name": f"Player {player_id}",
        "season": 2026,
        "observed_at": OBSERVED_AT,
        "stuffStats": [
            {
                "stuff": pitch_name,
                "total": 20 + index,
                "avg": round(0.200 + index / 100, 3),
            }
            for index, pitch_name in enumerate(PITCH_TRANSLATIONS)
        ],
        "velocityAvg": [
            {"label": "~120", "abs": 2, "avg": 0.200},
            {"label": "120~135", "abs": 4, "avg": 0.250},
            {"label": "135~150", "abs": 8, "avg": 0.300},
            {"label": "150+", "abs": 3, "avg": 0.333},
        ],
    }


def weighted_profile(player_id):
    return {
        "player_id": player_id,
        "observed_at": OBSERVED_AT,
        "pitch_avg": 0.275,
        "velocity_avg": 0.280,
    }


def starter_profile(player_id):
    full_mix = [
        {
            "pitch_type": pitch_name,
            "usage": round(0.18 - index / 100, 3),
            "velocity_kph": 150.0 - index,
        }
        for index, pitch_name in enumerate(PITCH_TRANSLATIONS)
    ]
    return {
        "player_id": player_id,
        "observed_at": OBSERVED_AT,
        "full_pitch_mix": full_mix,
        "top_three_velocity_mix": deepcopy(full_mix[:3]),
    }


def make_slate(game_date):
    games = []
    for index in range(5):
        away_id = f"A{index}"
        home_id = f"H{index}"
        game_id = f"G{index}"
        first_pitch = datetime.fromisoformat(
            f"{game_date.isoformat()}T18:{30 + index:02d}:00+09:00"
        )
        games.append(
            CanonicalGame(
                game_id=game_id,
                away=CanonicalTeamLineup(
                    away_id,
                    f"Away {index}",
                    True,
                    (
                        CanonicalPlayer(
                            1,
                            f"P{index * 2 + 1}",
                            f"Away Player {index}",
                            "CF",
                        ),
                    ),
                ),
                home=CanonicalTeamLineup(
                    home_id,
                    f"Home {index}",
                    True,
                    (
                        CanonicalPlayer(
                            1,
                            f"P{index * 2 + 2}",
                            f"Home Player {index}",
                            "CF",
                        ),
                    ),
                ),
                away_starter=CanonicalStarter(
                    f"SP{index * 2 + 1}",
                    f"Away Starter {index}",
                    "R",
                ),
                home_starter=CanonicalStarter(
                    f"SP{index * 2 + 2}",
                    f"Home Starter {index}",
                    "L",
                ),
                scheduled_first_pitch=first_pitch,
                venue=f"VENUE-{index}",
            )
        )
    return CanonicalSlate(
        game_date=game_date,
        phase="FINAL",
        captured_at=datetime.fromisoformat(
            f"{game_date.isoformat()}T17:00:00+09:00"
        ),
        games=tuple(games),
    )


class SourceCompilerTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.repository_root = Path(self.temporary.name)

    def inputs(self, *, excluded_player_id=None):
        slate = make_slate(GAME_DATE)
        player_game_ids = {}
        profiles = {}
        external_exclusions = []
        for game in slate.games:
            for team, opponent in (
                (game.away, game.home_starter),
                (game.home, game.away_starter),
            ):
                for player in team.players:
                    player_game_ids[player.player_id] = (game.game_id,)
                    if player.player_id == excluded_player_id:
                        external_exclusions.append(
                            {
                                "game_id": game.game_id,
                                "team_id": team.team_id,
                                "player_id": player.player_id,
                                "opponent_starter_id": opponent.player_id,
                                "reason": (
                                    "approved_frozen_sample_exclusion"
                                ),
                            }
                        )
                    else:
                        profiles[player.player_id] = raw_profile(
                            player.player_id
                        )
        first_pitches = {
            game.game_id: game.scheduled_first_pitch
            for game in slate.games
        }
        manifest_exclusions = {
            row["player_id"]: {
                "player_id": row["player_id"],
                "reason": row["reason"],
                "game_ids": [row["game_id"]],
            }
            for row in external_exclusions
        }
        manifest = build_visual_manifest(
            profiles,
            player_game_ids=player_game_ids,
            game_first_pitches=first_pitches,
            approved_exclusions=manifest_exclusions,
        )
        starter_profiles = {
            starter.player_id: starter_profile(starter.player_id)
            for game in slate.games
            for starter in (game.away_starter, game.home_starter)
        }
        game_ids = [game.game_id for game in slate.games]
        return CompileInputs(
            repository_root=self.repository_root,
            game_date=GAME_DATE,
            slate=slate,
            reliable_player_ids=tuple(sorted(profiles)),
            visual_manifest=manifest,
            starter_profiles=starter_profiles,
            baseball_evidence={
                "schema_version": "baseball-evidence-bundle.v1",
                "game_date": GAME_DATE.isoformat(),
                "observed_at": OBSERVED_AT,
                "games": [
                    {"game_id": game_id} for game_id in game_ids
                ],
            },
            market_thresholds={
                "schema_version": "market-thresholds-bundle.v1",
                "game_date": GAME_DATE.isoformat(),
                "observed_at": OBSERVED_AT,
                "games": [
                    {"game_id": game_id} for game_id in game_ids
                ],
            },
            game_context={
                "schema_version": "game-context-bundle.v1",
                "game_date": GAME_DATE.isoformat(),
                "observed_at": OBSERVED_AT,
                "games": [
                    {"game_id": game_id} for game_id in game_ids
                ],
            },
            approved_exclusions=tuple(external_exclusions),
        )

    def test_compiles_canonical_sources_under_input_date(self):
        inputs = self.inputs()

        result = compile_operation_sources(inputs)

        expected_root = (
            self.repository_root
            / "data"
            / "pregame"
            / GAME_DATE.isoformat()
            / "sources"
        )
        self.assertEqual(result.source_root, expected_root)
        raw = json.loads(result.raw_response_path.read_text())
        self.assertEqual(raw["schema_version"], "raw-response-evidence.v1")
        self.assertEqual(raw["source_kind"], "visual_batter")
        self.assertEqual(set(raw["batters"]), set(inputs.reliable_player_ids))
        self.assertEqual(len(raw["starters"]), 10)
        self.assertEqual(result.content_hash, canonical_json_hash(raw))
        self.assertEqual(
            result.raw_response_path.read_bytes(),
            canonical_json_bytes(raw),
        )

        emitted = {
            result.raw_response_path: "visual_batter",
            result.baseball_evidence_path: "frozen_baseball_evidence",
            result.market_path: "market",
            result.context_path: "park_weather",
        }
        for path, source_kind in emitted.items():
            with self.subTest(path=path):
                self.assertTrue(path.is_file())
                document = json.loads(path.read_text())
                self.assertEqual(document["source_kind"], source_kind)
                self.assertEqual(
                    path.read_bytes(),
                    canonical_json_bytes(document),
                )

        with self.assertRaises(FrozenInstanceError):
            result.source_root = Path("other")

    def test_translates_all_supported_korean_pitch_names(self):
        raw = json.loads(
            compile_operation_sources(self.inputs()).raw_response_path.read_text()
        )

        batter = raw["batters"]["P1"]
        self.assertEqual(
            [row["stuff"] for row in batter["stuffStats"]],
            list(PITCH_TRANSLATIONS.values()),
        )
        starter = raw["starters"]["SP1"]
        self.assertEqual(
            [row["pitch_type"] for row in starter["full_pitch_mix"]],
            list(PITCH_TRANSLATIONS.values()),
        )
        self.assertEqual(
            [
                row["pitch_type"]
                for row in starter["top_three_velocity_mix"]
            ],
            list(PITCH_TRANSLATIONS.values())[:3],
        )

    def test_rejects_weighted_only_player_before_pipeline_prepare(self):
        inputs = self.inputs()
        profiles = {
            player_id: (
                weighted_profile(player_id)
                if player_id == "P1"
                else raw_profile(player_id)
            )
            for player_id in inputs.reliable_player_ids
        }
        player_game_ids = {
            player.player_id: (game.game_id,)
            for game in inputs.slate.games
            for team in (game.away, game.home)
            for player in team.players
        }
        inputs.visual_manifest.clear()
        inputs.visual_manifest.update(
            build_visual_manifest(
                profiles,
                player_game_ids=player_game_ids,
                game_first_pitches={
                    game.game_id: game.scheduled_first_pitch
                    for game in inputs.slate.games
                },
            )
        )

        with self.assertRaisesRegex(
            ValueError,
            "raw Visual profile unavailable: P1",
        ):
            compile_operation_sources(inputs)

    def test_rejects_tampered_visual_manifest(self):
        inputs = self.inputs()
        inputs.visual_manifest["players"]["P1"]["status"] = "weighted_only"

        with self.assertRaisesRegex(ValueError, "manifest hash mismatch"):
            compile_operation_sources(inputs)

    def test_validates_manifest_before_consulting_exclusions(self):
        inputs = self.inputs()
        inputs.visual_manifest["approved_exclusions"]["P1"] = {
            "player_id": "P1",
            "reason": "operator_says_skip",
            "game_ids": ["G0"],
        }

        with self.assertRaisesRegex(ValueError, "manifest hash mismatch"):
            compile_operation_sources(inputs)

    def test_rejects_manifest_first_pitch_not_bound_to_slate(self):
        inputs = self.inputs()
        inputs.visual_manifest["game_first_pitches"]["G0"] = (
            "2026-07-24T19:30:00+09:00"
        )
        body = {
            key: value
            for key, value in inputs.visual_manifest.items()
            if key != "manifest_hash"
        }
        inputs.visual_manifest["manifest_hash"] = canonical_json_hash(body)

        with self.assertRaisesRegex(
            ValueError,
            "Visual first pitch mismatch: G0",
        ):
            compile_operation_sources(inputs)

    def test_compiles_only_strict_exclusions_bound_to_slate(self):
        inputs = self.inputs(excluded_player_id="P1")
        result = compile_operation_sources(inputs)
        raw = json.loads(result.raw_response_path.read_text())

        self.assertNotIn("P1", raw["batters"])
        self.assertEqual(
            raw["approved_exclusions"],
            list(inputs.approved_exclusions),
        )

        bad_exclusion = dict(inputs.approved_exclusions[0])
        bad_exclusion["opponent_starter_id"] = "WRONG"
        invalid = replace(inputs, approved_exclusions=(bad_exclusion,))
        with self.assertRaisesRegex(
            ValueError,
            "approved exclusion does not match canonical slate: P1",
        ):
            compile_operation_sources(invalid)

    def test_rejects_unrepresented_slate_player(self):
        inputs = self.inputs()
        incomplete = replace(
            inputs,
            reliable_player_ids=tuple(
                player_id
                for player_id in inputs.reliable_player_ids
                if player_id != "P1"
            ),
        )

        with self.assertRaisesRegex(
            ValueError,
            "Visual coverage mismatch",
        ):
            compile_operation_sources(incomplete)

    def test_rejects_input_date_that_differs_from_slate(self):
        inputs = self.inputs()

        with self.assertRaisesRegex(ValueError, "game date mismatch"):
            compile_operation_sources(
                replace(inputs, game_date=date(2026, 7, 25))
            )

    def test_production_compiler_contains_no_fixture_date(self):
        compiler_path = (
            Path(__file__).parents[2]
            / "analysis_tools"
            / "pregame_operations"
            / "compiler.py"
        )

        self.assertNotIn("2026-07-24", compiler_path.read_text())


if __name__ == "__main__":
    unittest.main()
