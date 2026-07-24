from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from analysis_tools.pregame_operations.v1_slate import (
    materialize_v1_captures,
    validate_v1_slate,
)
from analysis_tools.pregame_pipeline.v1_adapter import validate_v1_binding


GAME_DATE = "2026-07-24"
GENERATED_AT = "2026-07-24T17:50:00+09:00"
FROZEN_HASH = "sha256:" + "1" * 64
V1_FREEZE_HASH = "sha256:" + "2" * 64
ARTIFACT_STORE_REVISION = "sha256:" + "3" * 64


def _game(game_id, away_team_id, home_team_id, index):
    return {
        "game_id": game_id,
        "side": away_team_id,
        "run_line": {"team_id": away_team_id, "line": -1.5},
        "first_five": away_team_id,
        "totals": {"full_game": "under", "first_five": "over"},
        "explicit_score": [5 + index, 2 + index],
        "priority_scores": [
            {
                "product": "full_game_side",
                "selection": f"{away_team_id} win",
                "score": 80 + index,
            }
        ],
        "narrative": f"{away_team_id} retains the pregame edge.",
    }


def _binding_entry(game_id, away_team_id, home_team_id, index):
    return {
        "game_id": game_id,
        "away_team_id": away_team_id,
        "home_team_id": home_team_id,
        "scheduled_first_pitch": f"{GAME_DATE}T18:{30 + index:02d}:00+09:00",
        "frozen_input_hash": FROZEN_HASH,
        "v1_freeze_hash": V1_FREEZE_HASH,
        "threshold_snapshot_hash": "sha256:" + str(4 + index) * 64,
        "artifact_store_revision": ARTIFACT_STORE_REVISION,
    }


