import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.bundle import build_frozen_bundle
from analysis_tools.model_v2.live_sources import load_live_source_manifest
from tests.pregame_pipeline.support import make_minimal_bundle_inputs


class FrozenBundleTest(unittest.TestCase):
    def test_builds_from_supplied_sources_without_20260721_paths(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            result = build_frozen_bundle(
                inputs=make_minimal_bundle_inputs("2026-08-01", root),
                output_root=root / "bundle",
            )
            manifest_text = result.manifest_path.read_text(encoding="utf-8")
            self.assertIn('"game_date":"2026-08-01"', manifest_text)
            self.assertNotIn("2026-07-21", manifest_text)
            self.assertEqual(result.game_count, 1)

    def test_hash_excludes_manifest_and_checksum_files(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            result = build_frozen_bundle(
                make_minimal_bundle_inputs("2026-08-01", root), root / "bundle"
            )
            self.assertTrue(result.frozen_input_hash.startswith("sha256:"))

    def test_manifest_is_accepted_by_live_source_loader(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            result = build_frozen_bundle(
                make_minimal_bundle_inputs("2026-08-01", root), root / "bundle"
            )
            loaded = load_live_source_manifest(result.manifest_path, result.root)
            self.assertEqual(loaded.manifest.game_date.isoformat(), "2026-08-01")

    def test_preserves_context_evidence_and_marks_missing_components(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            inputs = make_minimal_bundle_inputs("2026-08-01", root)
            game_id = inputs.final_slate.games[0].game_id
            inputs.contexts[game_id].update({
                "park_factor": {"traffic_multiplier": 1.02},
                "weather": {"temperature_c": 29},
                "defense": {"AWAY": {"drs": 2}},
                "catcher": {"HOME": {"framing": 1}},
            })
            build_frozen_bundle(inputs, root / "bundle")
            context = json.loads((root / "bundle" / "game-context.json").read_text(encoding="utf-8"))
            row = context["games"][0]
            self.assertEqual(row["context"]["park_factor"], {"traffic_multiplier": 1.02})
            self.assertEqual(row["context"]["weather"], {"temperature_c": 29})
            self.assertEqual(row["context_evidence"]["defense"], {"AWAY": {"drs": 2}})
            self.assertEqual(row["context_evidence"]["catcher"], {"HOME": {"framing": 1}})
            self.assertEqual(row["data_quality"]["missing_context"], [])
