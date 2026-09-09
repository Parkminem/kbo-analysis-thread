from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import unittest

from analysis_tools.model_v2.fit import (
    FEATURE_ALLOWLISTS,
    LABEL_ALLOWLISTS,
    FeatureLeakageError,
    calendar_walk_forward,
    fit_model,
    load_training_rows,
    serialize_fitted_artifact,
    validate_fit_inputs,
)
from analysis_tools.model_v2.training_data import (
    FEATURE_SCHEMA_HASH,
    build_training_rows,
    load_normalized_history,
)


KST = timezone(timedelta(hours=9))
HISTORY = Path(__file__).parents[1] / "fixtures" / "model_v2" / "historical_games.jsonl"
TRAINING_FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "training_rows.jsonl"
SOURCE_A = "sha256:" + "a" * 64


def _dataset_rows():
    return build_training_rows(load_normalized_history(HISTORY), regular_season_only=True).all_rows


def _dated_row(row, game_date: date, index: int):
    game_id = f"{game_date:%Y%m%d}-LG-HH"
    first_pitch = datetime.combine(game_date, datetime.min.time(), KST).replace(hour=18, minute=30)
    return replace(
        row,
        natural_key=f"{game_id}:{row.natural_key.split(':', 1)[1]}",
        game_id=game_id,
        game_date=game_date,
        scheduled_first_pitch=first_pitch,
        feature_as_of=first_pitch - timedelta(hours=2),
        label_available_at=first_pitch + timedelta(hours=4),
        source_hashes=(SOURCE_A,),
    )


def _rows_with_starter_prior_distribution(rows, distribution):
    template = next(
        row
        for row in rows
        if row.row_family == "starter-appearance"
        and row.features.prior_appearances == 1
    )
    result = [row for row in rows if row.row_family != "starter-appearance"]
    for index, (hits, walks_hbp, runs) in enumerate(distribution):
        game_id = (
            f"{template.game_date:%Y%m%d}-{template.team_id}-R{index:02d}"
        )
        source_player_id = f"ratio-{index:02d}"
        player_id = f"naver-player:{source_player_id}"
        features = replace(
            template.features,
            prior_outs=18,
            prior_batters_faced=100,
            prior_hits=hits,
            prior_walks_hbp=walks_hbp,
            prior_home_runs=min(2, hits),
            prior_strikeouts=6,
            prior_runs=runs,
        )
        result.append(
            replace(
                template,
                natural_key=f"{game_id}:starter:{player_id}",
                game_id=game_id,
                player_id=player_id,
                source_player_id=source_player_id,
                features=features,
            )
        )
    return tuple(result)


class WalkForwardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = _dataset_rows()[0]

    def test_calendar_folds_are_kst_monthly_join_small_months_and_never_overlap(self):
        rows = [
            _dated_row(self.template, date(2024, 3, day), day)
            for day in range(1, 32)
        ]
        rows += [_dated_row(self.template, date(2024, 4, day), 100 + day) for day in range(1, 31)]
        rows += [_dated_row(self.template, date(2024, 5, day), 200 + day) for day in range(1, 3)]
        rows += [_dated_row(self.template, date(2024, 6, day), 300 + day) for day in range(1, 31)]
        rows += [_dated_row(self.template, date(2024, 7, day), 400 + day) for day in range(1, 32)]

        folds = calendar_walk_forward(rows, minimum_games=30)

        self.assertEqual(folds[0].cutoff, datetime(2024, 4, 1, tzinfo=KST))
        joined = next(fold for fold in folds if fold.cutoff == datetime(2024, 5, 1, tzinfo=KST))
        self.assertEqual(len(joined.validation_ids), 32)
        july = next(fold for fold in folds if fold.cutoff == datetime(2024, 7, 1, tzinfo=KST))
        self.assertTrue(all(row_id.startswith("2024") for row_id in july.validation_ids))
        self.assertLess(max(row.game_date for row in rows if row.game_id in july.train_ids), july.cutoff.date())
        validation_sets = [set(fold.validation_ids) for fold in folds]
        self.assertEqual(sum(len(values) for values in validation_sets), len(set().union(*validation_sets)))

    def test_fixture_loads_all_task7_row_families(self):
        rows = load_training_rows(TRAINING_FIXTURE)
        self.assertEqual(
            {row.row_family for row in rows},
            {"starter-appearance", "team-game-segment", "reliever-appearance", "bullpen-segment"},
        )
        self.assertTrue(all(row.feature_schema_hash == FEATURE_SCHEMA_HASH for row in rows))


class LeakageAndSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dataset = build_training_rows(load_normalized_history(HISTORY), regular_season_only=True)
        cls.rows = tuple(row for row in dataset.all_rows if row.game_date < date(2026, 6, 19))
        cls.known_hashes = {value for row in cls.rows for value in row.source_hashes}

    def test_allow_lists_are_explicit_for_each_task7_family(self):
        self.assertEqual(set(FEATURE_ALLOWLISTS), {
            "starter-appearance", "team-game-segment", "reliever-appearance", "bullpen-segment",
        })
        self.assertEqual(set(LABEL_ALLOWLISTS), set(FEATURE_ALLOWLISTS))
        for family in FEATURE_ALLOWLISTS:
            self.assertTrue(FEATURE_ALLOWLISTS[family])
            self.assertTrue(LABEL_ALLOWLISTS[family])

    def test_future_feature_as_of_is_rejected(self):
        row = self.rows[0]
        with self.assertRaises(FeatureLeakageError):
            validate_fit_inputs([replace(row, feature_as_of=row.scheduled_first_pitch)], known_source_hashes=self.known_hashes)

    def test_unavailable_label_is_rejected(self):
        row = self.rows[0]
        with self.assertRaises(FeatureLeakageError):
            validate_fit_inputs([replace(row, label_availability_quality="quarantined_ambiguous_relay_timing")], known_source_hashes=self.known_hashes)

    def test_unknown_source_hash_is_rejected(self):
        row = self.rows[0]
        with self.assertRaises(FeatureLeakageError):
            validate_fit_inputs([row], known_source_hashes={"sha256:" + "b" * 64})

    def test_audit_window_and_prospective_ids_are_rejected(self):
        audit_row = _dated_row(self.rows[0], date(2026, 6, 20), 1)
        with self.assertRaises(FeatureLeakageError):
            validate_fit_inputs([audit_row], known_source_hashes={SOURCE_A})
        prospective = replace(self.rows[0], game_id="20240401-LG-HH-PROSPECTIVE")
        with self.assertRaises(FeatureLeakageError):
            validate_fit_inputs([prospective], known_source_hashes=self.known_hashes, prospective_ids={prospective.game_id})

    def test_market_and_undeclared_columns_are_rejected(self):
        raw = json.loads(json.dumps(_row_json(self.rows[0])))
        raw["odds"] = -110
        with self.assertRaises(FeatureLeakageError):
            validate_fit_inputs([raw], known_source_hashes=self.known_hashes)
        raw = json.loads(json.dumps(_row_json(self.rows[0])))
        raw["unowned_feature"] = 1
        with self.assertRaises(FeatureLeakageError):
            validate_fit_inputs([raw], known_source_hashes=self.known_hashes)


class FittedArtifactTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dataset = build_training_rows(load_normalized_history(HISTORY), regular_season_only=True)
        cls.rows = tuple(row for row in dataset.all_rows if row.game_date < date(2026, 6, 19))
        cls.known_hashes = {value for row in cls.rows for value in row.source_hashes}

    def test_fit_serializes_explicit_parameters_and_complete_provenance(self):
        fitted_at = datetime(2026, 1, 1, 0, 0, tzinfo=KST)
        artifact = fit_model(
            self.rows,
            known_source_hashes=self.known_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            seed=20260714,
            git_commit="a" * 40,
        )
        payload = json.loads(serialize_fitted_artifact(artifact))

        self.assertEqual(payload["schema_version"], "2.0")
        self.assertEqual(payload["feature_schema_hash"], FEATURE_SCHEMA_HASH)
        self.assertTrue(payload["source_hashes"])
        self.assertIn("estimators", payload["parameters"])
        self.assertEqual(payload["metrics"]["provenance"]["seed"], 20260714)
        self.assertIn("library_versions", payload["metrics"]["provenance"])
        self.assertEqual(payload["metrics"]["provenance"]["git_commit"], "a" * 40)
        self.assertEqual(payload["parameter_hash"], artifact.parameter_hash)

    def test_fit_preserves_canonical_training_hash_from_task7_dataset(self):
        dataset = build_training_rows(load_normalized_history(HISTORY), regular_season_only=True)
        historical = dataset.with_rows(
            row for row in dataset.all_rows if row.game_date < date(2026, 6, 19)
        )
        source_hashes = {value for row in historical.all_rows for value in row.source_hashes}
        fitted_at = datetime(2026, 1, 1, 0, 0, tzinfo=KST)

        artifact = fit_model(
            historical,
            known_source_hashes=source_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            git_commit="a" * 40,
        )

        self.assertEqual(artifact.training_data_hash, historical.training_hash)

    def test_starter_ratio_bounds_are_fitted_from_pregame_prior_features(self):
        compact = _rows_with_starter_prior_distribution(
            self.rows,
            [(18 + index % 4, 4, 4 + index % 3) for index in range(20)],
        )
        spread = _rows_with_starter_prior_distribution(
            self.rows,
            [
                (6 + index, 2 + index % 3, 1 + (index * index) % 13)
                for index in range(20)
            ],
        )
        fitted_at = datetime(2026, 1, 1, 0, 0, tzinfo=KST)

        compact_artifact = fit_model(
            compact,
            known_source_hashes=self.known_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            git_commit="a" * 40,
        )
        spread_artifact = fit_model(
            spread,
            known_source_hashes=self.known_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            git_commit="a" * 40,
        )
        self.assertIn(
            "starter_pitcher_ratio_bounds",
            compact_artifact.parameters,
        )
        self.assertIn(
            "starter_pitcher_ratio_bounds",
            spread_artifact.parameters,
        )
        compact_bounds = compact_artifact.parameters[
            "starter_pitcher_ratio_bounds"
        ]
        spread_bounds = spread_artifact.parameters[
            "starter_pitcher_ratio_bounds"
        ]

        self.assertEqual(compact_bounds["status"], "fitted")
        self.assertEqual(
            compact_bounds["sample_counts"],
            {
                "unique_game_team": 20,
                "unique_pitchers": 20,
                "traffic": 20,
                "damage": 20,
            },
        )
        self.assertEqual(
            compact_bounds["minimum_sample_sizes"],
            {
                "unique_game_team": 20,
                "unique_pitchers": 5,
                "traffic": 20,
                "damage": 20,
            },
        )
        self.assertEqual(
            compact_bounds["schema_version"],
            "starter-pitcher-ratio-bounds.v2",
        )
        self.assertEqual(compact_bounds["lower_quantile"], 0.10)
        self.assertEqual(compact_bounds["upper_quantile"], 0.90)
        self.assertNotEqual(compact_bounds["traffic"], spread_bounds["traffic"])
        self.assertNotEqual(compact_bounds["damage"], spread_bounds["damage"])
        self.assertNotEqual(
            compact_artifact.parameter_hash,
            spread_artifact.parameter_hash,
        )
        self.assertEqual(
            compact_artifact.parameters["fit_schema_version"], "1.1"
        )

    def test_shutout_rows_are_valid_damage_samples_without_lower_bound_bias(self):
        rows = _rows_with_starter_prior_distribution(
            self.rows,
            [
                (20, 5, 0 if index < 5 else 5)
                for index in range(20)
            ],
        )
        fitted_at = datetime(2026, 1, 1, 0, 0, tzinfo=KST)

        artifact = fit_model(
            rows,
            known_source_hashes=self.known_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            git_commit="a" * 40,
        )
        bounds = artifact.parameters["starter_pitcher_ratio_bounds"]

        self.assertEqual(bounds["status"], "fitted")
        self.assertEqual(bounds["sample_counts"]["traffic"], 20)
        self.assertEqual(bounds["sample_counts"]["damage"], 20)
        self.assertEqual(bounds["damage"]["lower"], 0.25)

    def test_traffic_and_damage_eligibility_counts_are_independent(self):
        rows = _rows_with_starter_prior_distribution(
            self.rows,
            [(0, 0, 0)] * 4 + [(20, 5, 4)] * 20,
        )
        fitted_at = datetime(2026, 1, 1, 0, 0, tzinfo=KST)

        artifact = fit_model(
            rows,
            known_source_hashes=self.known_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            git_commit="a" * 40,
        )
        counts = artifact.parameters["starter_pitcher_ratio_bounds"][
            "sample_counts"
        ]

        self.assertEqual(counts["traffic"], 24)
        self.assertEqual(counts["damage"], 20)

    def test_duplicate_starter_game_team_under_fake_ids_is_rejected(self):
        rows = list(
            _rows_with_starter_prior_distribution(
                self.rows,
                [(20, 5, 4)] * 20,
            )
        )
        starters = [
            row for row in rows if row.row_family == "starter-appearance"
        ]
        first, second = starters[:2]
        duplicate = replace(
            second,
            game_id=first.game_id,
            natural_key=f"{first.game_id}:starter:{second.player_id}",
        )
        rows[rows.index(second)] = duplicate

        with self.assertRaisesRegex(
            FeatureLeakageError,
            "duplicate starter game-team sample",
        ):
            fit_model(rows, known_source_hashes=self.known_hashes)

    def test_ratio_bounds_require_minimum_unique_pitchers(self):
        rows = list(
            _rows_with_starter_prior_distribution(
                self.rows,
                [(20, 5, 4)] * 20,
            )
        )
        starter_indexes = [
            index
            for index, row in enumerate(rows)
            if row.row_family == "starter-appearance"
        ]
        first = rows[starter_indexes[0]]
        for index in starter_indexes[1:]:
            row = rows[index]
            rows[index] = replace(
                row,
                player_id=first.player_id,
                source_player_id=first.source_player_id,
                natural_key=f"{row.game_id}:starter:{first.player_id}",
            )
        fitted_at = datetime(2026, 1, 1, 0, 0, tzinfo=KST)

        artifact = fit_model(
            rows,
            known_source_hashes=self.known_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            git_commit="a" * 40,
        )
        bounds = artifact.parameters["starter_pitcher_ratio_bounds"]

        self.assertEqual(bounds["status"], "unavailable_insufficient_sample")
        self.assertEqual(bounds["sample_counts"]["unique_game_team"], 20)
        self.assertEqual(bounds["sample_counts"]["unique_pitchers"], 1)

    def test_starter_ratio_bounds_ignore_all_current_game_labels(self):
        rows = _rows_with_starter_prior_distribution(
            self.rows,
            [(12 + index, 3, 2 + index % 7) for index in range(20)],
        )
        changed_labels = tuple(
            replace(row, labels=replace(row.labels, runs=row.labels.runs + 20))
            if row.row_family == "starter-appearance"
            else row
            for row in rows
        )
        fitted_at = datetime(2026, 1, 1, 0, 0, tzinfo=KST)

        baseline = fit_model(
            rows,
            known_source_hashes=self.known_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            git_commit="a" * 40,
        )
        relabeled = fit_model(
            changed_labels,
            known_source_hashes=self.known_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            git_commit="a" * 40,
        )

        self.assertIn(
            "starter_pitcher_ratio_bounds",
            baseline.parameters,
        )
        self.assertIn(
            "starter_pitcher_ratio_bounds",
            relabeled.parameters,
        )
        self.assertEqual(
            baseline.parameters["starter_pitcher_ratio_bounds"],
            relabeled.parameters["starter_pitcher_ratio_bounds"],
        )

    def test_insufficient_starter_prior_sample_persists_unavailable_lineage(self):
        fitted_at = datetime(2026, 1, 1, 0, 0, tzinfo=KST)

        artifact = fit_model(
            self.rows,
            known_source_hashes=self.known_hashes,
            fitted_at=fitted_at,
            generated_at=fitted_at,
            git_commit="a" * 40,
        )
        self.assertIn(
            "starter_pitcher_ratio_bounds",
            artifact.parameters,
        )
        bounds = artifact.parameters["starter_pitcher_ratio_bounds"]

        self.assertEqual(bounds["status"], "unavailable_insufficient_sample")
        self.assertLess(bounds["sample_counts"]["traffic"], 20)
        self.assertLess(bounds["sample_counts"]["damage"], 20)
        self.assertIsNone(bounds["traffic"])
        self.assertIsNone(bounds["damage"])


def _row_json(row):
    from analysis_tools.model_v2.training_data import _jsonable

    return _jsonable(row)


if __name__ == "__main__":
    unittest.main()
