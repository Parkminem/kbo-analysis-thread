import hashlib
import json
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from analysis_tools.model_v2.v1_shadow import validate_shadow_start
from tests.model_v2 import live_test_support as support


BASE_SLATE_KEYS = {
    "manifest_path",
    "fitted_path",
    "config_path",
    "repository_root",
    "mode",
    "output_root",
    "report_root",
}


class LiveTestSupportContractTest(unittest.TestCase):
    def test_direct_slate_expansion_keeps_owned_paths_alive_during_call(self):
        def project_live_slate(
            *,
            manifest_path,
            fitted_path,
            config_path,
            repository_root,
            mode,
            output_root,
            report_root,
        ):
            self.assertTrue(repository_root.is_dir())
            self.assertTrue(manifest_path.is_file())
            self.assertTrue(fitted_path.is_file())
            self.assertTrue(config_path.is_file())
            self.assertTrue(output_root.is_dir())
            self.assertTrue(report_root.is_dir())
            return mode

        try:
            self.assertEqual(
                project_live_slate(**support.slate_args()), "prospective"
            )
        finally:
            cleanup = getattr(
                support, "_cleanup_owned_temporary_fixtures", lambda: None
            )
            cleanup()

    def test_slate_args_are_direct_project_live_slate_keywords(self):
        def project_live_slate(
            *,
            manifest_path,
            fitted_path,
            config_path,
            repository_root,
            mode,
            output_root,
            report_root,
        ):
            return {
                "manifest_path": manifest_path,
                "fitted_path": fitted_path,
                "config_path": config_path,
                "repository_root": repository_root,
                "mode": mode,
                "output_root": output_root,
                "report_root": report_root,
            }

        values = support.slate_args()
        try:
            self.assertEqual(set(values), BASE_SLATE_KEYS)
            self.assertEqual(project_live_slate(**values), dict(values))
            self.assertEqual(values["mode"], "prospective")
            manifest = json.loads(
                values["manifest_path"].read_text(encoding="utf-8")
            )
            source = json.loads(
                (values["repository_root"] / manifest["sources"][0]["path"])
                .read_text(encoding="utf-8")
            )
            self.assertIn("thresholds", source)
            for key in (
                "manifest_path",
                "fitted_path",
                "config_path",
                "repository_root",
                "output_root",
                "report_root",
            ):
                self.assertIsInstance(values[key], Path)
                self.assertTrue(values[key].is_absolute())
        finally:
            values.cleanup()

    def test_slate_args_support_all_planned_variants(self):
        parameter_hash = "sha256:" + "e" * 64
        values = support.slate_args(
            one_invalid_game=True,
            output_suffix="invalid",
            fitted_parameter_hash=parameter_hash,
            total=9.5,
            odds={"away": 2.1, "home": 1.7},
            mode="replay",
            with_shadow_start=True,
            with_thresholds=True,
        )
        try:
            self.assertEqual(
                set(values), BASE_SLATE_KEYS | {"v1_root", "shadow_start_path"}
            )
            self.assertEqual(values["mode"], "replay")
            self.assertTrue(values["output_root"].name.endswith("invalid"))
            self.assertTrue(values["report_root"].name.endswith("invalid"))
            self.assertTrue(values["v1_root"].is_dir())
            self.assertTrue(values["shadow_start_path"].is_file())

            fitted = json.loads(values["fitted_path"].read_text(encoding="utf-8"))
            manifest = json.loads(
                values["manifest_path"].read_text(encoding="utf-8")
            )
            source_reference = manifest["sources"][0]["path"]
            source = json.loads(
                (values["repository_root"] / source_reference).read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                manifest["fitted_contract"]["parameter_hash"], parameter_hash
            )
            self.assertNotEqual(
                fitted["parameter_hash"],
                manifest["fitted_contract"]["parameter_hash"],
            )
            self.assertEqual(len(source["games"]), 2)
            self.assertEqual(source["games"][0]["market"]["total"], 9.5)
            self.assertEqual(
                source["games"][0]["market"]["odds"],
                {"away": 2.1, "home": 1.7},
            )
            self.assertTrue(source["games"][1]["invalid"])
            self.assertIn("thresholds", source)
        finally:
            values.cleanup()

    def test_cli_helpers_return_exit_code_and_parsed_summary(self):
        captured = {}

        def inspect_replay(command, **options):
            captured["command"] = command
            captured["options"] = options
            self.assertEqual(command[3], "project-slate")
            arguments = dict(zip(command[4::2], command[5::2]))
            expected_options = {
                "--manifest",
                "--fitted",
                "--config",
                "--repository-root",
                "--mode",
                "--output-root",
                "--report-root",
                "--v1-root",
                "--shadow-start",
            }
            self.assertEqual(set(arguments), expected_options)
            self.assertEqual(arguments["--mode"], "replay")
            for option in ("--manifest", "--fitted", "--config"):
                self.assertTrue(Path(arguments[option]).is_file())
            for option in (
                "--repository-root",
                "--output-root",
                "--report-root",
                "--v1-root",
            ):
                self.assertTrue(Path(arguments[option]).is_dir())
            shadow_start = validate_shadow_start(arguments["--shadow-start"])
            self.assertEqual(
                set(shadow_start),
                {
                    "schema_version",
                    "shadow_start",
                    "created_at",
                    "implementation_commit",
                    "config_hash",
                    "feature_schema_hash",
                    "fitted_artifact_revision",
                    "parameter_hash",
                    "v1_freeze_hash",
                    "artifact_store_revision",
                },
            )
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout='{"status":"replayed"}\n',
                stderr="",
            )

        with patch.object(support.subprocess, "run", side_effect=inspect_replay):
            result = support.run_replay_fixture()

        self.assertEqual(result, (0, {"status": "replayed"}))
        self.assertEqual(captured["options"]["cwd"], support.ROOT)

    def test_builders_support_planned_variants_and_return_independent_objects(self):
        ordinary_visual = support.visual_players()
        high_visual = support.visual_players(high_response=True)
        ordinary_average = ordinary_visual["players"][0]["pitch_responses"][0][
            "avg"
        ]
        high_average = high_visual["players"][0]["pitch_responses"][0]["avg"]
        self.assertGreater(high_average, ordinary_average)

        bullpen = support.bullpen_profile(
            core_consecutive=True,
            noncore_consecutive=True,
            core_last_game_runs=4,
        )
        self.assertGreater(bullpen["relievers"][0]["recent_pitches"][0], 0)
        self.assertEqual(bullpen["relievers"][0]["recent_runs"][0], 4)
        self.assertGreater(bullpen["relievers"][-1]["recent_pitches"][0], 0)

        captured_at = "2026-07-21T17:00:00+09:00"
        changed_game = support.game(
            duplicate_home_slot=True,
            unknown_hitter=True,
            source_captured_at=captured_at,
        )
        home_players = changed_game["home_lineup"]["players"]
        self.assertEqual(home_players[0]["slot"], home_players[1]["slot"])
        self.assertEqual(home_players[-1]["player_id"], "UNKNOWN-HITTER")
        self.assertEqual(changed_game["source_captured_at"], captured_at)

        self.assertEqual(support.v1_pick(side="AWAY")["side"], "AWAY")
        projection = support.v2_projection(home=0.5, away=0.4, tie=0.1)
        self.assertEqual(projection["home_win_probability"], 0.5)
        self.assertEqual(projection["away_win_probability"], 0.4)
        self.assertEqual(projection["tie_probability"], 0.1)
        self.assertEqual(
            support.game_hashes({"provenance": support.game_hashes()}),
            support.game_hashes(),
        )

        result = {
            "baseball": {"runs": {"away": 3.4, "home": 4.1}},
            "market": {"side": "HOME", "total": "UNDER"},
        }
        baseball = support.baseball_projection(result)
        market = support.market_evaluation(result)
        self.assertEqual(baseball, result["baseball"])
        self.assertEqual(market, result["market"])
        baseball["runs"]["home"] = 99.0
        market["side"] = "AWAY"
        self.assertEqual(result["baseball"]["runs"]["home"], 4.1)
        self.assertEqual(result["market"]["side"], "HOME")

        first = support.game()
        second = support.game()
        first["home_lineup"]["players"][0]["name"] = "changed"
        self.assertNotEqual(
            first["home_lineup"]["players"][0]["name"],
            second["home_lineup"]["players"][0]["name"],
        )


