import hashlib
import json
import unittest
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.bundle import build_frozen_bundle
from analysis_tools.pregame_pipeline.source_index import (
    discover_sources_with_issues,
)
from analysis_tools.model_v2.live_input import compile_live_game
from analysis_tools.model_v2.live_priors import load_live_prior_snapshot
from analysis_tools.model_v2.live_sources import load_live_source_manifest
from tests.model_v2.live_test_support import repository_config
from tests.pregame_pipeline.support import make_minimal_bundle_inputs


FROZEN_AT = datetime.fromisoformat("2026-08-01T17:10:00+09:00")


def _build_before_first_pitch(inputs, output_root):
    return build_frozen_bundle(
        inputs,
        output_root,
        clock=lambda: FROZEN_AT,
    )


class FrozenBundleTest(unittest.TestCase):
    def test_builds_from_supplied_sources_without_20260721_paths(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            result = _build_before_first_pitch(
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
            result = _build_before_first_pitch(
                make_minimal_bundle_inputs("2026-08-01", root), root / "bundle"
            )
            self.assertTrue(result.frozen_input_hash.startswith("sha256:"))

    def test_manifest_is_accepted_by_live_source_loader(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            result = _build_before_first_pitch(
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
                "park_factor": {
                    "version": "supplied-park-v1",
                    "effective_at": "2026-07-31T12:00:00+09:00",
                    "traffic_multiplier": 1.01,
                    "xbh_multiplier": 1.02,
                    "hr_multiplier": 1.03,
                },
                "weather": {"temperature_c": 20},
                "defense": {"estimate": 0.2, "source": "supplied-defense"},
                "catcher": {
                    "catcher_control_estimate": -0.1,
                    "source": "supplied-catcher",
                },
            })
            result = _build_before_first_pitch(inputs, root / "bundle")
            context = json.loads((root / "bundle" / "game-context.json").read_text(encoding="utf-8"))
            row = context["games"][0]
            self.assertEqual(row["context"]["park_factor"]["traffic_multiplier"], 1.01)
            self.assertEqual(row["context"]["weather"], {"temperature_c": 20})
            self.assertEqual(row["context"]["defense_estimate"], 0.2)
            self.assertEqual(row["context"]["catcher_control_estimate"], -0.1)
            self.assertEqual(
                row["context_evidence"]["defense"],
                {"estimate": 0.2, "source": "supplied-defense"},
            )
            self.assertEqual(
                row["context_evidence"]["catcher"],
                {
                    "catcher_control_estimate": -0.1,
                    "source": "supplied-catcher",
                },
            )
            self.assertEqual(row["data_quality"]["missing_context"], [])

            loaded = load_live_source_manifest(result.manifest_path, result.root)
            priors, _payload = load_live_prior_snapshot(
                inputs.fitted_path.read_bytes(), repository_config()
            )
            game = loaded.payload("final")["games"][0]
            compiled = compile_live_game(
                game, loaded, priors, repository_config(), "replay"
            )
            self.assertAlmostEqual(
                compiled.baseball_input["context"]["damage_multiplier"],
                (1.02 + 1.03 + 0.985) / 3.0,
            )

    def test_preserves_original_source_path_and_statistics_through(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            inputs = make_minimal_bundle_inputs("2026-08-01", root)
            records = tuple(
                replace(
                    record,
                    path=Path("upstream") / record.source_kind / "capture.json",
                    statistics_through=date(2026, 7, 30),
                )
                for record in inputs.source_records
            )
            inputs = replace(inputs, source_records=records)

            result = _build_before_first_pitch(inputs, root / "bundle")

            manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
            for source in manifest["sources"]:
                self.assertFalse(source["path"].startswith("upstream/"))
                payload = json.loads(
                    (result.root / source["path"]).read_text(encoding="utf-8")
                )
                provenance = payload["source_provenance"][
                    "selected_sources"
                ][0]
                self.assertEqual(
                    provenance["path"],
                    f"upstream/{source['source_id']}/capture.json",
                )
                self.assertEqual(
                    provenance["statistics_through"], "2026-07-30"
                )
                self.assertEqual(
                    provenance["content_hash"],
                    next(
                        record.content_hash
                        for record in records
                        if record.source_kind == source["source_id"]
                    ),
                )

    def test_freeze_uses_injected_clock_and_checksum_covers_manifest(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            freeze_at = datetime.fromisoformat(
                "2026-08-01T17:10:00+09:00"
            )
            result = build_frozen_bundle(
                make_minimal_bundle_inputs("2026-08-01", root),
                root / "bundle",
                clock=lambda: freeze_at,
            )

            manifest = json.loads(
                result.manifest_path.read_text(encoding="utf-8")
            )
            self.assertEqual(
                manifest["generated_at"], freeze_at.isoformat()
            )
            declared = {
                name: digest
                for digest, name in (
                    line.split("  ", 1)
                    for line in (
                        result.root / "SHA256SUMS"
                    ).read_text(encoding="ascii").splitlines()
                )
            }
            actual = {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in result.root.iterdir()
                if path.is_file() and path.name != "SHA256SUMS"
            }
            self.assertEqual(declared, actual)

            with self.assertRaisesRegex(
                ValueError, "freeze time must be strictly before first pitch"
            ):
                build_frozen_bundle(
                    make_minimal_bundle_inputs("2026-08-01", root),
                    root / "late-bundle",
                    clock=lambda: datetime.fromisoformat(
                        "2026-08-01T18:30:00+09:00"
                    ),
                )

    def test_production_bundle_round_trips_through_source_discovery(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            inputs = make_minimal_bundle_inputs("2026-08-01", root)
            output_root = (
                root / "data" / "pregame" / "2026-08-01" / "v2-input"
            )

            _build_before_first_pitch(inputs, output_root)
            discovered = discover_sources_with_issues(
                root,
                date(2026, 8, 1),
                first_pitch_cutoff=inputs.final_slate.games[
                    0
                ].scheduled_first_pitch,
            )

            self.assertEqual(discovered.issues, ())
            self.assertEqual(
                {record.source_kind for record in discovered.records},
                {
                    "confirmed_lineups",
                    "frozen_baseball_evidence",
                    "visual_batter",
                    "park_weather",
                    "market",
                },
            )
