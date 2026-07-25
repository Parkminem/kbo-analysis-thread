import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from analysis_tools.pregame_operations import compiler as compiler_module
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
SOURCE_HASH = "sha256:" + "a" * 64
BETMAN_HASH = "sha256:" + "b" * 64
ODDSPORTAL_HASH = "sha256:" + "c" * 64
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
        "season": 2026,
        "observed_at": OBSERVED_AT,
        "pitch_avg": 0.275,
        "velocity_avg": 0.280,
    }


def starter_profile(starter, team_id, game_id):
    full_mix = [
        {
            "pitch_type": pitch_name,
            "usage": round(0.18 - index / 100, 3),
            "velocity_kph": 150.0 - index,
        }
        for index, pitch_name in enumerate(PITCH_TRANSLATIONS)
    ]
    return {
        "player_id": starter.player_id,
        "team_id": team_id,
        "name": starter.name,
        "handedness": starter.hand,
        "game_id": game_id,
        "observed_at": OBSERVED_AT,
        "full_pitch_mix": full_mix,
        "top_three_velocity_mix": deepcopy(full_mix[:3]),
    }


def source_provenance(source_kind):
    return {
        "selected_sources": [
            {
                "source_kind": source_kind,
                "path": f"upstream/{source_kind}/capture.json",
                "observed_at": OBSERVED_AT,
                "statistics_through": "2026-07-23",
                "content_hash": SOURCE_HASH,
                "freshness_status": "fresh",
            }
        ]
    }


def baseball_team(team, starter, game_id):
    profile = starter_profile(starter, team.team_id, game_id)
    return {
        "hitters": {
            "team_id": team.team_id,
            "generated_at": OBSERVED_AT,
            "players": [
                {
                    "player_id": player.player_id,
                    "team_id": team.team_id,
                    "name": player.name,
                    "slot": player.slot,
                    "updated_at": OBSERVED_AT,
                }
                for player in team.players
            ],
        },
        "starter": {
            "identity": {
                "player_id": starter.player_id,
                "team_id": team.team_id,
                "name": starter.name,
                "handedness": starter.hand,
            },
            "profile": profile,
        },
        "bullpen": {
            "team_id": team.team_id,
            "effective_date": OBSERVED_AT,
            "relievers": [],
        },
        "batting_cycle": {
            "team_id": team.team_id,
            "as_of": OBSERVED_AT,
            "overall": {
                "season": {"traffic": 0.320, "damage": 0.390},
                "windows": {},
            },
        },
    }


def baseball_game(game):
    return {
        "schema_version": "baseball-evidence.v1",
        "game_id": game.game_id,
        "away_team_id": game.away.team_id,
        "home_team_id": game.home.team_id,
        "away": baseball_team(
            game.away,
            game.away_starter,
            game.game_id,
        ),
        "home": baseball_team(
            game.home,
            game.home_starter,
            game.game_id,
        ),
    }


def market_game(game):
    fields = {
        "full_game_total": {
            "source_kind": "betman",
            "content_hash": BETMAN_HASH,
        },
        "first_five_total": {
            "source_kind": "betman",
            "content_hash": BETMAN_HASH,
        },
        "full_game_handicap": {
            "source_kind": "oddsportal",
            "content_hash": ODDSPORTAL_HASH,
        },
        "side": {
            "source_kind": "oddsportal",
            "content_hash": ODDSPORTAL_HASH,
        },
    }
    return {
        "schema_version": "market-thresholds.v1",
        "game_id": game.game_id,
        "away_team_id": game.away.team_id,
        "home_team_id": game.home.team_id,
        "thresholds": {
            "full_game_total": 8.5,
            "first_five_total": 4.5,
            "full_game_handicap": {
                "team_id": game.home.team_id,
                "line": -1.5,
            },
            "side": {"team_id": game.home.team_id},
        },
        "provenance": {
            "fetched_at": OBSERVED_AT,
            "prices_excluded_from_model": True,
            "fields": fields,
            "sources": {
                "betman": {
                    "fetched_at": OBSERVED_AT,
                    "content_hash": BETMAN_HASH,
                },
                "oddsportal": {
                    "fetched_at": OBSERVED_AT,
                    "content_hash": ODDSPORTAL_HASH,
                },
            },
        },
    }


