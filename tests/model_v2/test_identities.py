import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import analysis_tools.model_v2.identities as identities
from analysis_tools.model_v2.identities import (
    IdentityConflict,
    IdentityError,
    IdentityNotFound,
    IdentityRegistry,
)
from analysis_tools.model_v2.schemas import PregameArtifact
from tests.model_v2.test_schemas import minimal_pregame_payload


FIXTURE_PATH = (
    Path(__file__).parents[1] / "fixtures" / "model_v2" / "identity_registry.json"
)
PARK_ONE = "fixture-hanwha-park-jy-01"
PARK_TWO = "fixture-hanwha-park-jy-02"
GAME_ID = "20260714-LG-HH"


class IdentityRegistryTest(unittest.TestCase):
    def setUp(self):
        self.registry = IdentityRegistry.from_path(FIXTURE_PATH)

    def fixture_data(self):
        return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    def test_same_name_pitchers_are_ambiguous(self):
        with self.assertRaisesRegex(IdentityConflict, "multiple players"):
            self.registry.resolve_player("박준영")

    def test_team_and_external_id_resolve_the_intended_same_name_pitcher(self):
        resolved = self.registry.resolve_player(
            " 박준영 ",
            team_id="HH",
            role="pitcher",
            external_ids={"KBO": "fixture-kbo-hh-park-jy-02"},
        )
        self.assertEqual(resolved, PARK_TWO)

    def test_normalized_alias_and_latin_casefold_resolve(self):
        self.assertEqual(
            self.registry.resolve_player("박  준영", team_id="HH", role="pitcher", external_ids={"kbo": "fixture-kbo-hh-park-jy-01"}),
            PARK_ONE,
        )
        self.assertEqual(
            self.registry.resolve_player("  kim   min ho ", team_id="LG", role="starter"),
            "fixture-lg-kim-mh-01",
        )

    def test_conflicting_external_ids_never_fall_back_to_name(self):
        with self.assertRaisesRegex(IdentityConflict, "different players"):
            self.registry.resolve_player(
                "박준영",
                external_ids={
                    "kbo": "fixture-kbo-hh-park-jy-01",
                    "statiz": "fixture-statiz-hh-park-jy-02",
                },
            )

    def test_known_external_id_with_mismatched_team_is_a_conflict(self):
        with self.assertRaisesRegex(IdentityConflict, "team"):
            self.registry.resolve_player(
                "박준영",
                team_id="LG",
                external_ids={"kbo": "fixture-kbo-hh-park-jy-01"},
            )

    def test_known_external_id_with_mismatched_name_is_a_conflict(self):
        with self.assertRaisesRegex(IdentityConflict, "name"):
            self.registry.resolve_player(
                "다른 선수",
                external_ids={"kbo": "fixture-kbo-hh-park-jy-01"},
            )

    def test_unknown_player_and_external_id_raise_not_found(self):
        with self.assertRaisesRegex(IdentityNotFound, "name"):
            self.registry.resolve_player("없는 선수")
        with self.assertRaisesRegex(IdentityNotFound, "external ID"):
            self.registry.resolve_player(
                "박준영", external_ids={"kbo": "fixture-missing"}
            )

    def test_known_disjoint_criteria_conflict_without_external_ids(self):
        with self.assertRaises(IdentityConflict):
            self.registry.resolve_player("김민호", team_id="HH")
        with self.assertRaises(IdentityConflict):
            self.registry.resolve_player("박준영", role="starter")
        with self.assertRaises(IdentityNotFound):
            self.registry.resolve_player("없는 선수", team_id="HH")
        with self.assertRaises(IdentityNotFound):
            self.registry.resolve_player("김민호", team_id="ZZ")
        with self.assertRaises(IdentityNotFound):
            self.registry.resolve_player("김민호", role="batter")

        no_roster_team = self.fixture_data()
        no_roster_team["teams"].append({"team_id": "NC", "name": "NC Dinos"})
        registry = IdentityRegistry.from_data(no_roster_team)
        with self.assertRaises(IdentityConflict):
            registry.resolve_player("김민호", team_id="NC")

    def test_external_ids_are_opaque_after_trimming(self):
        data = self.fixture_data()
        data["players"][0]["external_ids"]["opaque"] = "fixture  opaque ID"
        registry = IdentityRegistry.from_data(data)
        self.assertEqual(
            registry.resolve_player(
                "박준영", external_ids={"opaque": "  fixture  opaque ID  "}
            ),
            PARK_ONE,
        )
        with self.assertRaises(IdentityNotFound):
            registry.resolve_player(
                "박준영", external_ids={"opaque": "fixture opaque ID"}
            )

    def test_external_ids_preserve_unicode_compatibility_characters(self):
        data = self.fixture_data()
        data["players"][0]["external_ids"]["unicode"] = "fixture-Ａ"
        data["players"][1]["external_ids"]["unicode"] = "fixture-A"
        registry = IdentityRegistry.from_data(data)
        self.assertEqual(
            registry.resolve_player(
                "박준영", external_ids={"unicode": "fixture-Ａ"}
            ),
            PARK_ONE,
        )
        self.assertEqual(
            registry.resolve_player(
                "박준영", external_ids={"unicode": "fixture-A"}
            ),
            PARK_TWO,
        )

    def test_team_and_role_alone_remain_ambiguous(self):
        with self.assertRaisesRegex(IdentityConflict, "multiple players"):
            self.registry.resolve_player("박준영", team_id="HH", role="pitcher")

    def test_direct_stable_id_resolution_is_explicit(self):
        self.assertEqual(self.registry.resolve_stable_id(PARK_ONE).stable_id, PARK_ONE)
        with self.assertRaisesRegex(IdentityNotFound, "stable ID"):
            self.registry.resolve_stable_id("fixture-missing-player")

    def test_starter_guard_rejects_scheduled_team_mismatch(self):
        with self.assertRaisesRegex(IdentityConflict, "scheduled starter team"):
            self.registry.resolve_starter(
                "박준영",
                scheduled_team_id="LG",
                external_ids={"kbo": "fixture-kbo-hh-park-jy-01"},
            )
        non_pitcher_data = self.fixture_data()
        non_pitcher_data["players"][2]["role"] = "batter"
        non_pitcher_registry = IdentityRegistry.from_data(non_pitcher_data)
        with self.assertRaisesRegex(IdentityConflict, "pitcher or starter"):
            non_pitcher_registry.resolve_starter(
                "김민호",
                scheduled_team_id="LG",
                external_ids={"kbo": "fixture-kbo-lg-kim-mh-01"},
            )

    def test_registry_definition_rejects_unknown_fields_duplicates_and_external_collisions(self):
        unknown = self.fixture_data()
        unknown["unexpected"] = True
        with self.assertRaisesRegex(ValueError, "unknown registry fields"):
            IdentityRegistry.from_data(unknown)

        duplicate_id = self.fixture_data()
        duplicate_id["players"][1]["stable_id"] = PARK_ONE
        with self.assertRaisesRegex(ValueError, "duplicate stable ID"):
            IdentityRegistry.from_data(duplicate_id)

        collision = self.fixture_data()
        collision["players"][1]["external_ids"]["kbo"] = "fixture-kbo-hh-park-jy-01"
        with self.assertRaisesRegex(ValueError, "external ID"):
            IdentityRegistry.from_data(collision)

        alias = self.fixture_data()
        alias["players"][0]["aliases"].append(" 박준영 ")
        with self.assertRaisesRegex(ValueError, "duplicate alias"):
            IdentityRegistry.from_data(alias)

    def test_registry_rejects_normalized_alias_collision_between_players(self):
        collision = self.fixture_data()
        collision["players"][0]["aliases"] = ["공통  별명"]
        collision["players"][1]["aliases"] = [" 공통 별명 "]
        with self.assertRaisesRegex(ValueError, "alias"):
            IdentityRegistry.from_data(collision)

    def test_registry_rejects_alias_that_collides_with_later_canonical_name(self):
        collision = self.fixture_data()
        collision["players"][0]["aliases"] = ["공통 이름"]
        collision["players"][1]["name"] = " 공통  이름 "
        with self.assertRaisesRegex(ValueError, "alias"):
            IdentityRegistry.from_data(collision)

    def test_registry_rejects_canonical_name_that_collides_with_later_alias(self):
        collision = self.fixture_data()
        collision["players"][0]["name"] = "공통 이름"
        collision["players"][0]["aliases"] = ["박 준영"]
        collision["players"][1]["aliases"] = [" 공통  이름 "]
        with self.assertRaisesRegex(ValueError, "alias"):
            IdentityRegistry.from_data(collision)

    def test_registry_rejects_duplicate_normalized_external_source(self):
        data = self.fixture_data()
        data["players"][0]["external_ids"][" KBO "] = "fixture-other"
        with self.assertRaisesRegex(ValueError, "duplicate normalized external source"):
            IdentityRegistry.from_data(data)

    def test_registry_rejects_schema_versions_nested_fields_unsafe_ids_and_bounds(self):
        for version in (0, "1", 2):
            with self.subTest(version=version):
                data = self.fixture_data()
                data["schema_version"] = version
                with self.assertRaisesRegex(ValueError, "schema_version"):
                    IdentityRegistry.from_data(data)

        for section in ("teams", "players", "games"):
            with self.subTest(section=section):
                data = self.fixture_data()
                data[section][0]["unexpected"] = True
                with self.assertRaisesRegex(ValueError, "unknown"):
                    IdentityRegistry.from_data(data)

        unsafe_id = self.fixture_data()
        unsafe_id["players"][0]["stable_id"] = "unsafe/player"
        with self.assertRaisesRegex(ValueError, "safe identifier"):
            IdentityRegistry.from_data(unsafe_id)

        too_many_aliases = self.fixture_data()
        too_many_aliases["players"][0]["aliases"] = [
            f"alias-{index}" for index in range(33)
        ]
        with self.assertRaisesRegex(ValueError, "alias.*maximum"):
            IdentityRegistry.from_data(too_many_aliases)

        too_many_external_ids = self.fixture_data()
        too_many_external_ids["players"][0]["external_ids"] = {
            f"source-{index}": f"fixture-{index}" for index in range(33)
        }
        with self.assertRaisesRegex(ValueError, "external ID count exceeds maximum"):
            IdentityRegistry.from_data(too_many_external_ids)

    def test_from_path_rejects_duplicate_json_keys(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "registry.json"
            path.write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                IdentityRegistry.from_path(path)

    def test_from_path_reads_at_most_the_configured_limit_plus_one_byte(self):
        reader = MagicMock()
        reader.read.return_value = b"x" * (identities._MAX_REGISTRY_BYTES + 1)
        context = MagicMock()
        context.__enter__.return_value = reader
        with patch.object(Path, "open", return_value=context):
            with self.assertRaisesRegex(ValueError, "exceeds maximum size"):
                IdentityRegistry.from_path(Path("unused-registry.json"))
        reader.read.assert_called_once_with(identities._MAX_REGISTRY_BYTES + 1)

    def test_registry_is_detached_from_caller_mutation_and_records_are_immutable(self):
        data = self.fixture_data()
        registry = IdentityRegistry.from_data(data)
        data["players"][0]["external_ids"]["kbo"] = "changed"
        self.assertEqual(
            registry.resolve_player(
                "박준영", external_ids={"kbo": "fixture-kbo-hh-park-jy-01"}
            ),
            PARK_ONE,
        )
        player = registry.resolve_stable_id(PARK_ONE)
        with self.assertRaises(TypeError):
            player.external_ids["kbo"] = "changed"
        with self.assertRaises(TypeError):
            registry.players[PARK_ONE] = player
        with self.assertRaises(AttributeError):
            registry.players = {}
        with self.assertRaises(AttributeError):
            del registry.players
        with self.assertRaises(AttributeError):
            registry.players = {}
        self.assertEqual(registry.resolve_stable_id(PARK_ONE), player)

    def test_exported_player_and_game_records_resist_reflective_mutation(self):
        external_ids = {"kbo": "fixture-direct-player"}
        player = identities.PlayerIdentity(
            "fixture-direct-player",
            "선수",
            "HH",
            "pitcher",
            (),
            external_ids,
        )
        external_ids["kbo"] = "changed"
        self.assertEqual(player.external_ids["kbo"], "fixture-direct-player")
        with self.assertRaises(TypeError):
            player.external_ids["kbo"] = "changed"
        with self.assertRaises(FrozenInstanceError):
            player.team_id = "LG"
        with self.assertRaises(FrozenInstanceError):
            del player.team_id
        with self.assertRaises((AttributeError, TypeError)):
            object.__setattr__(player, "stable_id", "changed")

        game = self.registry.validate_game(
            "20260715-LG-HH", date(2026, 7, 15), "HH", "LG"
        )
        with self.assertRaises((AttributeError, TypeError)):
            object.__setattr__(game, "home_team_id", "LG")
        with self.assertRaises(FrozenInstanceError):
            del game.home_team_id
        self.assertEqual(self.registry.locked_games[game.game_id].home_team_id, "HH")

    def test_game_identity_is_public_immutable_and_used_for_locks(self):
        game = identities.GameIdentity(
            game_id="20260715-LG-HH",
            game_date=date(2026, 7, 15),
            home_team_id="HH",
            away_team_id="LG",
        )
        with self.assertRaises(FrozenInstanceError):
            game.home_team_id = "LG"
        with self.assertRaises((AttributeError, TypeError)):
            object.__setattr__(game, "home_team_id", "LG")
        self.assertIn("GameIdentity(", repr(game))
        locked = self.registry.lock_game(game)
        self.assertIsInstance(locked, identities.GameIdentity)

    def test_registry_revalidates_game_identity_input(self):
        game = identities.GameIdentity(
            "20260715-LG-HH", date(2026, 7, 15), "HH", "LG"
        )
        object.__setattr__(game, "_home_team_id", "LG")
        with self.assertRaises(IdentityConflict):
            self.registry.lock_game(game)

    def test_public_record_constructors_validate_and_have_no_namedtuple_bypasses(self):
        external_ids = {"kbo": "fixture-direct-player"}
        player = identities.PlayerIdentity(
            "fixture-direct-player",
            "선수",
            "HH",
            "pitcher",
            (),
            external_ids,
        )
        external_ids["kbo"] = "changed"
        self.assertEqual(player.external_ids["kbo"], "fixture-direct-player")
        self.assertFalse(hasattr(identities.PlayerIdentity, "_make"))
        self.assertFalse(hasattr(identities.PlayerIdentity, "_replace"))
        self.assertFalse(hasattr(identities.GameIdentity, "_make"))
        self.assertFalse(hasattr(identities.GameIdentity, "_replace"))
        self.assertEqual(
            player,
            identities.PlayerIdentity(
                "fixture-direct-player",
                "선수",
                "HH",
                "pitcher",
                (),
                {"kbo": "fixture-direct-player"},
            ),
        )
        self.assertIn("PlayerIdentity(", repr(player))
        with self.assertRaises(TypeError):
            tuple.__new__(identities.PlayerIdentity, ())
        with self.assertRaises(TypeError):
            tuple.__new__(identities.GameIdentity, ())
        with self.assertRaises(TypeError):
            identities.PlayerIdentity(
                "fixture-direct-player", "선수", "HH", "pitcher", [], external_ids
            )
        with self.assertRaises(TypeError):
            identities.PlayerIdentity(
                "fixture-direct-player",
                "선수",
                "HH",
                "pitcher",
                ("별명", 1),
                external_ids,
            )
        with self.assertRaises(ValueError):
            identities.PlayerIdentity(
                "fixture-direct-player",
                "선수",
                "HH",
                "pitcher",
                (),
                {"kbo": {"nested": "mutable"}},
            )
        with self.assertRaises(TypeError):
            identities.PlayerIdentity(
                "fixture-direct-player", "선수", "HH", "pitcher", (), []
            )
        with self.assertRaises(ValueError):
            identities.PlayerIdentity(
                "fixture-direct-player",
                "선수",
                "HH",
                "pitcher",
                tuple(f"별명-{index}" for index in range(33)),
                external_ids,
            )
        with self.assertRaises(ValueError):
            identities.PlayerIdentity(
                "fixture-direct-player",
                "선수",
                "HH",
                "pitcher",
                (),
                {f"source-{index}": f"fixture-{index}" for index in range(33)},
            )
        with self.assertRaises(ValueError):
            identities.GameIdentity(
                "20260715-LG-HH", "2026-07-15", "HH", "LG"
            )
        with self.assertRaises(ValueError):
            identities.GameIdentity(
                "20260715-LG-HH", date(2026, 7, 15), {"HH"}, "LG"
            )
        with self.assertRaises(ValueError):
            identities.GameIdentity(
                "20260715-HH-LG", date(2026, 7, 15), "HH", "LG"
            )
        with self.assertRaisesRegex(ValueError, "must differ"):
            identities.GameIdentity(
                "20260715-HH-HH", date(2026, 7, 15), "HH", "HH"
            )

    def test_schema_artifact_and_identity_registry_share_game_id_grammar(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        self.assertEqual(artifact.game_id, "20260714-LG-KT")
        registry = IdentityRegistry.from_data(
            {
                "schema_version": 1,
                "teams": [
                    {"team_id": "KT", "name": "KT Wiz"},
                    {"team_id": "LG", "name": "LG Twins"},
                ],
                "players": [
                    {
                        "stable_id": "fixture-kt-pitcher",
                        "name": "KT 투수",
                        "team_id": "KT",
                        "role": "pitcher",
                        "aliases": [],
                        "external_ids": {"fixture": "fixture-kt-pitcher"},
                    }
                ],
                "games": [
                    {
                        "game_id": artifact.game_id,
                        "game_date": "2026-07-14",
                        "home_team_id": "KT",
                        "away_team_id": "LG",
                    }
                ],
            }
        )
        locked = registry.validate_game(
            artifact.game_id, date(2026, 7, 14), "KT", "LG"
        )
        self.assertEqual(locked.game_id, artifact.game_id)
        with self.assertRaises(IdentityConflict):
            registry.validate_game(
                artifact.game_id, date(2026, 7, 14), "LG", "KT"
            )
        for malformed_game_id in ("20260714-LG", "20260714-LG-KT-001"):
            with self.subTest(game_id=malformed_game_id):
                with self.assertRaisesRegex(ValueError, "format"):
                    registry.validate_game(
                        malformed_game_id, date(2026, 7, 14), "KT", "LG"
                    )

    def test_doubleheader_game_ids_are_valid_distinct_runtime_locks(self):
        registry = IdentityRegistry.from_data({
            "schema_version": 1,
            "teams": [
                {"team_id": "KT", "name": "KT Wiz"},
                {"team_id": "LG", "name": "LG Twins"},
            ],
            "players": [{
                "stable_id": "fixture-kt-player",
                "name": "KT Player",
                "team_id": "KT",
                "role": "pitcher",
                "aliases": [],
                "external_ids": {"fixture": "fixture-kt-player"},
            }],
            "games": [],
        })
        first = registry.validate_game(
            "20250517-KT-LG-G1", date(2025, 5, 17), "LG", "KT"
        )
        second = registry.validate_game(
            "20250517-KT-LG-G2", date(2025, 5, 17), "LG", "KT"
        )

        self.assertNotEqual(first, second)
        self.assertEqual(
            set(registry.locked_games) & {first.game_id, second.game_id},
            {first.game_id, second.game_id},
        )
        for malformed in (
            "20250517-KT-LG-G0",
            "20250517-KT-LG-G3",
            "20250517-KT-LG-G01",
            "20250517-KT-LG-g1",
        ):
            with self.subTest(game_id=malformed), self.assertRaisesRegex(ValueError, "format"):
                registry.validate_game(malformed, date(2025, 5, 17), "LG", "KT")

    def test_preloaded_game_exact_repeat_is_idempotent(self):
        first = self.registry.validate_game(GAME_ID, date(2026, 7, 14), "HH", "LG")
        second = self.registry.lock_game(
            {
                "game_id": GAME_ID,
                "game_date": "2026-07-14",
                "home_team_id": "HH",
                "away_team_id": "LG",
            }
        )
        self.assertEqual(first, second)

    def test_game_id_cannot_be_reused_with_reversed_teams(self):
        with self.assertRaisesRegex(IdentityConflict, "home/away orientation"):
            self.registry.validate_game(GAME_ID, date(2026, 7, 14), "LG", "HH")

    def test_game_lock_rejects_date_prefix_mismatch_and_unknown_team(self):
        with self.assertRaisesRegex(IdentityConflict, "game date"):
            self.registry.validate_game("20260714-LG-HH", date(2026, 7, 15), "HH", "LG")
        with self.assertRaisesRegex(IdentityNotFound, "team"):
            self.registry.validate_game("20260714-ZZ-HH", date(2026, 7, 14), "HH", "ZZ")

    def test_game_id_requires_parseable_authoritative_team_orientation(self):
        with self.assertRaises(IdentityConflict):
            self.registry.validate_game(
                "20260715-LG-HH", date(2026, 7, 15), "LG", "HH"
            )
        with self.assertRaisesRegex(ValueError, "format"):
            self.registry.validate_game(
                "20260715-LG", date(2026, 7, 15), "HH", "LG"
            )

    def test_concurrent_conflicting_runtime_locks_leave_one_immutable_identity(self):
        game_id = "20260715-LG-HH"

        def lock(home, away):
            try:
                return self.registry.validate_game(game_id, date(2026, 7, 15), home, away)
            except IdentityError as error:
                return error

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda teams: lock(*teams), (("LG", "HH"), ("HH", "LG"))))
        self.assertIsInstance(results[0], IdentityConflict)
        self.assertIsInstance(results[1], identities.GameIdentity)
        self.assertEqual(self.registry.locked_games[game_id], results[1])

    def test_raw_text_limits_are_checked_before_normalization(self):
        oversized_name = self.fixture_data()
        oversized_name["players"][0]["name"] = "x" * 10_000
        with self.assertRaisesRegex(ValueError, "raw length"):
            IdentityRegistry.from_data(oversized_name)

        oversized_external_id = self.fixture_data()
        oversized_external_id["players"][0]["external_ids"]["raw"] = "x" * 10_000
        with self.assertRaisesRegex(ValueError, "raw length"):
            IdentityRegistry.from_data(oversized_external_id)


if __name__ == "__main__":
    unittest.main()
