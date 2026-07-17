from dataclasses import FrozenInstanceError, replace
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from analysis_tools.model_v2.cli import build_parser, main as cli_main
from analysis_tools.model_v2.reference_stats import (
    ReferenceStatsError,
    build_reference_statistics,
    validate_reference_statistics,
    write_reference_statistics,
)
from analysis_tools.model_v2.training_data import (
    TrainingDataError,
    build_training_rows,
    load_normalized_history,
    read_reference_training_dataset,
    read_training_dataset,
    write_training_dataset,
)


KST = timezone(timedelta(hours=9))
FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "historical_games.jsonl"


class ReferenceStatisticsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        all_rows = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        cls.training = all_rows.select_through_season(2025)
        cls.reference = build_reference_statistics(
            cls.training,
            builder_commit="1" * 40,
            generated_at=datetime(2026, 7, 14, 12, 0, tzinfo=KST),
        )

    def test_completed_2024_2025_rows_produce_frozen_cutpoints_relief_rate_and_all_states(self):
        artifact = self.reference
        self.assertEqual(artifact.artifact_schema_version, "1.1")
        self.assertEqual(artifact.reference_version, "reference-stats-v1")
        self.assertEqual(artifact.seasons, (2024, 2025))
        self.assertEqual((artifact.training_first_date.isoformat(), artifact.training_last_date.isoformat()), ("2024-04-01", "2025-05-17"))
        self.assertLessEqual(artifact.traffic_cutpoints.lower, artifact.traffic_cutpoints.upper)
        self.assertLessEqual(artifact.scoreboard_conversion_cutpoints.lower, artifact.scoreboard_conversion_cutpoints.upper)
        self.assertGreaterEqual(artifact.league_relief_runs_per_inning, 0)
        self.assertEqual(len(artifact.run_expectancy), 24)
        self.assertEqual({(row.outs, row.base_mask) for row in artifact.run_expectancy}, {(outs, mask) for outs in range(3) for mask in range(8)})
        self.assertTrue(all(row.sample_count > 0 and row.expected_runs >= 0 for row in artifact.run_expectancy))
        empty_zero_out = next(row for row in artifact.run_expectancy if (row.outs, row.base_mask) == (0, 0))
        self.assertEqual((empty_zero_out.expected_runs, empty_zero_out.sample_count), (1.0, 1))
        observation = next(row for row in self.training.team_game_segments if row.labels.re_observations).labels.re_observations[0]
        self.assertEqual(observation.source_hashes, ("sha256:" + "1" * 64,))
        self.assertEqual(artifact.builder_commit, "1" * 40)
        self.assertEqual(artifact.builder_committed_at, datetime(2026, 7, 14, 12, 0, tzinfo=KST))
        self.assertRegex(artifact.builder_tree_hash, r"^[0-9a-f]{40}$")
        self.assertTrue(artifact.builder_blob_hashes)
        self.assertEqual(artifact.methodology.quantile_rule, "linear interpolation at (n-1)*p with p=1/3 and p=2/3")
        with self.assertRaises(FrozenInstanceError):
            artifact.training_hash = "changed"

    def test_reference_build_is_deterministic_for_shuffled_rows(self):
        shuffled = self.training.with_rows(tuple(reversed(self.training.all_rows)))
        again = build_reference_statistics(shuffled, builder_commit="1" * 40, generated_at=datetime(2026, 7, 14, 12, 0, tzinfo=KST))
        self.assertEqual(self.reference, again)

    def test_generation_timestamp_is_an_explicit_reproducible_input_separate_from_builder_time(self):
        generated_at = datetime(2026, 7, 15, 9, 30, tzinfo=KST)
        committed_at = datetime(2026, 7, 14, 12, 0, tzinfo=KST)
        kwargs = dict(
            builder_commit="1" * 40,
            builder_committed_at=committed_at,
            builder_tree_hash="2" * 40,
            builder_blob_hashes=(("analysis_tools/model_v2/reference_stats.py", "3" * 40),),
            generated_at=generated_at,
            generation_time_source="explicit-cli",
            generation_time_value="2026-07-15T09:30:00+09:00",
        )
        first = build_reference_statistics(self.training, **kwargs)
        second = build_reference_statistics(self.training, **kwargs)

        self.assertEqual(first, second)
        self.assertEqual(first.generated_at, generated_at)
        self.assertEqual(first.builder_committed_at, committed_at)
        self.assertNotEqual(first.generated_at, first.builder_committed_at)
        self.assertEqual(first.generation_time_source, "explicit-cli")
        self.assertEqual(first.generation_time_value, "2026-07-15T09:30:00+09:00")

    def test_default_generation_time_is_self_describing_and_deterministic(self):
        committed_at = datetime(2026, 7, 14, 12, 0, tzinfo=KST)
        artifact = build_reference_statistics(
            self.training, builder_commit="1" * 40, generated_at=committed_at,
            builder_committed_at=committed_at, generation_time_source="builder-commit-default",
            generation_time_value=committed_at.isoformat(),
        )
        self.assertEqual(artifact.generated_at, committed_at)
        self.assertEqual(artifact.generation_time_source, "builder-commit-default")
        self.assertEqual(artifact.generation_time_value, committed_at.isoformat())

    def test_deep_recomputation_preserves_nondefault_builder_identity(self):
        artifact = build_reference_statistics(
            self.training,
            builder_commit="4" * 40,
            generated_at=datetime(2026, 7, 15, 9, 30, tzinfo=KST),
            builder_committed_at=datetime(2026, 7, 14, 12, 0, tzinfo=KST),
            builder_tree_hash="5" * 40,
            builder_blob_hashes=(("analysis_tools/model_v2/reference_stats.py", "6" * 40),),
            generation_time_source="explicit-cli",
            generation_time_value="2026-07-15T09:30:00+09:00",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reference.json"
            write_reference_statistics(artifact, path)
            self.assertEqual(
                validate_reference_statistics(path, training=self.training), artifact,
            )

    def test_generation_time_provenance_is_required_and_tamper_evident(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reference.json"
            artifact = build_reference_statistics(
                self.training, builder_commit="1" * 40,
                generated_at=datetime(2026, 7, 15, 9, 30, tzinfo=KST),
                generation_time_source="explicit-cli",
                generation_time_value="2026-07-15T09:30:00+09:00",
            )
            write_reference_statistics(artifact, path)
            for label, mutate in (
                ("missing", lambda raw: raw.pop("generation_time_source")),
                ("source", lambda raw: raw.__setitem__("generation_time_source", "wall-clock")),
                ("value", lambda raw: raw.__setitem__("generation_time_value", "2026-07-15T09:31:00+09:00")),
            ):
                raw = json.loads(path.read_text(encoding="utf-8"))
                mutate(raw)
                path.write_text(json.dumps(raw), encoding="utf-8")
                with self.subTest(label=label), self.assertRaises(ReferenceStatsError):
                    validate_reference_statistics(path)
                write_reference_statistics(artifact, path, replace_existing=True)

    def test_reference_build_cli_requires_explicit_replace_option_for_refresh(self):
        args = build_parser().parse_args([
            "build-reference-stats", "--training-root", "/tmp/training",
            "--through-season", "2025", "--output", "/tmp/reference.json",
            "--replace-existing",
        ])

        self.assertTrue(args.replace_existing)

    def test_reference_builder_carries_verified_training_builder_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            write_training_dataset(self.training, root, builder_commit="1" * 40)
            loaded = read_training_dataset(root, expected_builder_commit="1" * 40)

            with self.assertRaisesRegex(ReferenceStatsError, "training builder commit"):
                build_reference_statistics(
                    loaded,
                    builder_commit="2" * 40,
                    generated_at=datetime(2026, 7, 14, 12, 0, tzinfo=KST),
                )

    def test_projected_reference_reader_excludes_2026_without_materializing_full_rows(self):
        full = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            write_training_dataset(full, root, builder_commit="1" * 40)
            with patch(
                "analysis_tools.model_v2.training_data._row_from_json",
                side_effect=AssertionError("reference scan must not materialize canonical row objects"),
            ):
                projected = read_reference_training_dataset(
                    root, through_season=2025, expected_builder_commit="1" * 40,
                )
            artifact = build_reference_statistics(
                projected,
                builder_commit="1" * 40,
                generated_at=datetime(2026, 7, 14, 12, 0, tzinfo=KST),
            )

            self.assertEqual(artifact, self.reference)
            self.assertEqual(projected.training_hash, full.select_through_season(2025).training_hash)
            self.assertTrue(all(row.game_date.year <= 2025 for row in projected.full_game_rows))
            with patch("analysis_tools.model_v2.training_data.MAX_PARQUET_BATCH_BYTES", 1):
                with self.assertRaisesRegex(TrainingDataError, "batch exceeds decoded size"):
                    read_reference_training_dataset(root, through_season=2025)

    def test_builder_rejects_2026_audit_nonregular_incomplete_and_late_label_rows(self):
        all_rows = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        row_2026 = next(row for row in all_rows.team_game_segments if row.game_date.year == 2026)
        cases = [
            (all_rows.with_rows((*self.training.all_rows, row_2026)), "2026"),
            (self.training.with_rows((replace(self.training.team_game_segments[0], regular_season=False), *self.training.all_rows[1:])), "regular-season"),
            (self.training.with_rows((replace(self.training.team_game_segments[0], completion_status="cancelled"), *self.training.all_rows[1:])), "completed"),
            (self.training.with_rows((replace(self.training.team_game_segments[0], label_available_at=datetime(2026, 1, 1, tzinfo=KST)), *self.training.all_rows[1:])), "cutoff"),
        ]
        for training, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ReferenceStatsError, message):
                build_reference_statistics(training, builder_commit="1" * 40, generated_at=datetime(2026, 7, 14, tzinfo=KST))

    def test_strict_validator_detects_duplicate_keys_unknown_fields_tampering_and_bad_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reference.json"
            write_reference_statistics(self.reference, path)
            validated = validate_reference_statistics(path, expected_builder_commit="1" * 40, training=self.training)
            self.assertEqual(validated.content_hash, self.reference.content_hash)

            text = path.read_text(encoding="utf-8")
            duplicate = text.replace('"artifact_schema_version":"1.1"', '"artifact_schema_version":"1.1","artifact_schema_version":"1.1"', 1)
            path.write_text(duplicate, encoding="utf-8")
            with self.assertRaisesRegex(ReferenceStatsError, "duplicate"):
                validate_reference_statistics(path)

            write_reference_statistics(self.reference, path, replace_existing=True)
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["unknown"] = True
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ReferenceStatsError, "unknown"):
                validate_reference_statistics(path)

            write_reference_statistics(self.reference, path, replace_existing=True)
            with self.assertRaisesRegex(ReferenceStatsError, "builder commit"):
                validate_reference_statistics(path, expected_builder_commit="2" * 40)

            write_reference_statistics(self.reference, path, replace_existing=True)
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["builder_blob_hashes"][0][1] = "not-a-blob"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ReferenceStatsError, "builder blob"):
                validate_reference_statistics(path)

    def test_validator_rejects_missing_or_duplicate_states_and_impossible_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reference.json"
            write_reference_statistics(self.reference, path)
            for mutation, message in (
                (lambda raw: raw["run_expectancy"].pop(), "24"),
                (lambda raw: raw["run_expectancy"].__setitem__(1, raw["run_expectancy"][0]), "duplicate"),
                (lambda raw: raw["run_expectancy"][0].__setitem__("sample_count", 0), "sample_count"),
            ):
                raw = json.loads(path.read_text(encoding="utf-8"))
                mutation(raw)
                path.write_text(json.dumps(raw), encoding="utf-8")
                with self.subTest(message=message), self.assertRaisesRegex(ReferenceStatsError, message):
                    validate_reference_statistics(path)
                write_reference_statistics(self.reference, path, replace_existing=True)

    def test_normal_cli_validation_is_self_contained_and_does_not_read_current_builder(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reference.json"
            write_reference_statistics(self.reference, path)
            output = StringIO()
            with patch(
                "analysis_tools.model_v2.cli._builder_revision",
                side_effect=AssertionError("normal validation must not inspect the checkout"),
            ), redirect_stdout(output):
                code = cli_main(["validate-reference-stats", str(path)])
            self.assertEqual(code, 0)
            self.assertIn(self.reference.content_hash, output.getvalue())


if __name__ == "__main__":
    unittest.main()
