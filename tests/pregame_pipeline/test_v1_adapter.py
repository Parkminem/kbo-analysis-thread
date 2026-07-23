import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.model_v2.v1_shadow import (
    V1_CAPTURE_SCHEMA_VERSION,
    ShadowValidationError,
    canonical_json_hash,
)
from analysis_tools.pregame_pipeline.v1_adapter import load_v1_root


def write_valid_v1_fixture(root, *, game_id, frozen_input_hash):
    fixture = Path(__file__).parents[1] / "fixtures" / "model_v2" / "v1_categorical_output.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    payload["game_id"] = game_id
    payload["away_team_id"], payload["home_team_id"] = game_id.rsplit("-", 2)[-2:]
    payload["scheduled_first_pitch"] = "2026-07-23T18:30:00+09:00"
    payload["generated_at"] = "2026-07-23T17:00:00+09:00"
    payload["artifact_store"]["stored_at"] = "2026-07-23T17:00:05+09:00"
    payload["narrative"]["source_hash"] = frozen_input_hash
    (root / f"{game_id}.json").write_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


class V1AdapterTest(unittest.TestCase):
    def test_publication_binding_requires_ordered_team_identity(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            game_id = "20260723-LG-DOO"
            frozen_hash = "sha256:" + "a" * 64
            write_valid_v1_fixture(
                root, game_id=game_id, frozen_input_hash=frozen_hash
            )
            path = root / f"{game_id}.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload.pop("away_team_id")
            payload.pop("home_team_id")
            path.write_text(
                json.dumps(payload, sort_keys=True, separators=(",", ":"))
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                ValueError, "ordered team identity is required"
            ):
                load_v1_root(
                    root,
                    game_ids=(game_id,),
                    frozen_input_hash=frozen_hash,
                    game_identities=(self._game_identity(game_id),),
                )

    def test_publication_binding_rejects_swapped_ordered_team_identity(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            game_id = "20260723-LG-DOO"
            frozen_hash = "sha256:" + "a" * 64
            write_valid_v1_fixture(
                root, game_id=game_id, frozen_input_hash=frozen_hash
            )
            path = root / f"{game_id}.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["away_team_id"], payload["home_team_id"] = (
                payload["home_team_id"],
                payload["away_team_id"],
            )
            path.write_text(
                json.dumps(payload, sort_keys=True, separators=(",", ":"))
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                ValueError, "ordered team identity mismatch"
            ):
                load_v1_root(
                    root,
                    game_ids=(game_id,),
                    frozen_input_hash=frozen_hash,
                    game_identities=(self._game_identity(game_id),),
                )

    def test_standalone_comparison_accepts_missing_ordered_team_identity(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            game_id = "20260723-LG-DOO"
            frozen_hash = "sha256:" + "a" * 64
            write_valid_v1_fixture(
                root, game_id=game_id, frozen_input_hash=frozen_hash
            )
            path = root / f"{game_id}.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload.pop("away_team_id")
            payload.pop("home_team_id")
            path.write_text(
                json.dumps(payload, sort_keys=True, separators=(",", ":"))
                + "\n",
                encoding="utf-8",
            )

            result = load_v1_root(
                root,
                game_ids=(game_id,),
                frozen_input_hash=frozen_hash,
            )

        self.assertEqual(result.status, "complete")

    def test_missing_v1_is_reported_without_synthesizing_a_pick(self):
        with TemporaryDirectory() as raw:
            result = load_v1_root(
                Path(raw),
                game_ids=("20260723-NC-LG",),
                frozen_input_hash="sha256:" + "a" * 64,
            )
        self.assertEqual(result.available_game_ids, ())
        self.assertEqual(result.missing_game_ids, ("20260723-NC-LG",))
        self.assertEqual(result.status, "v1_input_required")

    def test_rejects_capture_bound_to_another_frozen_input(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            write_valid_v1_fixture(
                root, game_id="20260723-NC-LG", frozen_input_hash="sha256:" + "b" * 64
            )
            with self.assertRaisesRegex(ValueError, "frozen input hash mismatch"):
                load_v1_root(
                    root,
                    game_ids=("20260723-NC-LG",),
                    frozen_input_hash="sha256:" + "a" * 64,
                )

    def test_accepts_shadow_input_and_capture_schemas(self):
        for schema in ("v1-shadow-input.v1", V1_CAPTURE_SCHEMA_VERSION):
            with self.subTest(schema=schema), TemporaryDirectory() as raw:
                root = Path(raw)
                game_id = "20260723-NC-LG"
                frozen_hash = "sha256:" + "a" * 64
                write_valid_v1_fixture(
                    root, game_id=game_id, frozen_input_hash=frozen_hash
                )
                path = root / f"{game_id}.json"
                payload = json.loads(path.read_text(encoding="utf-8"))
                payload["schema_version"] = schema
                if schema == V1_CAPTURE_SCHEMA_VERSION:
                    payload["artifact_hash"] = canonical_json_hash(payload)
                path.write_text(
                    json.dumps(payload, sort_keys=True, separators=(",", ":"))
                    + "\n",
                    encoding="utf-8",
                )

                result = load_v1_root(
                    root, game_ids=(game_id,), frozen_input_hash=frozen_hash
                )

                self.assertEqual(result.status, "complete")
                self.assertEqual(result.available_game_ids, (game_id,))
                self.assertEqual(result.missing_game_ids, ())

    def test_rejects_unsupported_schema_explicitly(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            game_id = "20260723-NC-LG"
            frozen_hash = "sha256:" + "a" * 64
            write_valid_v1_fixture(
                root, game_id=game_id, frozen_input_hash=frozen_hash
            )
            path = root / f"{game_id}.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["schema_version"] = "v1-invented-pick.v1"
            path.write_text(
                json.dumps(payload, sort_keys=True, separators=(",", ":"))
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                ShadowValidationError, "schema version is unsupported"
            ):
                load_v1_root(
                    root, game_ids=(game_id,), frozen_input_hash=frozen_hash
                )

    @staticmethod
    def _game_identity(game_id):
        return {
            "game_id": game_id,
            "away_team_id": "LG",
            "home_team_id": "DOO",
            "scheduled_first_pitch": "2026-07-23T18:30:00+09:00",
        }