class TemporaryManifestContractTest(unittest.TestCase):
    def test_manifest_is_strict_repo_relative_and_content_addressed(self):
        with support.temporary_manifest() as fixture:
            self.assertIsInstance(fixture.manifest, Path)
            self.assertIsInstance(fixture.root, Path)
            self.assertIsInstance(fixture.source, Path)
            manifest = json.loads(fixture.manifest.read_text(encoding="utf-8"))
            reference = manifest["sources"][0]
            source = json.loads(fixture.source.read_text(encoding="utf-8"))

            self.assertEqual(manifest["schema_version"], "live-source-manifest.v1")
            self.assertEqual(
                set(manifest),
                {
                    "schema_version",
                    "game_date",
                    "generated_at",
                    "phase",
                    "final_snapshot_source_id",
                    "fitted_contract",
                    "sources",
                },
            )
            self.assertEqual(manifest["game_date"], "2026-07-21")
            generated_at = datetime.fromisoformat(manifest["generated_at"])
            self.assertIsNotNone(generated_at.utcoffset())
            self.assertEqual(manifest["phase"], "FINAL")
            self.assertEqual(
                manifest["final_snapshot_source_id"], reference["source_id"]
            )
            self.assertEqual(
                set(manifest["fitted_contract"]),
                {
                    "feature_schema_hash",
                    "parameter_hash",
                    "fitted_artifact_hash",
                },
            )
            self.assertEqual(
                set(reference),
                {
                    "source_id",
                    "kind",
                    "path",
                    "sha256",
                    "captured_at",
                    "game_id",
                },
            )
            self.assertFalse(Path(reference["path"]).is_absolute())
            self.assertEqual(
                (fixture.root / reference["path"]).resolve(),
                fixture.source.resolve(),
            )
            self.assertEqual(
                reference["sha256"],
                "sha256:" + hashlib.sha256(fixture.source.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                source["schema_version"], "kbo-pregame-snapshot.v1"
            )
            self.assertEqual(set(source), {"schema_version", "games"})
            self.assertIsInstance(source["games"], list)
            self.assertTrue(source["games"])

    def test_manifest_supports_an_outside_relative_source_variant(self):
        with support.temporary_manifest(source_path="../outside.json") as fixture:
            manifest = json.loads(fixture.manifest.read_text(encoding="utf-8"))
            reference = manifest["sources"][0]

            self.assertEqual(reference["path"], "../outside.json")
            self.assertEqual(fixture.source, fixture.root.parent / "outside.json")
            self.assertTrue(fixture.source.is_file())
            self.assertTrue(fixture.source.is_relative_to(fixture.root.parent))

        with tempfile.TemporaryDirectory() as outside_directory:
            absolute_path = Path(outside_directory) / "absolute.json"
            with self.assertRaises(ValueError):
                support.temporary_manifest(source_path=absolute_path)

        escaped_fixture = None
        try:
            with self.assertRaises(ValueError):
                escaped_fixture = support.temporary_manifest(
                    source_path="../../escape.json"
                )
        finally:
            if escaped_fixture is not None:
                escaped_fixture.source.unlink(missing_ok=True)
                escaped_fixture.cleanup()


if __name__ == "__main__":
    unittest.main()
