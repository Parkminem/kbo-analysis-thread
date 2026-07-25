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
            artifacts = manifest["source_snapshot"]["artifacts"]
            artifact_hashes = {
                row["source_id"]: row["sha256"] for row in artifacts
            }
            self.assertEqual(
                set(artifact_hashes),
                {
                    "baseball_evidence_frozen_source",
                    "bullpen_pregame_cache",
                    "confirmed_lineups_frozen_source",
                    "confirmed_visual_delta_cache",
                    "expected_lineups_cache",
                    "expected_visual_response_cache",
                    "final_snapshot",
                    "final_visual_response",
                    "game_context_frozen_source",
                    "market_cache",
                    "market_frozen_source",
                    "publication_build",
                },
            )
            self.assertTrue(
                all(
                    value.startswith("sha256:")
                    and len(value) == len("sha256:") + 64
                    and value != "sha256:" + "a" * 64
                    for value in artifact_hashes.values()
                )
            )
            self.assertEqual(
                artifact_hashes["market_cache"],
                artifact_hashes["market_frozen_source"],
            )
            self.assertTrue(
                all(
                    "/" not in row["artifact_name"]
                    and "\\" not in row["artifact_name"]
                    for row in artifacts
                )
            )
            self.assertEqual(
                manifest["source_snapshot"]["visual_profile_derivation"],
                {
                    "source_id": "final_visual_response",
                    "mapping": (
                        "document_order_to_sorted_sanitized_"
                        "raw_ready_player_ids"
                    ),
                    "fields": [
                        "pitch_avg",
                        "pitch_opportunities",
                        "velocity_avg",
                        "velocity_opportunities",
                    ],
                },
            )
            visual_vectors = [
                tuple(vector)
                for vectors in manifest["source_snapshot"][
                    "visual_profile_vectors"
                ].values()
                for vector in vectors
            ]
            self.assertEqual(len(visual_vectors), 83)
            self.assertEqual(
                {vector[0] for vector in visual_vectors},
                set(fixture.raw_ready_player_ids),
            )
            self.assertGreater(
                len({tuple(vector[1:]) for vector in visual_vectors}),
                70,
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
