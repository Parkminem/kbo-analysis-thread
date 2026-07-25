from pathlib import Path
import unittest

from analysis_tools.pregame_pipeline.publisher import verify_checksums
from tests.pregame_operations.july24_fixture import (
    EXPECTED_FINAL_TREE,
    July24Fixture,
    load_fixture_manifest,
)


class July24FixtureContractTest(unittest.TestCase):
    def test_manifest_has_exact_sanitized_source_counts_and_hashes(self):
        manifest = load_fixture_manifest()
        with July24Fixture.from_manifest(manifest) as fixture:
            self.assertEqual(len(manifest["game_ids"]), 5)
            self.assertEqual(len(fixture.final_player_ids), 90)
            self.assertEqual(len(set(fixture.final_player_ids)), 90)
            self.assertEqual(len(fixture.raw_ready_player_ids), 83)
            self.assertEqual(
                len(manifest["visual"]["approved_exclusions"]), 7
            )
            self.assertEqual(len(manifest["starter_ids"]), 10)
            self.assertEqual(len(manifest["market_game_ids"]), 5)
            self.assertEqual(len(manifest["bullpen_team_ids"]), 10)
            self.assertEqual(len(manifest["cycle_team_ids"]), 10)
            self.assertEqual(
                fixture.frozen_hashes,
                manifest["expected_frozen_hashes"],
            )
            self.assertFalse(fixture.forbidden_fixture_keys)
            self.assertFalse(fixture.contains_mutable_cache_paths)
            self.assertFalse(fixture.contains_postgame_outcomes)


class July24GoldenTest(unittest.TestCase):
    def test_confirmed_operation_publishes_all_five_games(self):
        with July24Fixture.create() as fixture:
            result = fixture.run_confirmed_operation()
            resumed = fixture.resume_completed_operation()

            self.assertEqual(
                result.counts,
                {"completed": 5, "partial": 0, "blocked": 0},
            )
            self.assertEqual(
                result.v2_counts,
                {"projected": 5, "blocked": 0, "market_partial": 0},
            )
            self.assertEqual(result.parity["status"], "passed")
            self.assertTrue(verify_checksums(result.published_root))
            review = (
                Path(result.published_root) / "final-review.md"
            ).read_text(encoding="utf-8")
            self.assertIn("# KBO 확정 라인업 정밀분석", review)
            checksum_rows = (
                Path(result.published_root) / "SHA256SUMS"
            ).read_text(encoding="ascii")
            self.assertIn("  final-review.md\n", checksum_rows)
            self.assertEqual(
                resumed.metrics["v2_recomputes_after_resume"],
                0,
            )
            self.assertEqual(resumed.external_fetch_count, 0)
            self.assertEqual(resumed.v2_compute_count, 0)
            tree = {
                path.relative_to(result.published_root).as_posix()
                for path in Path(result.published_root).rglob("*")
                if path.is_file()
            }
            self.assertEqual(tree, EXPECTED_FINAL_TREE)


if __name__ == "__main__":
    unittest.main()
