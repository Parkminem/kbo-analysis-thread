import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.v1_adapter import load_v1_root


def write_valid_v1_fixture(root, *, game_id, frozen_input_hash):
    fixture = Path(__file__).parents[1] / "fixtures" / "model_v2" / "v1_categorical_output.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    payload["game_id"] = game_id
    payload["scheduled_first_pitch"] = "2026-07-23T18:30:00+09:00"
    payload["generated_at"] = "2026-07-23T17:00:00+09:00"
    payload["artifact_store"]["stored_at"] = "2026-07-23T17:00:05+09:00"
    payload["narrative"]["source_hash"] = frozen_input_hash
    (root / f"{game_id}.json").write_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


class V1AdapterTest(unittest.TestCase):
    def test_missing_v1_is_reported_without_synthesizing_a_pick(self):
        with TemporaryDirectory() as raw:
            result = load_v1_root(
                Path(raw),
                game_ids=("20260723-NC-LG",),
                frozen_input_hash="sha256:" + "a" * 64,
            )
        self.assertEqual(result.available_game_ids, ())
        self.assertEqual(result.missing_game_ids, ("20260723-NC-LG",))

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
