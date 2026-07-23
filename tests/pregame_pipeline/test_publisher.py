from __future__ import annotations

from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from analysis_tools.pregame_pipeline.orchestrator import PipelineRun
from analysis_tools.pregame_pipeline.publisher import (
    PublishOptions,
    V1InputRequiredError,
    publish_day,
    publish_run,
    verify_checksums,
)


class PublisherTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def fixture_run(self, *, changed=False, run_id="fixture-run"):
        staging = (
            self.root / "cache" / "pregame" / "2026-07-23" / "staging" / run_id
        )
        (staging / "sources").mkdir(parents=True)
        (staging / "derived").mkdir()
        (staging / "v2-input").mkdir()
        (staging / "analysis-packet.json").write_text(
            '{"frozen_input_hash":"sha256:fixture","games":[]}',
            encoding="utf-8",
        )
        (staging / "analysis-packet.md").write_text("# Packet\n", encoding="utf-8")
        (staging / "derived" / "evidence.json").write_text(
            "changed" if changed else "original", encoding="utf-8"
        )
        return PipelineRun(
            status="complete",
            run_id=run_id,
            game_date=date(2026, 7, 23),
            staging_root=staging,
            games={},
            counts={"completed": 0, "blocked": 0, "partial": 0},
            metrics={},
            parity={"status": "passed"},
            baseball_hashes={},
            threshold_hashes={},
            v2_counts={},
            hitter_count=0,
        )

    def test_final_marker_is_written_last_and_conflicts_are_not_overwritten(self):
        published = publish_run(self.fixture_run(), repository_root=self.root)

        self.assertTrue((published.root / "FINALIZED").is_file())
        self.assertTrue(verify_checksums(published.root))

        with self.assertRaisesRegex(FileExistsError, "immutable FINAL output differs"):
            publish_run(
                self.fixture_run(changed=True, run_id="changed-run"),
                repository_root=self.root,
            )
        self.assertEqual(
            (published.root / "derived" / "evidence.json").read_text(encoding="utf-8"),
            "original",
        )
        self.assertTrue(
            (self.root / "data" / "pregame" / ".2026-07-23.changed-run.tmp").is_dir()
        )

    def test_existing_identical_output_is_idempotent(self):
        first = publish_run(self.fixture_run(), repository_root=self.root)
        second = publish_run(
            self.fixture_run(run_id="repeat-run"), repository_root=self.root
        )

        self.assertEqual(first.root, second.root)
        self.assertEqual(first.checksums, second.checksums)

    def test_rejects_symlinks_and_final_markers_in_staging(self):
        run = self.fixture_run()
        (run.staging_root / "FINALIZED").write_text("smuggled", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "publication markers"):
            publish_run(run, repository_root=self.root)

        run = self.fixture_run(run_id="link-run")
        (run.staging_root / "sources" / "link").symlink_to(
            run.staging_root / "analysis-packet.json"
        )
        with self.assertRaisesRegex(ValueError, "symlink"):
            publish_run(run, repository_root=self.root)

    def test_verify_checksums_rejects_tampering_and_missing_marker(self):
        published = publish_run(self.fixture_run(), repository_root=self.root)
        (published.root / "derived" / "evidence.json").write_text("tampered", encoding="utf-8")
        self.assertFalse(verify_checksums(published.root))
        (published.root / "FINALIZED").unlink()
        self.assertFalse(verify_checksums(published.root))

    def test_publish_day_requires_all_v1_inputs_before_creating_output(self):
        run = self.fixture_run()
        run.staging_root.joinpath("pipeline-run.json").write_text(
            '{"counts":{"blocked":0,"partial":0},"game_date":"2026-07-23",'
            '"parity":{"status":"passed"},"run_id":"fixture-run",'
            '"schema_version":"pregame-pipeline-run.v1",'
            '"status":"v1_input_required"}',
            encoding="utf-8",
        )
        run.staging_root.joinpath("analysis-packet.json").write_text(
            '{"confirmed_lineups":{"20260723-NC-LG":{}},'
            '"frozen_input_hash":"sha256:' + "a" * 64 + '"}',
            encoding="utf-8",
        )
        v1_root = self.root / "v1"
        v1_root.mkdir()
        fitted = self.root / "fitted.json"
        config = self.root / "config.yaml"
        fitted.write_text("{}", encoding="utf-8")
        config.write_text("{}", encoding="utf-8")

        with self.assertRaises(V1InputRequiredError) as caught:
            publish_day(
                PublishOptions(
                    repository_root=self.root,
                    game_date=date(2026, 7, 23),
                    run_id=run.run_id,
                    v1_root=v1_root,
                    fitted_path=fitted,
                    config_path=config,
                )
            )

        self.assertEqual(caught.exception.missing_game_ids, ("20260723-NC-LG",))
        self.assertFalse((self.root / "data" / "pregame" / "2026-07-23").exists())

    def test_publish_day_binds_v1_and_renders_the_final_review(self):
        from analysis_tools.pregame_pipeline.orchestrator import finalize_day
        from tests.pregame_pipeline.test_orchestrator import OrchestratorTest

        fixture = OrchestratorTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        game = fixture._game("20260723-NC-LG", "NC", "LG")
        expected, final = fixture._write_lineups([game])
        fixture._write_prepared([game])
        finalized = finalize_day(
            fixture._options(expected_path=expected, final_path=final)
        )
        packet = json.loads(
            (finalized.staging_root / "analysis-packet.json").read_text(encoding="utf-8")
        )
        v1_root = fixture.root / "v1"
        v1_root.mkdir()
        fixture._write_v1(
            v1_root,
            game_id=game["game_id"],
            frozen_input_hash=packet["frozen_input_hash"],
            home_team="LG",
        )

        published = publish_day(
            PublishOptions(
                repository_root=fixture.root,
                game_date=finalized.game_date,
                run_id=finalized.run_id,
                v1_root=v1_root,
                fitted_path=fixture.fitted_path,
                config_path=fixture.config_path,
            )
        )

        review = (published.root / "final-review.md").read_text(encoding="utf-8")
        self.assertTrue(verify_checksums(published.root))
        self.assertIn("Validated V1 Narrative", review)
        self.assertIn("## Generated Evidence Tables", review)
        self.assertIn("V2 Prospective Supplement", review)
        self.assertTrue((published.root / "sources" / "v1" / f"{game['game_id']}.json").is_file())
        repeated = publish_day(
            PublishOptions(
                repository_root=fixture.root,
                game_date=finalized.game_date,
                run_id=finalized.run_id,
                v1_root=v1_root,
                fitted_path=fixture.fitted_path,
                config_path=fixture.config_path,
            )
        )
        self.assertEqual(repeated.root, published.root)
        self.assertEqual(repeated.checksums, published.checksums)


if __name__ == "__main__":
    unittest.main()