class V1SlateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / "v1-captures"
        games = (
            ("20260724-NC-SSG", "NC", "SSG"),
            ("20260724-KIA-LT", "KIA", "LT"),
            ("20260724-LG-DOO", "LG", "DOO"),
            ("20260724-KT-HH", "KT", "HH"),
            ("20260724-KW-SAM", "KW", "SAM"),
        )
        self.slate = {
            "schema_version": "v1-pregame-slate.v1",
            "game_date": GAME_DATE,
            "frozen_input_hash": FROZEN_HASH,
            "generated_at": GENERATED_AT,
            "games": [
                _game(game_id, away_team_id, home_team_id, index)
                for index, (game_id, away_team_id, home_team_id) in enumerate(
                    games
                )
            ],
        }
        self.binding = {
            game_id: _binding_entry(
                game_id, away_team_id, home_team_id, index
            )
            for index, (game_id, away_team_id, home_team_id) in enumerate(
                games
            )
        }

    def test_materializes_all_games_with_canonical_binding(self):
        root = materialize_v1_captures(
            self.slate, self.binding, self.output
        )

        self.assertEqual(root, self.output)
        self.assertEqual(len(list(root.glob("*.json"))), 5)
        payload = json.loads(
            (root / "20260724-NC-SSG.json").read_text(encoding="utf-8")
        )
        self.assertEqual(payload["away_team_id"], "NC")
        self.assertEqual(payload["home_team_id"], "SSG")
        self.assertEqual(
            payload["scheduled_first_pitch"],
            self.binding["20260724-NC-SSG"]["scheduled_first_pitch"],
        )
        self.assertEqual(payload["v1_freeze_hash"], V1_FREEZE_HASH)
        self.assertEqual(
            payload["threshold_snapshot_hash"],
            self.binding["20260724-NC-SSG"]["threshold_snapshot_hash"],
        )
        self.assertEqual(
            payload["artifact_store"]["revision"],
            ARTIFACT_STORE_REVISION,
        )
        self.assertEqual(
            payload["narrative"]["source_hash"], FROZEN_HASH
        )
        self.assertEqual(
            payload["categorical"],
            {
                key: value
                for key, value in self.slate["games"][0].items()
                if key not in {"game_id", "narrative"}
            },
        )
        self.assertEqual(
            payload["narrative"]["text"],
            self.slate["games"][0]["narrative"],
        )

    def test_rejects_opposite_side_and_run_line(self):
        slate = deepcopy(self.slate)
        slate["games"][0]["side"] = "NC"
        slate["games"][0]["run_line"] = {
            "team_id": "SSG",
            "line": 1.5,
        }

        with self.assertRaisesRegex(
            ValueError, "side and run-line direction conflict"
        ):
            materialize_v1_captures(slate, self.binding, self.output)

    def test_requires_supported_schema_exact_game_set_and_game_date(self):
        invalid = []
        unsupported = deepcopy(self.slate)
        unsupported["schema_version"] = "v1-pregame-slate.v2"
        invalid.append((unsupported, "unsupported V1 slate schema"))
        missing = deepcopy(self.slate)
        missing["games"].pop()
        invalid.append((missing, "V1 slate game set mismatch"))
        duplicate = deepcopy(self.slate)
        duplicate["games"].append(deepcopy(duplicate["games"][0]))
        invalid.append((duplicate, "V1 slate game set mismatch"))
        wrong_date = deepcopy(self.slate)
        wrong_date["game_date"] = "2026-07-23"
        invalid.append((wrong_date, "V1 slate game date mismatch"))

        for slate, message in invalid:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    validate_v1_slate(slate, self.binding)

    def test_requires_matching_frozen_input_hash(self):
        slate = deepcopy(self.slate)
        slate["frozen_input_hash"] = "sha256:" + "f" * 64

        with self.assertRaisesRegex(ValueError, "frozen input hash mismatch"):
            validate_v1_slate(slate, self.binding)

    def test_rejects_nonfinite_or_out_of_range_priority_scores(self):
        invalid_scores = (-0.01, 100.01, True)
        for score in invalid_scores:
            with self.subTest(score=score):
                slate = deepcopy(self.slate)
                slate["games"][0]["priority_scores"][0]["score"] = score
                with self.assertRaisesRegex(
                    ValueError, "priority score must be from 0 through 100"
                ):
                    validate_v1_slate(slate, self.binding)

    def test_rejects_nonfinite_json_outside_priority_scores(self):
        for value in (float("inf"), object()):
            with self.subTest(value_type=type(value).__name__):
                slate = deepcopy(self.slate)
                slate["games"][0]["totals"]["model_edge"] = value

                with self.assertRaisesRegex(ValueError, "finite JSON"):
                    validate_v1_slate(slate, self.binding)

    def test_requires_exact_run_line(self):
        for line in (-2.5, 0, 1.50001, True, "-1.5"):
            with self.subTest(line=line):
                slate = deepcopy(self.slate)
                slate["games"][0]["run_line"]["line"] = line
                with self.assertRaisesRegex(
                    ValueError, r"run line must be exactly \+/-1.5"
                ):
                    validate_v1_slate(slate, self.binding)

    def test_rejects_duplicate_priority_products(self):
        slate = deepcopy(self.slate)
        slate["games"][0]["priority_scores"].append(
            {
                "product": " FULL_GAME_SIDE ",
                "selection": "SSG win",
                "score": 70,
            }
        )

        with self.assertRaisesRegex(
            ValueError, "duplicate priority product"
        ):
            validate_v1_slate(slate, self.binding)

    def test_rejects_opposite_winning_sides_in_priority(self):
        for product in ("run_line", "custom_side"):
            with self.subTest(product=product):
                slate = deepcopy(self.slate)
                slate["games"][0]["priority_scores"].append(
                    {
                        "product": product,
                        "selection": "SSG +1.5",
                        "score": 70,
                    }
                )

                with self.assertRaisesRegex(
                    ValueError, "opposite winning sides in priority"
                ):
                    validate_v1_slate(slate, self.binding)

    def test_requires_canonical_team_selections(self):
        for field in ("side", "first_five"):
            with self.subTest(field=field):
                slate = deepcopy(self.slate)
                slate["games"][0][field] = "INVALID"
                with self.assertRaisesRegex(
                    ValueError, "V1 team identity mismatch"
                ):
                    validate_v1_slate(slate, self.binding)

    def test_generated_and_stored_time_must_precede_first_pitch(self):
        slate = deepcopy(self.slate)
        slate["generated_at"] = self.binding[
            "20260724-NC-SSG"
        ]["scheduled_first_pitch"]

        with self.assertRaisesRegex(ValueError, "before first pitch"):
            materialize_v1_captures(slate, self.binding, self.output)

    def test_validates_every_capture_with_existing_binding_api(self):
        with patch(
            "analysis_tools.pregame_operations.v1_slate."
            "validate_v1_binding",
            wraps=validate_v1_binding,
        ) as validate:
            materialize_v1_captures(
                self.slate, self.binding, self.output
            )

        self.assertEqual(validate.call_count, len(self.binding))

    def test_output_is_deterministic_and_cannot_be_replaced(self):
        first = self.output
        second = Path(self.temp.name) / "second"
        materialize_v1_captures(self.slate, self.binding, first)
        materialize_v1_captures(self.slate, self.binding, second)

        first_bytes = {
            path.name: path.read_bytes() for path in first.glob("*.json")
        }
        second_bytes = {
            path.name: path.read_bytes() for path in second.glob("*.json")
        }
        self.assertEqual(first_bytes, second_bytes)
        with self.assertRaises(FileExistsError):
            materialize_v1_captures(self.slate, self.binding, first)
        self.assertEqual(
            {
                path.name: path.read_bytes()
                for path in first.glob("*.json")
            },
            first_bytes,
        )

    def test_validation_failure_leaves_no_partial_output(self):
        binding = deepcopy(self.binding)
        binding["20260724-KW-SAM"]["away_team_id"] = ""

        with self.assertRaisesRegex(
            ValueError, "canonical V1 game identity is incomplete"
        ):
            materialize_v1_captures(self.slate, binding, self.output)

        self.assertFalse(self.output.exists())

    def test_rejects_unsafe_game_id_before_writing(self):
        slate = deepcopy(self.slate)
        binding = deepcopy(self.binding)
        unsafe = "../escape"
        original = slate["games"][0]["game_id"]
        slate["games"][0]["game_id"] = unsafe
        binding[unsafe] = binding.pop(original)
        binding[unsafe]["game_id"] = unsafe

        with self.assertRaisesRegex(ValueError, "unsafe V1 game ID"):
            materialize_v1_captures(slate, binding, self.output)

        self.assertFalse((Path(self.temp.name) / "escape.json").exists())


if __name__ == "__main__":
    unittest.main()