def context_game(game):
    return {
        "schema_version": "game-context.v1",
        "game_id": game.game_id,
        "away_team_id": game.away.team_id,
        "home_team_id": game.home.team_id,
        "context": {
            "venue_id": game.venue,
            "roof_state": "open",
            "first_pitch": game.scheduled_first_pitch.isoformat(),
            "park_factor": {
                "version": "park-factor.v1",
                "effective_at": OBSERVED_AT,
                "traffic_multiplier": 1.0,
                "xbh_multiplier": 1.0,
                "hr_multiplier": 1.0,
            },
            "weather": {
                "captured_at": OBSERVED_AT,
                "temperature_c": 27.0,
            },
            "source_timestamps": {
                "park_factor": OBSERVED_AT,
                "weather": OBSERVED_AT,
            },
            "source_hashes": [SOURCE_HASH],
        },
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
            starter.player_id: starter_profile(
                starter,
                team.team_id,
                game.game_id,
            )
            for game in slate.games
            for team, starter in (
                (game.away, game.away_starter),
                (game.home, game.home_starter),
            )
        }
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
                "games": [baseball_game(game) for game in slate.games],
                "source_provenance": source_provenance("statiz"),
            },
            market_thresholds={
                "schema_version": "market-thresholds-bundle.v1",
                "game_date": GAME_DATE.isoformat(),
                "observed_at": OBSERVED_AT,
                "games": [market_game(game) for game in slate.games],
                "source_provenance": source_provenance("market"),
            },
            game_context={
                "schema_version": "game-context-bundle.v1",
                "game_date": GAME_DATE.isoformat(),
                "observed_at": OBSERVED_AT,
                "games": [context_game(game) for game in slate.games],
                "source_provenance": source_provenance("park_weather"),
            },
            approved_exclusions=tuple(external_exclusions),
        )

    def assert_rejected_before_writes(self, inputs, message, case):
        repository_root = self.repository_root / case
        invalid = replace(inputs, repository_root=repository_root)
        with self.assertRaisesRegex((TypeError, ValueError), message):
            compile_operation_sources(invalid)
        self.assertFalse(
            (
                repository_root
                / "data"
                / "pregame"
                / GAME_DATE.isoformat()
                / "sources"
            ).exists()
        )

    def source_root(self, repository_root=None):
        return (
            (repository_root or self.repository_root)
            / "data"
            / "pregame"
            / GAME_DATE.isoformat()
            / "sources"
        )

    def source_bytes(self, root):
        return {
            path.name: path.read_bytes()
            for path in sorted(root.iterdir())
            if path.is_file()
        }

    def changed_inputs(self):
        inputs = self.inputs()
        inputs.starter_profiles["SP1"]["full_pitch_mix"][0]["usage"] = 0.99
        inputs.baseball_evidence["games"][0]["away"]["hitters"][
            "revision"
        ] = "replacement"
        inputs.market_thresholds["games"][0]["thresholds"][
            "full_game_total"
        ] = 9.5
        inputs.game_context["games"][0]["context"]["weather"][
            "temperature_c"
        ] = 28.0
        return inputs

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

    def test_package_hash_covers_nonvisual_compiled_documents(self):
        original = compile_operation_sources(self.inputs())
        changed_inputs = self.inputs()
        changed_inputs.market_thresholds["games"][0]["thresholds"][
            "full_game_total"
        ] = 9.5

        changed = compile_operation_sources(changed_inputs)

        self.assertEqual(changed.content_hash, original.content_hash)
        self.assertNotEqual(changed.package_hash, original.package_hash)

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

    def test_raw_observed_at_includes_later_starter_evidence(self):
        inputs = self.inputs()
        inputs.starter_profiles["SP1"]["observed_at"] = (
            "2026-07-24T17:45:00+09:00"
        )

        raw = json.loads(
            compile_operation_sources(inputs).raw_response_path.read_text()
        )

        self.assertEqual(raw["observed_at"], "2026-07-24T17:45:00+09:00")
        self.assertEqual(
            raw["starters"]["SP1"]["observed_at"],
            "2026-07-24T17:45:00+09:00",
        )
        self.assertEqual(raw["starters"]["SP1"]["game_id"], "G0")

    def test_rejects_unbound_or_noncausal_starter_observation(self):
        cases = {
            "missing": (None, "starter observed_at is required"),
            "naive": (
                "2026-07-24T17:00:00",
                "starter observed_at must be timezone-aware",
            ),
            "late": (
                "2026-07-24T18:30:00+09:00",
                "starter observed_at must be strictly before first pitch",
            ),
        }
        for case, (observed_at, message) in cases.items():
            with self.subTest(case=case):
                inputs = self.inputs()
                if observed_at is None:
                    inputs.starter_profiles["SP1"].pop("observed_at")
                else:
                    inputs.starter_profiles["SP1"]["observed_at"] = observed_at
                self.assert_rejected_before_writes(
                    inputs,
                    message,
                    f"starter-observed-{case}",
                )

        inputs = self.inputs()
        inputs.starter_profiles["SP1"]["game_id"] = "G1"
        self.assert_rejected_before_writes(
            inputs,
            "starter game_id mismatch: SP1",
            "starter-game",
        )

    def test_rejects_every_canonical_starter_identity_mismatch(self):
        mismatches = {
            "player_id": "SP-WRONG",
            "team_id": "TEAM-WRONG",
            "name": "Wrong Starter",
            "handedness": "L",
        }
        for field, value in mismatches.items():
            with self.subTest(field=field):
                inputs = self.inputs()
                inputs.starter_profiles["SP1"][field] = value
                self.assert_rejected_before_writes(
                    inputs,
                    f"starter {field} mismatch: SP1",
                    f"starter-{field}",
                )

    def test_rejects_nested_source_scope_schema_and_required_lanes(self):
        cases = (
            (
                "baseball-schema",
                "baseball_evidence",
                lambda document: document["games"][0].__setitem__(
                    "schema_version",
                    "baseball-evidence.v0",
                ),
                "baseball_evidence game schema mismatch: G0",
            ),
            (
                "market-lane",
                "market_thresholds",
                lambda document: document["games"][0].pop("thresholds"),
                "market_thresholds thresholds must be a mapping: G0",
            ),
            (
                "context-lane",
                "game_context",
                lambda document: document["games"][0].pop("context"),
                "game_context context must be a mapping: G0",
            ),
            (
                "baseball-home",
                "baseball_evidence",
                lambda document: document["games"][0].pop("home"),
                "baseball_evidence home must be a mapping: G0",
            ),
        )
        for case, attribute, mutate, message in cases:
            with self.subTest(case=case):
                inputs = self.inputs()
                mutate(getattr(inputs, attribute))
                self.assert_rejected_before_writes(
                    inputs,
                    message,
                    case,
                )

    def test_rejects_nested_source_identity_mismatches(self):
        cases = (
            (
                "baseball-root",
                "baseball_evidence",
                lambda document: document["games"][0].__setitem__(
                    "away_team_id",
                    "WRONG",
                ),
                "baseball_evidence away_team_id mismatch: G0",
            ),
            (
                "baseball-lane",
                "baseball_evidence",
                lambda document: document["games"][0]["away"][
                    "hitters"
                ].__setitem__("team_id", "WRONG"),
                "baseball_evidence away hitters team_id mismatch: G0",
            ),
            (
                "market-root",
                "market_thresholds",
                lambda document: document["games"][0].__setitem__(
                    "home_team_id",
                    "WRONG",
                ),
                "market_thresholds home_team_id mismatch: G0",
            ),
            (
                "context-root",
                "game_context",
                lambda document: document["games"][0].__setitem__(
                    "away_team_id",
                    "WRONG",
                ),
                "game_context away_team_id mismatch: G0",
            ),
        )
        for case, attribute, mutate, message in cases:
            with self.subTest(case=case):
                inputs = self.inputs()
                mutate(getattr(inputs, attribute))
                self.assert_rejected_before_writes(
                    inputs,
                    message,
                    case,
                )

    def test_rejects_noncausal_source_provenance(self):
        cases = (
            (
                "naive-root",
                "baseball_evidence",
                lambda document: document.__setitem__(
                    "observed_at",
                    "2026-07-24T16:00:00",
                ),
                "baseball_evidence observed_at must be timezone-aware",
            ),
            (
                "late-provenance",
                "market_thresholds",
                lambda document: document["source_provenance"][
                    "selected_sources"
                ][0].__setitem__(
                    "observed_at",
                    "2026-07-24T18:30:00+09:00",
                ),
                "market_thresholds nested observed_at must be strictly before",
            ),
            (
                "late-context",
                "game_context",
                lambda document: document["games"][0]["context"][
                    "weather"
                ].__setitem__(
                    "captured_at",
                    "2026-07-24T18:30:00+09:00",
                ),
                "game_context nested captured_at must be strictly before",
            ),
        )
        for case, attribute, mutate, message in cases:
            with self.subTest(case=case):
                inputs = self.inputs()
                mutate(getattr(inputs, attribute))
                self.assert_rejected_before_writes(
                    inputs,
                    message,
                    case,
                )

    def test_rejects_naive_equal_or_post_pitch_effective_at_recursively(self):
        cases = (
            (
                "naive",
                "2026-07-24T18:00:00",
                "game_context nested effective_at must be timezone-aware",
            ),
            (
                "equal",
                "2026-07-24T18:30:00+09:00",
                "game_context nested effective_at must be strictly before",
            ),
            (
                "post-pitch",
                "2026-07-24T18:30:01+09:00",
                "game_context nested effective_at must be strictly before",
            ),
        )
        for case, effective_at, message in cases:
            with self.subTest(case=case):
                inputs = self.inputs()
                inputs.game_context["games"][0]["context"]["park_factor"][
                    "effective_at"
                ] = effective_at
                self.assert_rejected_before_writes(
                    inputs,
                    message,
                    f"park-factor-effective-at-{case}",
                )

    def test_serialization_failure_leaves_no_source_package(self):
        invalid_json = self.inputs()
        invalid_json.game_context["games"][0]["context"]["unsupported"] = (
            object()
        )
        invalid_root = self.repository_root / "invalid-json"
        with self.assertRaises((TypeError, ValueError)):
            compile_operation_sources(
                replace(invalid_json, repository_root=invalid_root)
            )
        self.assertFalse(self.source_root(invalid_root).exists())

    def test_nonfinite_json_failure_leaves_no_source_package(self):
        nonfinite = self.inputs()
        nonfinite.game_context["games"][0]["context"]["weather"][
            "humidity_pct"
        ] = float("nan")
        nonfinite_root = self.repository_root / "nonfinite-json"
        with self.assertRaisesRegex(ValueError, "numbers must be finite"):
            compile_operation_sources(
                replace(nonfinite, repository_root=nonfinite_root)
            )
        self.assertFalse(self.source_root(nonfinite_root).exists())

    def test_oversized_json_failure_leaves_no_source_package(self):
        oversized = self.inputs()
        oversized.game_context["games"][0]["context"]["oversized"] = (
            "x" * (16 * 1024 * 1024)
        )
        oversized_root = self.repository_root / "oversized-json"
        with self.assertRaisesRegex(ValueError, "exceeds size limit"):
            compile_operation_sources(
                replace(oversized, repository_root=oversized_root)
            )
        self.assertFalse(self.source_root(oversized_root).exists())

    def test_write_failure_leaves_no_new_or_partial_source_package(self):
        inputs = self.inputs()
        original_replace = compiler_module.atomic_replace
        calls = 0

        def fail_third_write(path, data):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("injected source write failure")
            return original_replace(path, data)

        with (
            patch.object(
                compiler_module,
                "atomic_replace",
                side_effect=fail_third_write,
            ),
            self.assertRaisesRegex(OSError, "injected source write failure"),
        ):
            compile_operation_sources(inputs)

        self.assertFalse(self.source_root().exists())

    def test_failed_replacement_preserves_prior_complete_source_package(self):
        compile_operation_sources(self.inputs())
        root = self.source_root()
        prior = self.source_bytes(root)
        original_replace = compiler_module.atomic_replace
        calls = 0

        def fail_third_write(path, data):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("injected replacement write failure")
            return original_replace(path, data)

        with (
            patch.object(
                compiler_module,
                "atomic_replace",
                side_effect=fail_third_write,
            ),
            self.assertRaisesRegex(OSError, "injected replacement write failure"),
        ):
            compile_operation_sources(self.changed_inputs())

        self.assertEqual(self.source_bytes(root), prior)

    def test_failed_directory_promotion_rolls_back_prior_complete_package(self):
        compile_operation_sources(self.inputs())
        root = self.source_root()
        prior = self.source_bytes(root)
        replacements = 0

        def fail_new_package_promotion(source, destination):
            nonlocal replacements
            replacements += 1
            if replacements == 2:
                raise OSError("injected directory promotion failure")
            Path(source).replace(destination)

        with (
            patch.object(
                compiler_module,
                "_replace_directory",
                side_effect=fail_new_package_promotion,
                create=True,
            ),
            self.assertRaisesRegex(
                OSError,
                "injected directory promotion failure",
            ),
        ):
            compile_operation_sources(self.changed_inputs())

        self.assertEqual(self.source_bytes(root), prior)
        self.assertEqual(list(root.parent.glob(".sources.*")), [])

    def test_parent_fsync_failure_restores_prior_package_and_cleans_hidden_paths(
        self,
    ):
        compile_operation_sources(self.inputs())
        root = self.source_root()
        prior = self.source_bytes(root)
        original_fsync = compiler_module._fsync_directory
        failed_parent_fsync = False

        def fail_first_parent_fsync(path):
            nonlocal failed_parent_fsync
            if Path(path) == root.parent and not failed_parent_fsync:
                failed_parent_fsync = True
                raise OSError("injected promotion fsync failure")
            original_fsync(path)

        with (
            patch.object(
                compiler_module,
                "_fsync_directory",
                side_effect=fail_first_parent_fsync,
            ),
            self.assertRaisesRegex(
                OSError,
                "injected promotion fsync failure",
            ),
        ):
            compile_operation_sources(self.changed_inputs())

        self.assertEqual(self.source_bytes(root), prior)
        self.assertEqual(list(root.parent.glob(".sources.*")), [])

    def test_failed_promotion_fsync_and_rollback_preserve_recovery_backup(
        self,
    ):
        compile_operation_sources(self.inputs())
        root = self.source_root()
        prior = self.source_bytes(root)
        original_replace = compiler_module._replace_directory
        original_fsync = compiler_module._fsync_directory
        replacements = 0
        failed_parent_fsync = False

        def fail_rollback_rename(source, destination):
            nonlocal replacements
            replacements += 1
            if replacements == 3:
                raise OSError("injected rollback rename failure")
            original_replace(source, destination)

        def fail_first_parent_fsync(path):
            nonlocal failed_parent_fsync
            if Path(path) == root.parent and not failed_parent_fsync:
                failed_parent_fsync = True
                raise OSError("injected promotion fsync failure")
            original_fsync(path)

        with (
            patch.object(
                compiler_module,
                "_replace_directory",
                side_effect=fail_rollback_rename,
            ),
            patch.object(
                compiler_module,
                "_fsync_directory",
                side_effect=fail_first_parent_fsync,
            ),
            self.assertRaises(Exception) as caught,
        ):
            compile_operation_sources(self.changed_inputs())

        backups = list(root.parent.glob(".sources.*.backup"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(self.source_bytes(backups[0]), prior)
        self.assertIn(
            "prior source package restoration failed",
            str(caught.exception),
        )
        self.assertIn(str(backups[0]), str(caught.exception))

    def test_staging_cleanup_failure_is_reported_with_retained_path(self):
        inputs = self.inputs()
        original_replace = compiler_module.atomic_replace
        calls = 0

        def fail_third_write(path, data):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("injected source write failure")
            return original_replace(path, data)

        with (
            patch.object(
                compiler_module,
                "atomic_replace",
                side_effect=fail_third_write,
            ),
            patch.object(compiler_module.shutil, "rmtree", return_value=None),
            self.assertRaises(Exception) as caught,
        ):
            compile_operation_sources(inputs)

        staging = list(self.source_root().parent.glob(".sources.*.tmp"))
        self.assertEqual(len(staging), 1)
        self.assertIn("staging cleanup failed", str(caught.exception))
        self.assertIn(str(staging[0]), str(caught.exception))
        self.assertFalse(self.source_root().exists())

    def test_backup_cleanup_failure_preserves_promoted_package_and_backup(self):
        compile_operation_sources(self.inputs())
        root = self.source_root()
        prior = self.source_bytes(root)

        with (
            patch.object(compiler_module.shutil, "rmtree", return_value=None),
            self.assertRaises(RuntimeError) as caught,
        ):
            compile_operation_sources(self.changed_inputs())

        backups = list(root.parent.glob(".sources.*.backup"))
        self.assertEqual(len(backups), 1)
        self.assertNotEqual(self.source_bytes(root), prior)
        self.assertEqual(self.source_bytes(backups[0]), prior)
        self.assertIn("recovery backup cleanup failed", str(caught.exception))
        self.assertIn(str(root), str(caught.exception))
        self.assertIn(str(backups[0]), str(caught.exception))

    def test_successful_replacement_removes_all_hidden_publication_paths(self):
        compile_operation_sources(self.inputs())
        root = self.source_root()
        prior = self.source_bytes(root)

        compile_operation_sources(self.changed_inputs())

        self.assertNotEqual(self.source_bytes(root), prior)
        self.assertEqual(list(root.parent.glob(".sources.*")), [])

    def test_rejects_market_thresholds_outside_existing_source_policy(self):
        cases = (
            (
                "unsupported-handicap",
                lambda thresholds: thresholds["full_game_handicap"].__setitem__(
                    "line",
                    -2.5,
                ),
                r"only exact -1\.5 or \+1\.5 handicaps are supported",
            ),
            (
                "opposite-side",
                lambda thresholds: thresholds["side"].__setitem__(
                    "team_id",
                    "A0",
                ),
                "side and handicap priorities cannot select opposite teams",
            ),
            (
                "unknown-team",
                lambda thresholds: thresholds["full_game_handicap"].__setitem__(
                    "team_id",
                    "WRONG",
                ),
                "market threshold team_id mismatch: G0",
            ),
        )
        for case, mutate, message in cases:
            with self.subTest(case=case):
                inputs = self.inputs()
                mutate(inputs.market_thresholds["games"][0]["thresholds"])
                self.assert_rejected_before_writes(
                    inputs,
                    message,
                    f"market-{case}",
                )

    def test_requires_complete_field_level_market_authority(self):
        cases = (
            (
                "missing-threshold",
                lambda game: game["thresholds"].pop("first_five_total"),
                "market threshold fields are invalid",
            ),
            (
                "missing-authority",
                lambda game: game["provenance"]["fields"].pop(
                    "full_game_total"
                ),
                "market authority field set is invalid",
            ),
            (
                "wrong-source",
                lambda game: game["provenance"]["fields"][
                    "full_game_total"
                ].__setitem__("source_kind", "oddsportal"),
                "market authority source mismatch",
            ),
            (
                "wrong-hash",
                lambda game: game["provenance"]["fields"][
                    "full_game_total"
                ].__setitem__("content_hash", ODDSPORTAL_HASH),
                "market authority hash mismatch",
            ),
            (
                "price-injection",
                lambda game: game["thresholds"].__setitem__(
                    "moneyline_price", 1.82
                ),
                "market threshold fields are invalid",
            ),
            (
                "odds-injection",
                lambda game: game["thresholds"]["side"].__setitem__(
                    "odds", -120
                ),
                "market side fields are invalid",
            ),
        )
        for case, mutate, message in cases:
            with self.subTest(case=case):
                inputs = self.inputs()
                mutate(inputs.market_thresholds["games"][0])
                self.assert_rejected_before_writes(
                    inputs,
                    message,
                    f"market-authority-{case}",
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

    def test_compiles_game_bound_visual_source_failure_without_raw_parity(self):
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
        inputs = replace(
            inputs,
            reliable_player_ids=tuple(
                player_id
                for player_id in inputs.reliable_player_ids
                if player_id != "P1"
            ),
            visual_manifest=build_visual_manifest(
                profiles,
                player_game_ids=player_game_ids,
                game_first_pitches={
                    game.game_id: game.scheduled_first_pitch
                    for game in inputs.slate.games
                },
            ),
            visual_source_failures=(
                compiler_module.VisualSourceFailure(
                    player_id="P1",
                    game_ids=("G0",),
                    reason="raw_profile_unavailable",
                ),
            ),
        )

        result = compile_operation_sources(inputs)
        raw = json.loads(result.raw_response_path.read_text())

        self.assertNotIn("P1", raw["batters"])
        self.assertEqual(
            raw["source_failures"],
            [
                {
                    "player_id": "P1",
                    "game_ids": ["G0"],
                    "reason": "raw_profile_unavailable",
                }
            ],
        )

        invalid = replace(
            inputs,
            visual_source_failures=(
                compiler_module.VisualSourceFailure(
                    player_id="P1",
                    game_ids=("WRONG",),
                    reason="raw_profile_unavailable",
                ),
            ),
        )
        self.assert_rejected_before_writes(
            invalid,
            "Visual source failure game scope mismatch",
            "visual-failure-scope",
        )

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
