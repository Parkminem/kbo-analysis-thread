from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime
from functools import partial
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import types
import unittest
from unittest.mock import patch

from analysis_tools.model_v2 import report as report_module
from analysis_tools.pregame_pipeline.orchestrator import PipelineRun
from analysis_tools.pregame_pipeline import publisher as publisher_module
from analysis_tools.pregame_pipeline.bundle import build_frozen_bundle
from analysis_tools.pregame_pipeline.publisher import (
    PublishOptions,
    V1InputRequiredError,
    publish_day,
    publish_run,
    validate_precomputed_v2_authority,
    verify_checksums,
)
from analysis_tools.pregame_operations.report import render_confirmed_report
from tests.pregame_pipeline.support import make_minimal_bundle_inputs
from tests.pregame_pipeline.test_v1_adapter import write_valid_v1_fixture


def _short_window_cycle(
    team_id,
    *,
    confirm_30day=True,
    confirm_opponent=True,
):
    def window(traffic, damage, plate_appearances):
        return {
            "traffic": {"rate": traffic, "opportunities": plate_appearances},
            "damage": {"rate": damage, "opportunities": plate_appearances},
        }

    return {
        "team_id": team_id,
        "overall": {
            "season": window(0.350, 0.420, 900),
            "windows": {
                "30day": window(
                    0.320 if confirm_30day else 0.370,
                    0.390 if confirm_30day else 0.450,
                    120,
                ),
                "7day": window(0.290, 0.350, 48),
                "3day": window(0.270, 0.330, 24),
            },
        },
        "opposing_hand": {
            "season": window(0.340, 0.410, 420),
            "windows": {
                "30day": window(
                    0.300 if confirm_opponent else 0.360,
                    0.370 if confirm_opponent else 0.430,
                    38,
                )
            },
        },
    }


class PublisherTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def fixture_run(self, *, changed=False, run_id="fixture-run"):
        staging = (
            self.root / "cache" / "pregame" / "2026-07-23" / "staging" / run_id
        )
        (staging / "sources").mkdir(parents=True, exist_ok=True)
        (staging / "derived").mkdir(exist_ok=True)
        (staging / "v2-input").mkdir(exist_ok=True)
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

    def test_market_authority_is_revalidated_at_publication_boundary(self):
        game_id = "20260723-NC-LG"
        betman_hash = "sha256:" + "b" * 64
        oddsportal_hash = "sha256:" + "c" * 64
        thresholds = {
            "full_game_total": 8.5,
            "first_five_total": 4.5,
            "full_game_handicap": {"team_id": "LG", "line": -1.5},
            "side": {"team_id": "LG"},
        }
        provenance = {
            "fetched_at": "2026-07-23T16:00:00+09:00",
            "prices_excluded_from_model": True,
            "fields": {
                "full_game_total": {
                    "source_kind": "betman",
                    "content_hash": betman_hash,
                },
                "first_five_total": {
                    "source_kind": "betman",
                    "content_hash": betman_hash,
                },
                "full_game_handicap": {
                    "source_kind": "oddsportal",
                    "content_hash": oddsportal_hash,
                },
                "side": {
                    "source_kind": "oddsportal",
                    "content_hash": oddsportal_hash,
                },
            },
            "sources": {
                "betman": {
                    "fetched_at": "2026-07-23T16:00:00+09:00",
                    "content_hash": betman_hash,
                },
                "oddsportal": {
                    "fetched_at": "2026-07-23T15:00:00+09:00",
                    "content_hash": oddsportal_hash,
                },
            },
        }
        payload = {
            "schema_version": "market-thresholds-bundle.v1",
            "game_date": "2026-07-23",
            "games": [
                {
                    "schema_version": "market-thresholds.v1",
                    "game_id": game_id,
                    "away_team_id": "NC",
                    "home_team_id": "LG",
                    "thresholds": thresholds,
                    "provenance": provenance,
                }
            ],
        }
        path = self.root / "thresholds.json"
        path.write_bytes(publisher_module.canonical_json_bytes(payload))
        packet = {"market_thresholds": {game_id: thresholds}}

        publisher_module._validate_packet_market_thresholds(
            packet,
            path,
            game_ids=(game_id,),
            game_date=date(2026, 7, 23),
        )

        payload["games"][0]["provenance"]["fields"][
            "full_game_total"
        ]["source_kind"] = "oddsportal"
        path.write_bytes(publisher_module.canonical_json_bytes(payload))
        with self.assertRaisesRegex(
            ValueError, "market authority source mismatch"
        ):
            publisher_module._validate_packet_market_thresholds(
                packet,
                path,
                game_ids=(game_id,),
                game_date=date(2026, 7, 23),
            )

    def precomputed_fixture(self):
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
            (finalized.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        v1_root = fixture.root / "v1"
        v1_root.mkdir()
        fixture._write_v1(
            v1_root,
            game_id=game["game_id"],
            frozen_input_hash=packet["frozen_input_hash"],
            home_team="LG",
        )
        result_path = (
            finalized.staging_root
            / "v2-output"
            / finalized.game_date.isoformat()
            / "slate.json"
        )
        options = PublishOptions(
            repository_root=fixture.root,
            game_date=finalized.game_date,
            run_id=finalized.run_id,
            v1_root=v1_root,
            fitted_path=fixture.fitted_path,
            config_path=fixture.config_path,
            clock=lambda: datetime.fromisoformat(
                "2026-07-23T17:30:00+09:00"
            ),
            precomputed_v2_result_path=result_path,
        )
        return fixture, game["game_id"], options, result_path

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
            (
                self.root
                / "data"
                / "pregame"
                / "2026-07-23"
                / ".final.changed-run.tmp"
            ).is_dir()
        )

    def test_precomputed_v2_authority_validates_current_prospective_run(self):
        fixture, game_id, options, _result_path = self.precomputed_fixture()

        authority = validate_precomputed_v2_authority(
            repository_root=options.repository_root,
            staging_root=(
                options.repository_root
                / "cache"
                / "pregame"
                / options.game_date.isoformat()
                / "staging"
                / options.run_id
            ),
            game_date=options.game_date,
            run_id=options.run_id,
            fitted_path=options.fitted_path,
            config_path=options.config_path,
        )

        self.assertEqual(set(authority.artifacts), {game_id})
        self.assertEqual(authority.slate["mode"], "prospective")

    def test_precomputed_v2_authority_rejects_pipeline_threshold_mismatch(self):
        fixture, game_id, options, _result_path = self.precomputed_fixture()
        pipeline_path = (
            options.repository_root
            / "cache"
            / "pregame"
            / options.game_date.isoformat()
            / "staging"
            / options.run_id
            / "pipeline-run.json"
        )
        pipeline = json.loads(pipeline_path.read_text(encoding="utf-8"))
        pipeline["threshold_hashes"][game_id] = "sha256:" + "0" * 64
        pipeline_path.write_bytes(
            publisher_module.canonical_json_bytes(pipeline)
        )

        with self.assertRaisesRegex(ValueError, "threshold authority"):
            validate_precomputed_v2_authority(
                repository_root=options.repository_root,
                staging_root=pipeline_path.parent,
                game_date=options.game_date,
                run_id=options.run_id,
                fitted_path=options.fitted_path,
                config_path=options.config_path,
            )

    def test_precomputed_v2_authority_rejects_pipeline_count_mismatch(self):
        fixture, game_id, options, _result_path = self.precomputed_fixture()
        pipeline_path = (
            options.repository_root
            / "cache"
            / "pregame"
            / options.game_date.isoformat()
            / "staging"
            / options.run_id
            / "pipeline-run.json"
        )
        pipeline = json.loads(pipeline_path.read_text(encoding="utf-8"))
        pipeline["v2_counts"]["projected"] = 0
        pipeline_path.write_bytes(
            publisher_module.canonical_json_bytes(pipeline)
        )

        with self.assertRaisesRegex(ValueError, "V2 count authority"):
            validate_precomputed_v2_authority(
                repository_root=options.repository_root,
                staging_root=pipeline_path.parent,
                game_date=options.game_date,
                run_id=options.run_id,
                fitted_path=options.fitted_path,
                config_path=options.config_path,
            )

    def test_precomputed_v2_authority_rejects_replay_artifact(self):
        fixture, game_id, options, result_path = self.precomputed_fixture()
        artifact_path = result_path.parent / f"{game_id}.json"
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        artifact["mode"] = "replay"
        artifact["artifact_hash"] = publisher_module._hash_json(
            {
                key: value
                for key, value in artifact.items()
                if key != "artifact_hash"
            }
        )
        artifact_path.write_bytes(
            publisher_module.canonical_json_bytes(artifact)
        )
        slate = json.loads(result_path.read_text(encoding="utf-8"))
        slate["games"][game_id]["artifact_hash"] = artifact["artifact_hash"]
        slate["slate_hash"] = publisher_module._hash_json(
            {
                key: value
                for key, value in slate.items()
                if key != "slate_hash"
            }
        )
        result_path.write_bytes(publisher_module.canonical_json_bytes(slate))

        with self.assertRaisesRegex(ValueError, "artifact contract"):
            validate_precomputed_v2_authority(
                repository_root=options.repository_root,
                staging_root=result_path.parents[2],
                game_date=options.game_date,
                run_id=options.run_id,
                fitted_path=options.fitted_path,
                config_path=options.config_path,
            )

    def test_precomputed_v2_authority_rejects_frozen_bundle_replacement(self):
        fixture, _game_id, options, result_path = self.precomputed_fixture()
        bundle = result_path.parents[2] / "v2-input"
        moved = bundle.with_name("v2-input-moved")

        def replace_bundle(_bundle_fd, _identity):
            bundle.rename(moved)
            bundle.mkdir()

        with (
            patch.object(
                publisher_module,
                "_before_v2_bundle_final_check",
                side_effect=replace_bundle,
                create=True,
            ),
            self.assertRaisesRegex(ValueError, "frozen bundle changed"),
        ):
            validate_precomputed_v2_authority(
                repository_root=options.repository_root,
                staging_root=result_path.parents[2],
                game_date=options.game_date,
                run_id=options.run_id,
                fitted_path=options.fitted_path,
                config_path=options.config_path,
            )

    def test_precomputed_v2_authority_pins_one_staging_root_inode(self):
        fixture, game_id, options, result_path = self.precomputed_fixture()
        staging = result_path.parents[2]
        moved = staging.with_name(staging.name + "-opened")

        def replace_staging(_root_fd, _identity):
            staging.rename(moved)
            shutil.copytree(moved, staging)
            pipeline_path = staging / "pipeline-run.json"
            pipeline = json.loads(pipeline_path.read_text(encoding="utf-8"))
            pipeline["run_id"] = "replacement-run"
            pipeline_path.write_bytes(
                publisher_module.canonical_json_bytes(pipeline)
            )

        with patch.object(
            publisher_module,
            "_after_authority_staging_open",
            side_effect=replace_staging,
            create=True,
        ) as seam:
            authority = validate_precomputed_v2_authority(
                repository_root=options.repository_root,
                staging_root=staging,
                game_date=options.game_date,
                run_id=options.run_id,
                fitted_path=options.fitted_path,
                config_path=options.config_path,
            )

        seam.assert_called_once()
        self.assertEqual(authority.pipeline_run["run_id"], options.run_id)
        self.assertEqual(set(authority.artifacts), {game_id})

    def test_precomputed_v2_authority_binds_packet_to_final_snapshot(self):
        mutations = {
            "team": lambda row: row.__setitem__("away_team_id", "KT"),
            "player": lambda row: row["away_lineup"][0].__setitem__(
                "name", "Tampered Player"
            ),
            "starter": lambda row: row["away_starter"].__setitem__(
                "player_id", "tampered-starter"
            ),
            "venue": lambda row: row.__setitem__("venue", "Tampered Park"),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                fixture, game_id, options, result_path = (
                    self.precomputed_fixture()
                )
                packet_path = result_path.parents[2] / "analysis-packet.json"
                packet = json.loads(packet_path.read_text(encoding="utf-8"))
                mutate(packet["confirmed_lineups"][game_id])
                packet_path.write_bytes(
                    publisher_module.canonical_json_bytes(packet)
                )

                with self.assertRaisesRegex(
                    ValueError, "confirmed lineups"
                ):
                    validate_precomputed_v2_authority(
                        repository_root=options.repository_root,
                        staging_root=result_path.parents[2],
                        game_date=options.game_date,
                        run_id=options.run_id,
                        fitted_path=options.fitted_path,
                        config_path=options.config_path,
                    )

    def test_precomputed_v2_count_contract_requires_market_partial(self):
        fixture, _game_id, options, result_path = self.precomputed_fixture()
        slate = json.loads(result_path.read_text(encoding="utf-8"))
        del slate["market_partial"]
        del slate["counts"]["market_partial"]
        slate["slate_hash"] = publisher_module._hash_json(
            {
                key: value
                for key, value in slate.items()
                if key != "slate_hash"
            }
        )
        result_path.write_bytes(publisher_module.canonical_json_bytes(slate))

        with self.assertRaisesRegex(ValueError, "count contract"):
            validate_precomputed_v2_authority(
                repository_root=options.repository_root,
                staging_root=result_path.parents[2],
                game_date=options.game_date,
                run_id=options.run_id,
                fitted_path=options.fitted_path,
                config_path=options.config_path,
            )
        with self.assertRaisesRegex(ValueError, "count contract"):
            publish_day(options)

    def test_precomputed_v2_count_contract_recomputes_games(self):
        fixture, game_id, options, result_path = self.precomputed_fixture()
        slate = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(slate["market_partial"], 0)
        self.assertEqual(slate["counts"]["market_partial"], 0)
        slate["games"][game_id]["market_status"] = "not_evaluated"
        slate["slate_hash"] = publisher_module._hash_json(
            {
                key: value
                for key, value in slate.items()
                if key != "slate_hash"
            }
        )
        result_path.write_bytes(publisher_module.canonical_json_bytes(slate))

        with self.assertRaisesRegex(ValueError, "count contract"):
            validate_precomputed_v2_authority(
                repository_root=options.repository_root,
                staging_root=result_path.parents[2],
                game_date=options.game_date,
                run_id=options.run_id,
                fitted_path=options.fitted_path,
                config_path=options.config_path,
            )

    def test_precomputed_v2_authority_rejects_unexpected_snapshot_paths(self):
        fixture, _game_id, options, result_path = self.precomputed_fixture()
        (result_path.parent / "unexpected.json").write_text(
            "{}", encoding="utf-8"
        )

        with self.assertRaisesRegex(ValueError, "unexpected paths"):
            validate_precomputed_v2_authority(
                repository_root=options.repository_root,
                staging_root=result_path.parents[2],
                game_date=options.game_date,
                run_id=options.run_id,
                fitted_path=options.fitted_path,
                config_path=options.config_path,
            )

    def test_existing_identical_output_is_idempotent(self):
        first = publish_run(self.fixture_run(), repository_root=self.root)
        second = publish_run(
            self.fixture_run(run_id="repeat-run"), repository_root=self.root
        )

        self.assertEqual(first.root, second.root)
        self.assertEqual(first.checksums, second.checksums)

    def test_documented_ingress_topology_publishes_to_immutable_child(self):
        ingress = (
            self.root
            / "data"
            / "pregame"
            / "2026-07-23"
            / "sources"
            / "confirmed-lineups.json"
        )
        ingress.parent.mkdir(parents=True)
        ingress.write_text('{"phase":"FINAL"}\n', encoding="utf-8")

        first = publish_run(
            self.fixture_run(), repository_root=self.root
        )
        second = publish_run(
            self.fixture_run(), repository_root=self.root
        )

        self.assertEqual(
            first.root,
            (
                self.root
                / "data"
                / "pregame"
                / "2026-07-23"
                / "final"
            ).resolve(),
        )
        self.assertEqual(second.root, first.root)
        self.assertEqual(
            ingress.read_text(encoding="utf-8"),
            '{"phase":"FINAL"}\n',
        )
        with self.assertRaisesRegex(
            FileExistsError, "immutable FINAL output differs"
        ):
            publish_run(
                self.fixture_run(changed=True, run_id="changed-run"),
                repository_root=self.root,
            )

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

    def test_nested_checksum_files_are_covered_by_top_level_checksums(self):
        run = self.fixture_run()
        nested = run.staging_root / "v2-input" / "SHA256SUMS"
        nested.write_text("", encoding="ascii")

        published = publish_run(run, repository_root=self.root)

        self.assertIn("v2-input/SHA256SUMS", published.checksums)
        nested = published.root / "v2-input" / "SHA256SUMS"
        nested.write_text("\n", encoding="ascii")
        self.assertFalse(verify_checksums(published.root))

    def test_nested_checksum_file_addition_invalidates_publication(self):
        published = publish_run(self.fixture_run(), repository_root=self.root)

        (published.root / "derived" / "SHA256SUMS").write_text(
            "added", encoding="ascii"
        )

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
                    clock=lambda: datetime.fromisoformat(
                        "2026-07-23T17:30:00+09:00"
                    ),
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
                clock=lambda: datetime.fromisoformat(
                    "2026-07-23T17:30:00+09:00"
                ),
            )
        )

        review = (published.root / "final-review.md").read_text(encoding="utf-8")
        pipeline = json.loads(
            (published.root / "pipeline-run.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertTrue(verify_checksums(published.root))
        self.assertIn("Validated V1 Narrative", review)
        self.assertIn("## Generated Evidence Tables", review)
        self.assertIn("V2 Prospective Supplement", review)
        self.assertEqual(pipeline["status"], "complete")
        self.assertEqual(
            pipeline["publication"]["frozen_input_hash"],
            packet["frozen_input_hash"],
        )
        self.assertEqual(
            pipeline["publication"]["build_key"],
            json.loads(
                (
                    published.root / "PUBLICATION-BUILD.json"
                ).read_text(encoding="utf-8")
            )["build_key"],
        )
        self.assertTrue((published.root / "sources" / "v1" / f"{game['game_id']}.json").is_file())
        repeated = publish_day(
            PublishOptions(
                repository_root=fixture.root,
                game_date=finalized.game_date,
                run_id=finalized.run_id,
                v1_root=v1_root,
                fitted_path=fixture.fitted_path,
                config_path=fixture.config_path,
                clock=lambda: datetime.fromisoformat(
                    "2026-07-23T17:35:00+09:00"
                ),
            )
        )
        self.assertEqual(repeated.root, published.root)
        self.assertEqual(repeated.checksums, published.checksums)
        repeated_pipeline = json.loads(
            (repeated.root / "pipeline-run.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            repeated_pipeline["publication"]["published_at"],
            "2026-07-23T17:30:00+09:00",
        )

        shutil.rmtree(fixture.root / "cache")
        replay = publisher_module.project_live_slate(
            manifest_path=published.root / "v2-input" / "manifest.json",
            fitted_path=(
                published.root
                / "sources"
                / "runtime"
                / "fitted-artifact.json"
            ),
            config_path=(
                published.root
                / "sources"
                / "runtime"
                / "config-snapshot.yaml"
            ),
            repository_root=published.root / "v2-input",
            mode="prospective",
            output_root=fixture.root / "relocated-v2-output",
            report_root=fixture.root / "relocated-v2-reports",
            v1_root=published.root / "sources" / "v1",
            shadow_start_path=None,
        )
        self.assertEqual(replay["projected"], 1)
        self.assertEqual(replay["blocked"], 0)

    def test_publish_day_reuses_validated_precomputed_v2_result(self):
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
            (finalized.staging_root / "analysis-packet.json").read_text(
                encoding="utf-8"
            )
        )
        v1_root = fixture.root / "v1"
        v1_root.mkdir()
        fixture._write_v1(
            v1_root,
            game_id=game["game_id"],
            frozen_input_hash=packet["frozen_input_hash"],
            home_team="LG",
        )
        result_path = (
            finalized.staging_root
            / "v2-output"
            / finalized.game_date.isoformat()
            / "slate.json"
        )

        with patch(
            "analysis_tools.pregame_pipeline.publisher.project_live_slate"
        ) as project:
            published = publish_day(
                PublishOptions(
                    repository_root=fixture.root,
                    game_date=finalized.game_date,
                    run_id=finalized.run_id,
                    v1_root=v1_root,
                    fitted_path=fixture.fitted_path,
                    config_path=fixture.config_path,
                    clock=lambda: datetime.fromisoformat(
                        "2026-07-23T17:30:00+09:00"
                    ),
                    precomputed_v2_result_path=result_path,
                )
            )

        project.assert_not_called()
        self.assertTrue(verify_checksums(published.root))
        self.assertTrue(
            (
                published.root
                / "derived"
                / "v2-output"
                / finalized.game_date.isoformat()
                / "slate.json"
            ).is_file()
        )
        final_slate_path = (
            published.root
            / "derived"
            / "v2-output"
            / finalized.game_date.isoformat()
            / "slate.json"
        )
        final_slate = json.loads(final_slate_path.read_text(encoding="utf-8"))
        final_row = final_slate["games"][game["game_id"]]
        self.assertEqual(
            Path(final_slate["artifact_root"]),
            published.root / "derived" / "v2-output",
        )
        self.assertEqual(
            Path(final_row["artifact_path"]),
            published.root
            / "derived"
            / "v2-output"
            / finalized.game_date.isoformat()
            / f"{game['game_id']}.json",
        )

        shutil.rmtree(fixture.root / "cache")
        final_artifact_path = published.root / final_row["artifact_path"]
        final_artifact = json.loads(
            final_artifact_path.read_text(encoding="utf-8")
        )
        self.assertTrue(final_artifact_path.is_file())
        self.assertEqual(
            final_row["artifact_hash"],
            "sha256:"
            + hashlib.sha256(final_artifact_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(
            final_artifact["artifact_hash"],
            publisher_module._hash_json(
                {
                    key: value
                    for key, value in final_artifact.items()
                    if key != "artifact_hash"
                }
            ),
        )
        self.assertTrue(verify_checksums(published.root))
        self.assertIn(
            game["game_id"],
            publisher_module.render_live_slate_report(final_slate),
        )

    def test_precomputed_v2_pins_validated_artifact_bytes_once(self):
        fixture, game_id, options, result_path = self.precomputed_fixture()
        artifact_path = result_path.parent / f"{game_id}.json"
        validated_bytes = artifact_path.read_bytes()
        replacement = json.loads(validated_bytes)
        replacement["quality"]["race_marker"] = "replacement-after-validation"
        replacement["artifact_hash"] = publisher_module._hash_json(
            {
                key: value
                for key, value in replacement.items()
                if key != "artifact_hash"
            }
        )
        replacement_bytes = publisher_module.canonical_json_bytes(replacement)
        original_read = publisher_module._read_pinned_file
        raced = False

        def read_then_replace(path):
            nonlocal raced
            pinned = original_read(path)
            if Path(path) == artifact_path and not raced:
                raced = True
                artifact_path.write_bytes(replacement_bytes)
                artifact_path.write_bytes(validated_bytes)
            return pinned

        with patch.object(
            publisher_module,
            "_read_pinned_file",
            side_effect=read_then_replace,
        ):
            published = publish_day(options)

        final_artifact = (
            published.root
            / "derived"
            / "v2-output"
            / options.game_date.isoformat()
            / f"{game_id}.json"
        )
        self.assertTrue(raced)
        self.assertEqual(final_artifact.read_bytes(), validated_bytes)

    def test_precomputed_v2_pins_runtime_bytes_for_hash_and_copy(self):
        _fixture, _game_id, options, _result_path = (
            self.precomputed_fixture()
        )
        validated_config = options.config_path.read_bytes()
        replacement_config = validated_config + b"\n# replaced after pin\n"
        original_read = publisher_module._read_pinned_file
        raced = False

        def read_then_replace(path):
            nonlocal raced
            pinned = original_read(path)
            if Path(path) == options.config_path and not raced:
                raced = True
                options.config_path.write_bytes(replacement_config)
                options.config_path.write_bytes(validated_config)
            return pinned

        with patch.object(
            publisher_module,
            "_read_pinned_file",
            side_effect=read_then_replace,
        ):
            published = publish_day(options)

        final_config = (
            published.root
            / "sources"
            / "runtime"
            / "config-snapshot.yaml"
        )
        marker = json.loads(
            (published.root / "PUBLICATION-BUILD.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertTrue(raced)
        self.assertEqual(final_config.read_bytes(), validated_config)
        self.assertEqual(
            marker["inputs"]["config_hash"],
            "sha256:" + hashlib.sha256(validated_config).hexdigest(),
        )

    def test_precomputed_v2_rejects_rehashed_misbound_provenance(self):
        mutations = {
            "config_hash": "sha256:" + "1" * 64,
            "feature_schema_hash": "sha256:" + "2" * 64,
            "parameter_hash": "sha256:" + "3" * 64,
            "fitted_artifact_hash": "sha256:" + "4" * 64,
            "fitted_artifact_revision": "sha256:" + "5" * 64,
            "source_hashes": ["sha256:" + "6" * 64],
            "source_timestamps": {},
            "fitted": {},
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                _fixture, game_id, options, result_path = (
                    self.precomputed_fixture()
                )
                artifact_path = result_path.parent / f"{game_id}.json"
                artifact = json.loads(
                    artifact_path.read_text(encoding="utf-8")
                )
                artifact["provenance"][field] = value
                artifact["artifact_hash"] = publisher_module._hash_json(
                    {
                        key: item
                        for key, item in artifact.items()
                        if key != "artifact_hash"
                    }
                )
                artifact_path.write_bytes(
                    publisher_module.canonical_json_bytes(artifact)
                )
                slate = json.loads(result_path.read_text(encoding="utf-8"))
                slate["games"][game_id]["artifact_hash"] = artifact[
                    "artifact_hash"
                ]
                slate["slate_hash"] = publisher_module._hash_json(
                    {
                        key: item
                        for key, item in slate.items()
                        if key not in {"slate_hash", "slate_path"}
                    }
                )
                result_path.write_bytes(
                    publisher_module.canonical_json_bytes(slate)
                )

                with self.assertRaisesRegex(
                    ValueError, "precomputed V2 result artifact contract"
                ):
                    publish_day(options)

    def test_publish_day_rejects_precomputed_v2_result_outside_run(self):
        options, _staging = self._publish_options_fixture(self.root)
        outside = self.root / "outside-slate.json"
        outside.write_text("{}", encoding="utf-8")

        with patch(
            "analysis_tools.pregame_pipeline.publisher.project_live_slate"
        ) as project:
            with self.assertRaisesRegex(
                ValueError,
                "precomputed V2 result",
            ):
                publish_day(
                    replace(
                        options,
                        precomputed_v2_result_path=outside,
                    )
                )

        project.assert_not_called()

    def test_publication_clock_at_first_pitch_is_rejected(self):
        options, _source = self._publish_options_fixture(self.root)
        late = replace(
            options,
            clock=lambda: datetime.fromisoformat(
                "2026-07-23T18:30:00+09:00"
            ),
        )

        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ),
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
            self.assertRaisesRegex(
                ValueError,
                "publication time must be strictly before first pitch",
            ),
        ):
            publish_day(late)

    def test_commit_cutoff_crossing_cleans_temporary_and_retry_succeeds(self):
        options, _source = self._publish_options_fixture(self.root)
        ticks = iter(
            (
                datetime.fromisoformat("2026-07-23T17:20:00+09:00"),
                datetime.fromisoformat("2026-07-23T17:25:00+09:00"),
                datetime.fromisoformat("2026-07-23T18:30:00+09:00"),
            )
        )
        crossing = replace(options, clock=lambda: next(ticks))
        final_root = (
            self.root / "data" / "pregame" / "2026-07-23" / "final"
        )
        temporary = final_root.parent / ".final.fixture-run.tmp"

        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ),
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
        ):
            with self.assertRaisesRegex(
                ValueError,
                "publication time must be strictly before first pitch",
            ):
                publish_day(crossing)

            self.assertFalse(final_root.exists())
            self.assertFalse(temporary.exists())

            corrected = replace(
                options,
                clock=lambda: datetime.fromisoformat(
                    "2026-07-23T17:30:00+09:00"
                ),
            )
            published = publish_day(corrected)

        self.assertEqual(published.root, final_root.resolve())
        self.assertTrue(verify_checksums(published.root))

    def test_partial_copytree_failure_cleans_temporary_and_retry_succeeds(self):
        run = self.fixture_run(run_id="partial-copy-run")
        temporary = (
            self.root
            / "data"
            / "pregame"
            / "2026-07-23"
            / ".final.partial-copy-run.tmp"
        )

        def fail_after_creating_destination(_source, destination, **_kwargs):
            destination = Path(destination)
            destination.mkdir(parents=True)
            (destination / "partial").write_text("incomplete", encoding="utf-8")
            raise OSError("forced partial copytree failure")

        with (
            patch.object(
                publisher_module.shutil,
                "copytree",
                side_effect=fail_after_creating_destination,
            ),
            self.assertRaisesRegex(OSError, "forced partial copytree failure"),
        ):
            publish_run(run, repository_root=self.root)

        self.assertFalse(temporary.exists())

        published = publish_run(run, repository_root=self.root)

        self.assertEqual(
            published.root,
            (
                self.root / "data" / "pregame" / "2026-07-23" / "final"
            ).resolve(),
        )
        self.assertTrue(verify_checksums(published.root))

    def test_publish_run_cleans_every_retryable_commit_failure(self):
        phases = (
            "checksum",
            "fsync",
            "prepare_callback",
            "before_callback",
            "rename",
        )
        for phase in phases:
            with self.subTest(phase=phase):
                run = self.fixture_run(run_id=f"{phase}-run")
                kwargs = {}

                def fail_before():
                    raise RuntimeError(f"forced {phase} failure")

                def fail_prepare(*_args):
                    raise RuntimeError(f"forced {phase} failure")

                if phase == "prepare_callback":
                    kwargs["prepare_commit"] = fail_prepare
                    context = patch.object(
                        publisher_module, "_checksums_for", wraps=publisher_module._checksums_for
                    )
                elif phase == "before_callback":
                    kwargs["before_commit"] = fail_before
                    context = patch.object(
                        publisher_module, "_checksums_for", wraps=publisher_module._checksums_for
                    )
                else:
                    target = {
                        "checksum": "_checksums_for",
                        "fsync": "_fsync_tree",
                    }.get(phase)
                    if target is not None:
                        context = patch.object(
                            publisher_module,
                            target,
                            side_effect=RuntimeError(
                                f"forced {phase} failure"
                            ),
                        )
                    else:
                        context = patch.object(
                            publisher_module.os,
                            "rename",
                            side_effect=RuntimeError(
                                f"forced {phase} failure"
                            ),
                        )

                with context, self.assertRaisesRegex(
                    RuntimeError, f"forced {phase} failure"
                ):
                    publish_run(
                        run,
                        repository_root=self.root,
                        **kwargs,
                    )

                temporary = (
                    self.root
                    / "data"
                    / "pregame"
                    / "2026-07-23"
                    / f".final.{phase}-run.tmp"
                )
                self.assertFalse(temporary.exists())

    def test_publish_day_rejects_tampered_staging_bundle_checksum(self):
        options, source = self._publish_options_fixture(self.root)
        (source / "v2-input" / "final-snapshot.json").write_text(
            '{"tampered":true}\n', encoding="utf-8"
        )

        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ) as project,
            self.assertRaisesRegex(
                ValueError,
                "checksum marker does not match bundle",
            ),
        ):
            publish_day(options)

        project.assert_not_called()
        self.assertEqual(
            [
                path
                for path in source.parent.iterdir()
                if path.name.startswith(".publish-")
                and path.name.endswith(".tmp")
            ],
            [],
        )

    def test_publish_day_rejects_every_canonical_v1_binding_before_commit(self):
        cases = (
            ("scheduled_first_pitch", "scheduled first pitch mismatch"),
            ("away_team_id", "team identity mismatch"),
            ("home_team_id", "team identity mismatch"),
        )
        for field, message in cases:
            with self.subTest(field=field), TemporaryDirectory() as raw:
                root = Path(raw)
                options, source = self._publish_options_fixture(root)
                capture_path = (
                    options.v1_root / "20260723-NC-LG.json"
                )
                capture = json.loads(
                    capture_path.read_text(encoding="utf-8")
                )
                snapshot_path = (
                    source / "v2-input" / "final-snapshot.json"
                )
                snapshot = json.loads(
                    snapshot_path.read_text(encoding="utf-8")
                )
                if field == "scheduled_first_pitch":
                    capture["scheduled_first_pitch"] = (
                        "2026-07-23T18:00:00+09:00"
                    )
                    self._write_json(capture_path, capture)
                elif field == "away_team_id":
                    capture = json.loads(
                        json.dumps(capture).replace('"LG"', '"NC"')
                    )
                    self._write_json(capture_path, capture)
                    snapshot["games"][0]["away_team_id"] = "HH"
                    self._rewrite_frozen_snapshot(source, snapshot)
                else:
                    snapshot["games"][0]["home_team_id"] = "KIA"
                    self._rewrite_frozen_snapshot(source, snapshot)

                with (
                    patch.object(
                        publisher_module, "project_live_slate"
                    ) as project,
                    self.assertRaisesRegex(ValueError, message),
                ):
                    publish_day(options)

                project.assert_not_called()
                self.assertFalse(
                    (
                        root
                        / "data"
                        / "pregame"
                        / "2026-07-23"
                        / "final"
                    ).exists()
                )
                self.assertEqual(
                    [
                        path
                        for path in source.parent.iterdir()
                        if path.name.startswith(".publish-")
                        and path.name.endswith(".tmp")
                    ],
                    [],
                )

    def test_failed_v2_build_is_retained_but_retry_materializes_a_fresh_build(self):
        options, source = self._publish_options_fixture(self.root)
        with (
            patch(
                "analysis_tools.pregame_pipeline.publisher.project_live_slate",
                side_effect=[RuntimeError("forced V2 failure"), {"blocked": 0}],
            ) as project,
            patch(
                "analysis_tools.pregame_pipeline.publisher.render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "forced V2 failure"):
                publish_day(options)

            published = publish_day(options)

        self.assertEqual(project.call_count, 2)
        self.assertTrue((published.root / "final-review.md").is_file())
        self.assertTrue(
            (published.root / "v2-prospective-supplement.md").is_file()
        )
        failed = [
            path
            for path in source.parent.iterdir()
            if path.name.startswith(".publish-") and path.name.endswith(".tmp")
        ]
        self.assertEqual(len(failed), 1)
        self.assertFalse((failed[0] / "final-review.md").exists())

    def test_custom_report_runs_before_checksums_and_is_covered_by_them(self):
        options, _source = self._publish_options_fixture(self.root)
        calls = []

        def renderer(packet, v1_root, game_ids, v2_result):
            build_root = Path(v1_root).parents[1]
            self.assertFalse((build_root / "SHA256SUMS").exists())
            calls.append(
                (
                    packet["frozen_input_hash"],
                    tuple(game_ids),
                    v2_result["blocked"],
                )
            )
            return "# 확정 라인업 보고서\n"

        renderer.publication_identity = "tests.confirmed-report.v1"
        renderer.publication_revision = "confirmed-report-test-v1"
        renderer.publication_config = {"language": "ko"}
        options = replace(options, report_renderer=renderer)
        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ),
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
        ):
            published = publish_day(options)

        self.assertEqual(
            calls,
            [
                (
                    "sha256:" + "a" * 64,
                    ("20260723-NC-LG",),
                    0,
                )
            ],
        )
        self.assertEqual(
            (published.root / "final-review.md").read_text(encoding="utf-8"),
            "# 확정 라인업 보고서\n",
        )
        self.assertIn("final-review.md", published.checksums)
        self.assertTrue(verify_checksums(published.root))

    def test_report_renderer_failure_leaves_no_final_publication(self):
        options, source = self._publish_options_fixture(self.root)

        def renderer(_packet, _v1_root, _game_ids, _v2_result):
            raise RuntimeError("forced report failure")

        renderer.publication_identity = "tests.failing-report.v1"
        renderer.publication_revision = "failing-report-test-v1"
        renderer.publication_config = {}
        options = replace(options, report_renderer=renderer)
        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ),
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
            self.assertRaisesRegex(RuntimeError, "forced report failure"),
        ):
            publish_day(options)

        self.assertFalse(
            (
                self.root
                / "data"
                / "pregame"
                / options.game_date.isoformat()
                / "final"
            ).exists()
        )
        failed = [
            path
            for path in source.parent.iterdir()
            if path.name.startswith(".publish-") and path.name.endswith(".tmp")
        ]
        self.assertEqual(len(failed), 1)
        self.assertFalse((failed[0] / "final-review.md").exists())

    def test_custom_and_default_renderers_cannot_reuse_each_others_builds(self):
        for first_custom in (False, True):
            with self.subTest(first_custom=first_custom), TemporaryDirectory() as raw:
                root = Path(raw)
                options, _source = self._publish_options_fixture(root)

                def renderer(_packet, _v1_root, _game_ids, _v2_result):
                    return "# Custom report\n"

                renderer.publication_identity = "tests.custom-report.v1"
                renderer.publication_revision = "custom-report-test-v1"
                renderer.publication_config = {"edition": 1}
                custom = replace(options, report_renderer=renderer)
                first = custom if first_custom else options
                second = options if first_custom else custom
                with (
                    patch.object(
                        publisher_module,
                        "project_live_slate",
                        return_value={"blocked": 0},
                    ) as project,
                    patch.object(
                        publisher_module,
                        "render_live_slate_report",
                        return_value="# V2 supplement\n",
                    ),
                ):
                    publish_day(first)
                    with self.assertRaisesRegex(
                        FileExistsError, "immutable FINAL output differs"
                    ):
                        publish_day(second)

                self.assertEqual(project.call_count, 2)

    def test_renderer_identity_and_config_participate_in_build_contract(self):
        options, source = self._publish_options_fixture(self.root)
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }
        default_contract = publisher_module._build_input_contract(
            options=options, **arguments
        )

        def renderer(_packet, _v1_root, _game_ids, _v2_result):
            return "# report\n"

        renderer.publication_identity = "tests.contract-report.v1"
        renderer.publication_revision = "contract-report-test-v1"
        renderer.publication_config = {"edition": 1}
        custom_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        renderer.publication_config = {"edition": 2}
        changed_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertNotIn("report_renderer", default_contract)
        self.assertEqual(
            custom_contract["report_renderer"]["identity"],
            "tests.contract-report.v1",
        )
        self.assertEqual(
            custom_contract["report_renderer"]["config"],
            {"edition": 1},
        )
        self.assertEqual(
            custom_contract["report_renderer"]["implementation"][
                "publication_revision"
            ],
            "contract-report-test-v1",
        )
        self.assertRegex(
            custom_contract["report_renderer"]["implementation"][
                "runtime_sha256"
            ],
            r"^sha256:[0-9a-f]{64}$",
        )
        self.assertNotEqual(custom_contract, changed_contract)

    def test_loaded_renderer_fingerprint_is_independent_of_later_disk_changes(self):
        options, source = self._publish_options_fixture(self.root)
        module_path = self.root / "contract_renderer.py"

        def load_renderer(source_text):
            module_path.write_text(source_text, encoding="utf-8")
            spec = importlib.util.spec_from_file_location(
                "contract_renderer", module_path
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            renderer = module.render
            renderer.publication_identity = "tests.source-report.v1"
            renderer.publication_config = {"language": "ko"}
            return renderer

        first = load_renderer(
            "def render(*_args):\n    return '# first\\n'\n",
        )
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }
        first_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=first),
            **arguments,
        )
        second = load_renderer(
            "def render(*_args):\n    return '# second\\n'\n",
        )
        first_after_disk_change = publisher_module._build_input_contract(
            options=replace(options, report_renderer=first),
            **arguments,
        )
        second_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=second),
            **arguments,
        )

        self.assertEqual(first_contract, first_after_disk_change)
        self.assertNotEqual(
            first_contract["report_renderer"]["implementation"],
            second_contract["report_renderer"]["implementation"],
        )

    def test_json_safe_renderer_global_value_changes_runtime_contract(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_global_renderer")
        exec(
            compile(
                "STATE = {'label': 'first'}\n"
                "def render(*_args):\n"
                "    return STATE['label']\n",
                "<runtime-global-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-global-report.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        first = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        module.STATE["label"] = "second"
        second = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertNotEqual(first, second)

    def test_confirmed_report_container_globals_change_runtime_contract(self):
        options, source = self._publish_options_fixture(self.root)
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }
        globals_ = render_confirmed_report.__globals__
        original_order = globals_["_PRODUCT_ORDER"]
        original_sides = globals_["_SIDE_PRODUCTS"]
        try:
            baseline = publisher_module._build_input_contract(
                options=replace(
                    options,
                    report_renderer=render_confirmed_report,
                ),
                **arguments,
            )
            globals_["_PRODUCT_ORDER"] = tuple(reversed(original_order))
            changed_order = publisher_module._build_input_contract(
                options=replace(
                    options,
                    report_renderer=render_confirmed_report,
                ),
                **arguments,
            )
            globals_["_PRODUCT_ORDER"] = original_order
            globals_["_SIDE_PRODUCTS"] = frozenset(
                {*original_sides, "full_game_handicap"}
            )
            changed_sides = publisher_module._build_input_contract(
                options=replace(
                    options,
                    report_renderer=render_confirmed_report,
                ),
                **arguments,
            )
        finally:
            globals_["_PRODUCT_ORDER"] = original_order
            globals_["_SIDE_PRODUCTS"] = original_sides

        self.assertNotEqual(baseline, changed_order)
        self.assertNotEqual(baseline, changed_sides)

    def test_runtime_container_kind_and_members_change_contract(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_container_renderer")
        exec(
            compile(
                "STATE = (1, 2)\n"
                "def render(*_args):\n"
                "    return str(STATE)\n",
                "<runtime-container-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-container-report.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        tuple_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        module.STATE = [1, 2]
        list_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        module.STATE = frozenset({1, 2})
        frozenset_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        module.STATE = frozenset({1, 3})
        changed_member_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertNotEqual(tuple_contract, list_contract)
        self.assertNotEqual(list_contract, frozenset_contract)
        self.assertNotEqual(frozenset_contract, changed_member_contract)

    def test_nonfinite_runtime_globals_are_never_authorized(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_nonfinite_renderer")
        exec(
            compile(
                "STATE = 0.0\n"
                "def render(*_args):\n"
                "    return str(STATE)\n",
                "<runtime-nonfinite-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-nonfinite-report.v1"
        renderer.publication_revision = "runtime-nonfinite-v1"
        renderer.publication_config = {"state": "explicit"}
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                module.STATE = value
                with self.assertRaisesRegex(ValueError, "finite"):
                    publisher_module._build_input_contract(
                        options=replace(
                            options,
                            report_renderer=renderer,
                        ),
                        **arguments,
                    )

    def test_function_attributes_and_annotations_change_runtime_contract(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_function_state_renderer")
        exec(
            compile(
                "def helper():\n"
                "    return helper.state\n"
                "helper.state = 'helper-first'\n"
                "def render(*_args) -> str:\n"
                "    return render.state + helper()\n"
                "render.state = 'render-first'\n",
                "<runtime-function-state-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-function-state.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        baseline = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        renderer.state = "render-second"
        render_state = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        renderer.state = "render-first"
        module.helper.state = "helper-second"
        helper_state = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        module.helper.state = "helper-first"
        renderer.__annotations__["return"] = "bytes"
        annotations = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertNotEqual(baseline, render_state)
        self.assertNotEqual(baseline, helper_state)
        self.assertNotEqual(baseline, annotations)

    def test_unsupported_function_annotation_requires_explicit_authority(self):
        options, source = self._publish_options_fixture(self.root)

        def renderer(*_args):
            return "# report\n"

        renderer.__annotations__["return"] = object()
        renderer.publication_identity = "tests.runtime-annotation-state.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        with self.assertRaisesRegex(ValueError, "publication revision"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.publication_revision = "runtime-annotation-v1"
        renderer.publication_config = {"return_type": "object"}
        contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        self.assertRegex(
            contract["report_renderer"]["implementation"]["runtime_sha256"],
            r"^sha256:[0-9a-f]{64}$",
        )

    def test_typed_renderer_and_helper_do_not_require_explicit_authority(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_typed_renderer")
        module.__dict__["Path"] = Path
        exec(
            compile(
                "def helper(value: Path) -> dict[str, Path | None]:\n"
                "    return {'value': value}\n"
                "def render(*_args) -> Path | None:\n"
                "    return helper(None)['value']\n",
                "<runtime-typed-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-typed-report.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        baseline = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        module.helper.__annotations__["return"] = dict[str, str]
        changed = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertNotEqual(baseline, changed)

    def test_runtime_renderer_annotation_read_requires_explicit_authority(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_renderer_annotation_reader")
        exec(
            compile(
                "class Strategy:\n"
                "    label = 'first'\n"
                "def render(*_args):\n"
                "    def annotation():\n"
                "        return render.__annotations__['return']\n"
                "    return annotation().label\n",
                "<runtime-renderer-annotation-reader>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.__annotations__["return"] = module.Strategy
        renderer.publication_identity = (
            "tests.runtime-renderer-annotation-reader.v1"
        )
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        for label in ("first", "second"):
            module.Strategy.label = label
            with self.subTest(label=label):
                with self.assertRaisesRegex(
                    ValueError,
                    "publication revision",
                ):
                    publisher_module._build_input_contract(
                        options=replace(
                            options,
                            report_renderer=renderer,
                        ),
                        **arguments,
                    )

    def test_runtime_helper_annotation_read_requires_explicit_authority(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_helper_annotation_reader")
        exec(
            compile(
                "class Strategy:\n"
                "    label = 'first'\n"
                "def helper():\n"
                "    return helper.__annotations__['return'].label\n"
                "def render(*_args):\n"
                "    return helper()\n",
                "<runtime-helper-annotation-reader>",
                "exec",
            ),
            module.__dict__,
        )
        module.helper.__annotations__["return"] = module.Strategy
        renderer = module.render
        renderer.publication_identity = (
            "tests.runtime-helper-annotation-reader.v1"
        )
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        for label in ("first", "second"):
            module.Strategy.label = label
            with self.subTest(label=label):
                with self.assertRaisesRegex(
                    ValueError,
                    "publication revision",
                ):
                    publisher_module._build_input_contract(
                        options=replace(
                            options,
                            report_renderer=renderer,
                        ),
                        **arguments,
                    )

    def test_runtime_annotation_read_accepts_explicit_authority(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_authorized_annotation_reader")
        exec(
            compile(
                "class Strategy:\n"
                "    label = 'first'\n"
                "def helper():\n"
                "    return helper.__annotations__['return'].label\n"
                "def render(*_args):\n"
                "    return helper()\n",
                "<runtime-authorized-annotation-reader>",
                "exec",
            ),
            module.__dict__,
        )
        module.helper.__annotations__["return"] = module.Strategy
        renderer = module.render
        renderer.publication_identity = (
            "tests.runtime-authorized-annotation-reader.v1"
        )
        renderer.publication_revision = "runtime-annotation-reader-v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        renderer.publication_config = {"strategy_label": "first"}
        first = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        module.Strategy.label = "second"
        renderer.publication_config = {"strategy_label": "second"}
        second = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertNotEqual(first, second)
        self.assertEqual(
            second["report_renderer"]["implementation"][
                "publication_revision"
            ],
            "runtime-annotation-reader-v1",
        )

    def test_executable_class_global_requires_explicit_authority(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_class_global_renderer")
        exec(
            compile(
                "class Strategy:\n"
                "    label = 'first'\n"
                "def render(*_args):\n"
                "    return Strategy.label\n",
                "<runtime-class-global-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-class-global.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        with self.assertRaisesRegex(ValueError, "publication revision"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.publication_revision = "runtime-class-global-v1"
        renderer.publication_config = {"strategy_label": "first"}
        first = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        renderer.publication_config = {"strategy_label": "second"}
        second = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertNotEqual(first, second)

    def test_executable_module_global_requires_explicit_authority(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_module_global_renderer")
        strategy_module = types.ModuleType("runtime_strategy_module")
        strategy_module.label = "first"
        module.__dict__["STRATEGY"] = strategy_module
        exec(
            compile(
                "def render(*_args):\n"
                "    return STRATEGY.label\n",
                "<runtime-module-global-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-module-global.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        with self.assertRaisesRegex(ValueError, "publication revision"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.publication_revision = "runtime-module-global-v1"
        renderer.publication_config = {"strategy_label": "first"}
        first = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        renderer.publication_config = {"strategy_label": "second"}
        second = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertNotEqual(first, second)

    def test_explicit_authority_preserves_unsupported_nested_defaults(self):
        options, source = self._publish_options_fixture(self.root)

        def renderer(value=([{1: "opaque"}],), *_args):
            return str(value)

        renderer.publication_identity = "tests.runtime-default-authority.v1"
        renderer.publication_revision = "runtime-default-authority-v1"
        renderer.publication_config = {"default": "opaque"}
        contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            source=source,
            frozen_input_hash="sha256:" + "a" * 64,
            game_ids=("20260723-NC-LG",),
            v1_root=options.v1_root,
        )

        self.assertRegex(
            contract["report_renderer"]["implementation"]["runtime_sha256"],
            r"^sha256:[0-9a-f]{64}$",
        )

    def test_explicit_authority_preserves_unsupported_function_attributes(self):
        options, source = self._publish_options_fixture(self.root)

        def renderer(*_args):
            return str(renderer.state)

        renderer.state = [{1: "opaque"}]
        renderer.publication_identity = "tests.runtime-attribute-authority.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }
        with self.assertRaisesRegex(ValueError, "publication revision"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.publication_revision = "runtime-attribute-authority-v1"
        renderer.publication_config = {"state": "opaque"}
        contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        self.assertRegex(
            contract["report_renderer"]["implementation"]["runtime_sha256"],
            r"^sha256:[0-9a-f]{64}$",
        )

    def test_runtime_container_cycles_fail_closed_without_recursion_error(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_cycle_renderer")
        exec(
            compile(
                "STATE = []\n"
                "def render(value=None, *_args):\n"
                "    return str(STATE) + str(value)\n",
                "<runtime-cycle-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-cycle-report.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        config_cycle = []
        config_cycle.append(config_cycle)
        renderer.publication_config = {"cycle": config_cycle}
        with self.assertRaisesRegex(ValueError, "cyclic container"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        del renderer.publication_config
        tuple_link = []
        default_cycle = (tuple_link,)
        tuple_link.append(default_cycle)
        renderer.__defaults__ = (default_cycle,)
        with self.assertRaisesRegex(ValueError, "cyclic"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.__defaults__ = (None,)
        global_cycle = {}
        global_cycle["self"] = global_cycle
        module.STATE = global_cycle
        with self.assertRaisesRegex(ValueError, "cyclic"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

    def test_shared_acyclic_runtime_containers_are_deterministic(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_shared_renderer")
        exec(
            compile(
                "SHARED = ['stable']\n"
                "STATE = [SHARED, SHARED]\n"
                "def render(*_args):\n"
                "    return str(STATE)\n",
                "<runtime-shared-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-shared-report.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        first = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        second = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertEqual(first, second)

    def test_unsafe_renderer_global_requires_explicit_authority(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_unsafe_renderer")
        exec(
            compile(
                "STATE = object()\n"
                "def render(*_args):\n"
                "    return str(type(STATE).__name__)\n",
                "<runtime-unsafe-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-unsafe-report.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        with self.assertRaisesRegex(ValueError, "publication revision"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.publication_revision = "runtime-unsafe-v1"
        renderer.publication_config = {"state": "opaque-object"}
        contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        self.assertRegex(
            contract["report_renderer"]["implementation"]["runtime_sha256"],
            r"^sha256:[0-9a-f]{64}$",
        )

    def test_runtime_fingerprint_is_repeatable_and_contains_no_addresses(self):
        options, source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_deterministic_renderer")
        exec(
            compile(
                "VALUES = ['one', 'two']\n"
                "def helper(value='!'):\n"
                "    return value\n"
                "def render(*_args):\n"
                "    return ','.join(VALUES) + helper()\n",
                "<runtime-deterministic-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-deterministic-report.v1"
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        first = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        second = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertEqual(first, second)
        serialized = json.dumps(first, sort_keys=True)
        self.assertNotRegex(serialized, r"0x[0-9a-fA-F]+")

    def test_renderer_without_source_requires_explicit_revision(self):
        options, source = self._publish_options_fixture(self.root)

        renderer_type = type(
            "SourceLessRenderer",
            (),
            {
                "__module__": "missing_renderer_module",
                "__call__": lambda self, *_args: "# report\n",
            },
        )
        renderer = renderer_type()
        renderer.publication_identity = "tests.partial-report.v1"
        renderer.publication_config = {}
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        with self.assertRaisesRegex(ValueError, "publication revision"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.publication_revision = "sha256:" + "b" * 64
        contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        self.assertEqual(
            contract["report_renderer"]["implementation"][
                "publication_revision"
            ],
            "sha256:" + "b" * 64,
        )
        self.assertRegex(
            contract["report_renderer"]["implementation"][
                "runtime_sha256"
            ],
            r"^sha256:[0-9a-f]{64}$",
        )

    def test_stateful_callable_requires_revision_and_explicit_config(self):
        options, source = self._publish_options_fixture(self.root)

        class Renderer:
            publication_identity = "tests.callable-object.v1"

            def __init__(self, label):
                self.label = label

            def __call__(self, *_args):
                return f"# {self.label}\n"

        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }
        renderer = Renderer("first")

        with self.assertRaisesRegex(ValueError, "publication revision"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.publication_revision = "   "
        with self.assertRaisesRegex(ValueError, "publication revision"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.publication_revision = "renderer-v1"
        with self.assertRaisesRegex(ValueError, "publication config"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=renderer),
                **arguments,
            )

        renderer.publication_config = {"label": "first"}
        first_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        second = Renderer("second")
        second.publication_revision = "renderer-v1"
        second.publication_config = {"label": "second"}
        second_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=second),
            **arguments,
        )

        self.assertNotEqual(first_contract, second_contract)
        self.assertEqual(
            first_contract["report_renderer"]["implementation"][
                "publication_revision"
            ],
            "renderer-v1",
        )
        self.assertRegex(
            first_contract["report_renderer"]["implementation"][
                "runtime_sha256"
            ],
            r"^sha256:[0-9a-f]{64}$",
        )

    def test_partial_renderers_fail_closed_and_state_config_prevents_reuse(self):
        options, source = self._publish_options_fixture(self.root)

        def render_label(label, *_args):
            return f"# {label}\n"

        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }
        first = partial(render_label, "first")
        first.publication_identity = "tests.partial-report.v1"

        with self.assertRaisesRegex(ValueError, "publication revision"):
            publisher_module._build_input_contract(
                options=replace(options, report_renderer=first),
                **arguments,
            )

        first.publication_revision = "partial-v1"
        first.publication_config = {"label": "first"}
        second = partial(render_label, "second")
        second.publication_identity = "tests.partial-report.v1"
        second.publication_revision = "partial-v1"
        second.publication_config = {"label": "second"}

        first_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=first),
            **arguments,
        )
        second_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=second),
            **arguments,
        )

        self.assertNotEqual(first_contract, second_contract)

    def test_lambda_closure_and_bound_method_fail_closed(self):
        options, source = self._publish_options_fixture(self.root)
        suffix = "state"

        closure = lambda *_args: f"# {suffix}\n"
        closure.publication_identity = "tests.lambda-report.v1"

        def nested(*_args):
            return f"# {suffix}\n"

        nested.publication_identity = "tests.closure-report.v1"

        class Renderer:
            def render(self, *_args):
                return "# bound\n"

        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }
        for renderer in (closure, nested, Renderer().render):
            with self.subTest(renderer=renderer):
                with self.assertRaisesRegex(ValueError, "publication revision"):
                    publisher_module._build_input_contract(
                        options=replace(options, report_renderer=renderer),
                        **arguments,
                    )

    def test_confirmed_report_pins_strict_json_dependency(self):
        options, source = self._publish_options_fixture(self.root)
        contract = publisher_module._build_input_contract(
            options=replace(
                options,
                report_renderer=render_confirmed_report,
            ),
            source=source,
            frozen_input_hash="sha256:" + "a" * 64,
            game_ids=("20260723-NC-LG",),
            v1_root=options.v1_root,
        )

        dependencies = contract["report_renderer"]["dependencies"]
        self.assertEqual(len(dependencies), 1)
        self.assertEqual(
            dependencies[0]["identity"],
            "analysis_tools.pregame_pipeline.prepared_cache",
        )
        self.assertRegex(
            dependencies[0]["sha256"],
            r"^sha256:[0-9a-f]{64}$",
        )
        self.assertRegex(
            contract["report_renderer"]["implementation"]["runtime_sha256"],
            r"^sha256:[0-9a-f]{64}$",
        )

    def test_publication_ignores_tampered_packet_and_binds_both_reports(self):
        options, source = self._publish_options_fixture(self.root)
        game_id = self._install_short_window_bundle(
            source, confirm_30day=True
        )
        packet = json.loads(
            (source / "analysis-packet.json").read_text(encoding="utf-8")
        )
        packet["confirmed_lineups"][game_id] = {
            "game_id": game_id,
            "away_team_id": "AWAY",
            "home_team_id": "HOME",
            "scheduled_first_pitch": "2026-07-23T18:30:00+09:00",
        }
        packet["batting_cycles"] = {
            "AWAY": _short_window_cycle("AWAY", confirm_30day=False)
        }
        packet_before = deepcopy(packet)
        config_bytes = (
            Path(__file__).resolve().parents[2]
            / "config"
            / "model_v2.yaml"
        ).read_bytes().replace(
            b"cycle_minimum_plate_appearances: 20",
            b"cycle_minimum_plate_appearances: 40",
        )
        rendered_packets = []
        rendered_signals = []

        def renderer(report_packet, *_args, short_window_signals=None):
            rendered_packets.append(report_packet)
            rendered_signals.append(short_window_signals)
            return "# Confirmed report\n"

        options = replace(options, report_renderer=renderer)
        supplement = patch.object(
            publisher_module,
            "render_live_slate_report",
            return_value="# V2 supplement\n",
        )
        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0, "games": {}},
            ),
            supplement as render_supplement,
        ):
            publisher_module._build_publication_staging(
                source=source,
                build_root=self.root / "build",
                options=options,
                packet=packet,
                game_ids=(game_id,),
                runtime_snapshots={
                    "fitted": b"fitted",
                    "config": config_bytes,
                },
                publication_v2_root=self.root / "published-v2",
            )

        self.assertEqual(rendered_packets, [packet_before])
        self.assertEqual(packet, packet_before)
        self.assertNotIn("reporting_config", rendered_packets[0])
        self.assertIn(
            "short_window_signals", render_supplement.call_args.kwargs
        )
        signals = render_supplement.call_args.kwargs["short_window_signals"]
        self.assertEqual(rendered_signals, [signals])
        self.assertEqual(set(signals), {game_id})
        self.assertEqual(signals[game_id][0]["team_id"], "AWAY")
        self.assertEqual(
            signals[game_id][0]["samples"]["minimum_plate_appearances"],
            40,
        )
        self.assertTrue(signals[game_id][0]["suppressed"])

    def test_publication_ignores_stale_packet_cycles(self):
        options, source = self._publish_options_fixture(self.root)
        game_id = self._install_short_window_bundle(
            source, confirm_30day=False
        )
        packet = json.loads(
            (source / "analysis-packet.json").read_text(encoding="utf-8")
        )
        packet["confirmed_lineups"][game_id] = {
            "game_id": game_id,
            "away_team_id": "AWAY",
            "home_team_id": "HOME",
            "scheduled_first_pitch": "2026-07-23T18:30:00+09:00",
        }
        packet["batting_cycles"] = {
            "AWAY": _short_window_cycle("AWAY", confirm_30day=True)
        }
        rendered_signals = []

        def renderer(_packet, *_args, short_window_signals=None):
            rendered_signals.append(short_window_signals)
            return "# Confirmed report\n"

        options = replace(options, report_renderer=renderer)
        supplement = patch.object(
            publisher_module,
            "render_live_slate_report",
            return_value="# V2 supplement\n",
        )
        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0, "games": {}},
            ),
            supplement as render_supplement,
        ):
            publisher_module._build_publication_staging(
                source=source,
                build_root=self.root / "build",
                options=options,
                packet=packet,
                game_ids=(game_id,),
                runtime_snapshots={
                    "fitted": b"fitted",
                    "config": (
                        Path(__file__).resolve().parents[2]
                        / "config"
                        / "model_v2.yaml"
                    ).read_bytes(),
                },
                publication_v2_root=self.root / "published-v2",
            )

        signals = render_supplement.call_args.kwargs[
            "short_window_signals"
        ]
        self.assertEqual(rendered_signals, [signals])
        self.assertTrue(signals[game_id][0]["suppressed"])
        self.assertFalse(
            report_module.short_window_signal(
                packet["batting_cycles"]["AWAY"],
                minimum_plate_appearances=20,
            )["suppressed"]
        )

    def test_loaded_dependency_function_ignores_later_disk_replacement(self):
        options, source = self._publish_options_fixture(self.root)
        module_path = self.root / "runtime_dependency.py"

        def load_dependency(source_text):
            module_path.write_text(source_text, encoding="utf-8")
            spec = importlib.util.spec_from_file_location(
                "runtime_dependency", module_path
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.transform

        dependency = load_dependency(
            "def transform(value):\n    return 'old:' + value\n"
        )

        def renderer(*_args):
            return "# report\n"

        renderer.publication_identity = "tests.loaded-dependency.v1"
        renderer.publication_revision = "loaded-dependency-v1"
        renderer.publication_config = {}
        renderer.publication_dependencies = (dependency,)
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }
        before = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        new_dependency = load_dependency(
            "def transform(value):\n    return 'new-output:' + value\n"
        )
        after = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        renderer.publication_dependencies = (new_dependency,)
        new_contract = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertEqual(before, after)
        self.assertNotEqual(before, new_contract)

    def test_loaded_dependency_container_constants_are_snapshotted(self):
        options, source = self._publish_options_fixture(self.root)
        dependency = types.ModuleType("runtime_container_dependency")
        dependency.ORDER = ("first", "second")
        dependency.SIDES = frozenset({"NC", "LG"})

        def renderer(*_args):
            return "# report\n"

        renderer.publication_identity = "tests.container-dependency.v1"
        renderer.publication_revision = "container-dependency-v1"
        renderer.publication_config = {}
        renderer.publication_dependencies = (
            {
                "identity": dependency.__name__,
                "object": dependency,
                "revision": "container-dependency-v1",
            },
        )
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        baseline = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        dependency.ORDER = tuple(reversed(dependency.ORDER))
        changed_order = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )
        dependency.ORDER = ("first", "second")
        dependency.SIDES = frozenset({"NC", "LG", "KT"})
        changed_sides = publisher_module._build_input_contract(
            options=replace(options, report_renderer=renderer),
            **arguments,
        )

        self.assertNotEqual(baseline, changed_order)
        self.assertNotEqual(baseline, changed_sides)

    def test_loaded_dependency_nonfinite_constant_is_rejected(self):
        options, source = self._publish_options_fixture(self.root)
        dependency = types.ModuleType("runtime_nonfinite_dependency")

        def renderer(*_args):
            return "# report\n"

        renderer.publication_identity = "tests.nonfinite-dependency.v1"
        renderer.publication_revision = "nonfinite-dependency-v1"
        renderer.publication_config = {}
        renderer.publication_dependencies = (
            {
                "identity": dependency.__name__,
                "object": dependency,
                "revision": "nonfinite-dependency-v1",
            },
        )
        arguments = {
            "source": source,
            "frozen_input_hash": "sha256:" + "a" * 64,
            "game_ids": ("20260723-NC-LG",),
            "v1_root": options.v1_root,
        }

        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                dependency.STATE = value
                with self.assertRaisesRegex(ValueError, "finite"):
                    publisher_module._build_input_contract(
                        options=replace(
                            options,
                            report_renderer=renderer,
                        ),
                        **arguments,
                    )

    def test_reuse_recomputes_contract_and_rejects_runtime_mutation(self):
        options, _source = self._publish_options_fixture(self.root)
        module = types.ModuleType("runtime_reuse_renderer")
        exec(
            compile(
                "STATE = {'label': 'stable'}\n"
                "def render(*_args):\n"
                "    return '# ' + STATE['label'] + '\\n'\n",
                "<runtime-reuse-renderer>",
                "exec",
            ),
            module.__dict__,
        )
        renderer = module.render
        renderer.publication_identity = "tests.runtime-reuse-report.v1"
        options = replace(options, report_renderer=renderer)
        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ),
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
        ):
            publish_day(options)

        validate_completed_build = publisher_module._validate_completed_build

        def mutate_during_build_validation(*args, **kwargs):
            result = validate_completed_build(*args, **kwargs)
            module.STATE["label"] = "changed-during-reuse-validation"
            return result

        with (
            patch.object(
                publisher_module,
                "_validate_completed_build",
                side_effect=mutate_during_build_validation,
            ),
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ),
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
            self.assertRaisesRegex(
                ValueError, "publication inputs changed before build reuse"
            ),
        ):
            publish_day(options)


    def test_renderer_config_rejects_nonstandard_json_recursively(self):
        options, _source = self._publish_options_fixture(self.root)

        def renderer(*_args):
            return "# report\n"

        renderer.publication_identity = "tests.strict-config.v1"
        renderer.publication_revision = "strict-config-test-v1"
        for bad in (
            {"nested": [float("nan")]},
            {"nested": {"value": float("inf")}},
            {"nested": {"value": float("-inf")}},
            {"nested": {"value": b"bytes"}},
            {"nested": {"value": {1, 2}}},
            {1: "non-string-key"},
        ):
            with self.subTest(config=repr(bad)):
                renderer.publication_config = bad
                with self.assertRaisesRegex(ValueError, "canonical JSON"):
                    publisher_module._validate_options(
                        replace(options, report_renderer=renderer)
                    )

    def test_arbitrary_preexisting_build_root_is_never_reused(self):
        options, source = self._publish_options_fixture(self.root)
        game_ids = ("20260723-NC-LG",)
        frozen_hash = "sha256:" + "a" * 64
        contract = publisher_module._build_input_contract(
            options=options,
            source=source,
            frozen_input_hash=frozen_hash,
            game_ids=game_ids,
            v1_root=options.v1_root,
        )
        build_key = hashlib.sha256(
            publisher_module.canonical_json_bytes(contract)
        ).hexdigest()
        build_root = (
            source.parent / f"publish-{options.run_id}-{build_key[:20]}"
        )
        build_root.mkdir()
        (build_root / "partial-output.json").write_text(
            "{}", encoding="utf-8"
        )

        with (
            patch(
                "analysis_tools.pregame_pipeline.publisher.project_live_slate"
            ) as project,
            self.assertRaisesRegex(
                FileExistsError,
                "existing publication build is incomplete or invalid",
            ),
        ):
            publish_day(options)

        project.assert_not_called()
        self.assertFalse(
            (self.root / "data" / "pregame" / "2026-07-23").exists()
        )

    def test_changed_build_inputs_force_fresh_v2_materialization(self):
        for changed_input in ("config", "fitted", "source"):
            with self.subTest(changed_input=changed_input), TemporaryDirectory() as raw:
                root = Path(raw)
                options, source = self._publish_options_fixture(root)
                with (
                    patch(
                        "analysis_tools.pregame_pipeline.publisher.project_live_slate",
                        return_value={"blocked": 0},
                    ) as project,
                    patch(
                        "analysis_tools.pregame_pipeline.publisher.render_live_slate_report",
                        return_value="# V2 supplement\n",
                    ),
                ):
                    publish_day(options)
                    if changed_input == "config":
                        options.config_path.write_text(
                            "changed config", encoding="utf-8"
                        )
                    elif changed_input == "fitted":
                        options.fitted_path.write_text(
                            "changed fitted", encoding="utf-8"
                        )
                    else:
                        (source / "analysis-packet.md").write_text(
                            "# Changed packet\n", encoding="utf-8"
                        )

                    with self.assertRaisesRegex(
                        FileExistsError, "immutable FINAL output differs"
                    ):
                        publish_day(options)

                self.assertEqual(project.call_count, 2)

    def test_recovered_build_is_restamped_with_commit_time_and_stable_path(self):
        options, source = self._publish_options_fixture(self.root)
        attempts = iter(
            (
                datetime.fromisoformat("2026-07-23T17:20:00+09:00"),
                datetime.fromisoformat("2026-07-23T17:35:00+09:00"),
                datetime.fromisoformat("2026-07-23T17:36:00+09:00"),
            )
        )
        options = replace(options, clock=lambda: next(attempts))
        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ),
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
            patch.object(
                publisher_module,
                "publish_run",
                side_effect=RuntimeError("interrupted before commit"),
            ),
            self.assertRaisesRegex(RuntimeError, "interrupted before commit"),
        ):
            publish_day(options)

        completed_builds = [
            path
            for path in source.parent.iterdir()
            if path.name.startswith("publish-fixture-run-")
        ]
        self.assertEqual(len(completed_builds), 1)

        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ) as project,
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
        ):
            published = publish_day(options)

        project.assert_not_called()
        pipeline = json.loads(
            (published.root / "pipeline-run.json").read_text(
                encoding="utf-8"
            )
        )
        finalized = json.loads(
            (published.root / "FINALIZED").read_text(encoding="utf-8")
        )
        marker = json.loads(
            (published.root / "PUBLICATION-BUILD.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            pipeline["publication"]["published_at"],
            "2026-07-23T17:35:00+09:00",
        )
        self.assertEqual(
            finalized["published_at"],
            "2026-07-23T17:35:00+09:00",
        )
        self.assertEqual(Path(pipeline["staging_root"]), published.root)
        self.assertTrue(Path(pipeline["staging_root"]).is_dir())
        self.assertEqual(
            marker["artifact_checksums"]["pipeline-run.json"],
            hashlib.sha256(
                (published.root / "pipeline-run.json").read_bytes()
            ).hexdigest(),
        )
        self.assertTrue(verify_checksums(published.root))

    def test_publish_day_rejects_checksum_valid_misbound_final(self):
        mutations = ("marker_schema", "marker_run_id", "pipeline_build")
        for mutation in mutations:
            with self.subTest(mutation=mutation), TemporaryDirectory() as raw:
                root = Path(raw)
                options, _source = self._publish_options_fixture(root)
                with (
                    patch.object(
                        publisher_module,
                        "project_live_slate",
                        return_value={"blocked": 0},
                    ),
                    patch.object(
                        publisher_module,
                        "render_live_slate_report",
                        return_value="# V2 supplement\n",
                    ),
                ):
                    published = publish_day(options)

                    if mutation.startswith("marker_"):
                        marker_path = published.root / "FINALIZED"
                        marker = json.loads(
                            marker_path.read_text(encoding="utf-8")
                        )
                        if mutation == "marker_schema":
                            marker["schema_version"] = "misbound.v1"
                        else:
                            marker["run_id"] = "other-run"
                        marker_path.write_bytes(
                            publisher_module.canonical_json_bytes(marker)
                        )
                    else:
                        pipeline_path = published.root / "pipeline-run.json"
                        pipeline = json.loads(
                            pipeline_path.read_text(encoding="utf-8")
                        )
                        pipeline["publication"]["build_key"] = "0" * 64
                        pipeline_path.write_bytes(
                            publisher_module.canonical_json_bytes(pipeline)
                        )
                        checksums = publisher_module._checksums_for(
                            published.root
                        )
                        (published.root / "SHA256SUMS").write_bytes(
                            publisher_module._checksum_bytes(checksums)
                        )

                    self.assertTrue(verify_checksums(published.root))
                    with self.assertRaisesRegex(
                        FileExistsError,
                        "immutable FINAL output differs",
                    ):
                        publish_day(options)

                self.assertTrue(
                    (
                        root
                        / "data"
                        / "pregame"
                        / options.game_date.isoformat()
                        / f".final.{options.run_id}.tmp"
                    ).is_dir()
                )

    def test_publish_day_rejects_self_consistent_modified_destination_artifact(self):
        options, _source = self._publish_options_fixture(self.root)
        with (
            patch.object(
                publisher_module,
                "project_live_slate",
                return_value={"blocked": 0},
            ) as project,
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
        ):
            published = publish_day(options)
            review_path = published.root / "final-review.md"
            review_path.write_text(
                review_path.read_text(encoding="utf-8")
                + "\nmodified after publication\n",
                encoding="utf-8",
            )
            marker_path = published.root / "PUBLICATION-BUILD.json"
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            marker["artifact_checksums"] = publisher_module._tree_checksums(
                published.root,
                excluded_root_names={
                    publisher_module._BUILD_MARKER,
                    *publisher_module._PUBLICATION_MARKERS,
                },
            )
            marker_path.write_bytes(
                publisher_module.canonical_json_bytes(marker)
            )
            checksums = publisher_module._checksums_for(published.root)
            (published.root / "SHA256SUMS").write_bytes(
                publisher_module._checksum_bytes(checksums)
            )

            self.assertTrue(verify_checksums(published.root))
            self.assertTrue(
                publisher_module.verify_publication_binding(
                    published.root,
                    run_id=options.run_id,
                    game_date=options.game_date,
                )
            )
            with self.assertRaisesRegex(
                FileExistsError,
                "immutable FINAL output differs",
            ):
                publish_day(options)

        self.assertEqual(project.call_count, 1)
        self.assertIn(
            "modified after publication",
            (published.root / "final-review.md").read_text(
                encoding="utf-8"
            ),
        )
        self.assertTrue(
            (
                self.root
                / "data"
                / "pregame"
                / options.game_date.isoformat()
                / f".final.{options.run_id}.tmp"
            ).is_dir()
        )

    def test_v1_source_replacement_after_validation_cannot_change_publication(self):
        options, _source = self._publish_options_fixture(self.root)
        game_id = "20260723-NC-LG"
        capture_path = options.v1_root / f"{game_id}.json"
        validated_bytes = capture_path.read_bytes()
        invalid_capture = json.loads(validated_bytes)
        invalid_capture["narrative"]["source_hash"] = "sha256:" + "b" * 64
        invalid_bytes = (
            json.dumps(invalid_capture, sort_keys=True, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        real_load_v1_root = publisher_module.load_v1_root

        def validate_then_replace(root, **kwargs):
            result = real_load_v1_root(root, **kwargs)
            capture_path.write_bytes(invalid_bytes)
            return result

        v2_inputs = {}

        def project_from_snapshot(**kwargs):
            v2_root = kwargs["v1_root"]
            v2_inputs["root"] = v2_root
            v2_inputs["bytes"] = (v2_root / f"{game_id}.json").read_bytes()
            return {"blocked": 0}

        with (
            patch.object(
                publisher_module,
                "load_v1_root",
                side_effect=validate_then_replace,
            ),
            patch.object(
                publisher_module,
                "project_live_slate",
                side_effect=project_from_snapshot,
            ),
            patch.object(
                publisher_module,
                "render_live_slate_report",
                return_value="# V2 supplement\n",
            ),
        ):
            published = publish_day(options)

        published_capture = published.root / "sources" / "v1" / f"{game_id}.json"
        self.assertNotEqual(v2_inputs["root"], options.v1_root)
        self.assertEqual(v2_inputs["bytes"], validated_bytes)
        self.assertEqual(capture_path.read_bytes(), invalid_bytes)
        self.assertEqual(published_capture.read_bytes(), validated_bytes)
        build_marker = json.loads(
            (published.root / "PUBLICATION-BUILD.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            build_marker["inputs"]["v1_capture_hashes"][game_id],
            "sha256:" + hashlib.sha256(validated_bytes).hexdigest(),
        )

    def _publish_options_fixture(self, root):
        game_id = "20260723-NC-LG"
        frozen_hash = "sha256:" + "a" * 64
        run_id = "fixture-run"
        staging = (
            root / "cache" / "pregame" / "2026-07-23" / "staging" / run_id
        )
        (staging / "v2-input").mkdir(parents=True)
        for name, payload in (
            ("manifest.json", {"schema_version": "live-source-manifest.v1"}),
            (
                "final-snapshot.json",
                {
                    "schema_version": "kbo-pregame-snapshot.v1",
                    "game_date": "2026-07-23",
                    "phase": "FINAL",
                    "games": [
                        {
                            "game_id": game_id,
                            "away_team_id": "NC",
                            "home_team_id": "LG",
                            "scheduled_first_pitch": (
                                "2026-07-23T18:30:00+09:00"
                            ),
                        }
                    ],
                },
            ),
        ):
            (staging / "v2-input" / name).write_text(
                json.dumps(payload), encoding="utf-8"
            )
        bundle_hashes = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (staging / "v2-input").iterdir()
            if path.is_file()
        }
        (staging / "v2-input" / "SHA256SUMS").write_bytes(
            publisher_module._checksum_bytes(bundle_hashes)
        )
        (staging / "analysis-packet.json").write_text(
            json.dumps(
                {
                    "confirmed_lineups": {game_id: {}},
                    "frozen_input_hash": frozen_hash,
                    "market_thresholds": {},
                    "response_aggregates": {},
                }
            ),
            encoding="utf-8",
        )
        (staging / "analysis-packet.md").write_text(
            "# Analysis packet\n", encoding="utf-8"
        )
        (staging / "pipeline-run.json").write_text(
            json.dumps(
                {
                    "schema_version": "pregame-pipeline-run.v1",
                    "status": "v1_input_required",
                    "run_id": run_id,
                    "game_date": "2026-07-23",
                    "games": {game_id: {"status": "completed", "issues": []}},
                    "counts": {"completed": 1, "blocked": 0, "partial": 0},
                    "metrics": {},
                    "parity": {"status": "passed"},
                    "baseball_hashes": {},
                    "threshold_hashes": {},
                    "v2_counts": {
                        "projected": 1,
                        "blocked": 0,
                        "market_partial": 0,
                    },
                    "hitter_count": 18,
                }
            ),
            encoding="utf-8",
        )
        v1_root = root / "v1"
        v1_root.mkdir()
        write_valid_v1_fixture(
            v1_root,
            game_id=game_id,
            frozen_input_hash=frozen_hash,
        )
        capture_path = v1_root / f"{game_id}.json"
        capture = json.loads(
            capture_path.read_text(encoding="utf-8")
        )
        capture = json.loads(
            json.dumps(capture).replace('"DOO"', '"LG"')
        )
        self._write_json(capture_path, capture)
        fitted = root / "fitted.json"
        config = root / "config.yaml"
        fitted.write_text("fitted", encoding="utf-8")
        config.write_text("config", encoding="utf-8")
        return (
            PublishOptions(
                repository_root=root,
                game_date=date(2026, 7, 23),
                run_id=run_id,
                v1_root=v1_root,
                fitted_path=fitted,
                config_path=config,
                clock=lambda: datetime.fromisoformat(
                    "2026-07-23T17:30:00+09:00"
                ),
            ),
            staging,
        )

    def _install_short_window_bundle(self, source, *, confirm_30day):
        inputs = make_minimal_bundle_inputs("2026-07-23", source.parent)
        cycles = dict(inputs.batting_cycles)
        cycles["AWAY"] = _short_window_cycle(
            "AWAY", confirm_30day=confirm_30day
        )
        inputs = replace(inputs, batting_cycles=cycles)
        bundle = build_frozen_bundle(
            inputs,
            source.parent / "reporting-v2-input",
            clock=lambda: datetime.fromisoformat(
                "2026-07-23T17:00:00+09:00"
            ),
        )
        shutil.rmtree(source / "v2-input")
        shutil.copytree(bundle.root, source / "v2-input")
        return inputs.final_slate.games[0].game_id

    @staticmethod
    def _write_json(path, payload):
        path.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":"))
            + "\n",
            encoding="utf-8",
        )

    @staticmethod
    def _rewrite_frozen_snapshot(source, payload):
        bundle = source / "v2-input"
        snapshot_path = bundle / "final-snapshot.json"
        snapshot_path.write_text(
            json.dumps(payload), encoding="utf-8"
        )
        hashes = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in bundle.iterdir()
            if path.is_file() and path.name != "SHA256SUMS"
        }
        (bundle / "SHA256SUMS").write_bytes(
            publisher_module._checksum_bytes(hashes)
        )


if __name__ == "__main__":
    unittest.main()
