from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from analysis_tools.model_v2.calibration_data import (
    CALIBRATION_LOGICAL_SCHEMA_VERSION,
    INITIAL_TRAINING_WINDOW,
    INITIAL_VALIDATION_WINDOW,
    CalibrationCohort,
    CalibrationCoverage,
    CalibrationGeneration,
    ConversionSupportTrainingRow,
    FirstFiveTrainingRow,
    HandoffTrainingRow,
    HistoricalConversionEvidence,
    build_calibration_cohort,
    build_calibration_generation,
    calibration_row_from_dict,
    inspect_calibration_coverage,
    _load_handoff_labels,
    _load_frozen_publication_evidence,
    _read_official_handoff_result,
    publish_calibration_generation,
    resolve_training_pointer,
    run_calibration_preflight,
    validate_calibration_generation,
)
from analysis_tools.model_v2.training_data import (
    NormalizedHandoffLabel,
    build_training_rows,
    load_normalized_history,
    write_training_dataset,
)


KST = timezone(timedelta(hours=9))
SOURCE_HASH = "sha256:" + "1" * 64
FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "historical_games.jsonl"


def _json_bytes(value):
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        + "\n"
    ).encode()


def _write_frozen_conversion_publication(root: Path, game):
    final = root / game.game_date.isoformat() / "final"
    bundle = final / "v2-input"
    bundle.mkdir(parents=True)
    generated_at = game.scheduled_first_pitch - timedelta(minutes=30)
    published_at = game.scheduled_first_pitch - timedelta(minutes=10)

    def lineup(team_id):
        return {
            "team_id": team_id,
            "status": "final",
            "final_lineup": True,
            "players": [
                {
                    "team_id": team_id,
                    "player_id": f"{team_id}-{slot}",
                    "name": f"Player {slot}",
                    "position": "OF",
                    "slot": slot,
                }
                for slot in range(1, 10)
            ],
        }

    def hitter_side(team_id):
        return {
            "batting_cycle": {},
            "bullpen": {},
            "starter": {},
            "hitters": {
                "team_id": team_id,
                "players": [
                    {
                        "team_id": team_id,
                        "player_id": f"{team_id}-{slot}",
                        "name": f"Player {slot}",
                        "slot": slot,
                        "expected_pa": 4.0,
                        "observed_pa": 100,
                        "source": "frozen fixture",
                        "stabilization": {
                            "method": "fixture",
                            "prior_opportunities": 40,
                        },
                        "obp": 0.33,
                        "bb_rate": 0.08,
                        "contact_rate": 0.75,
                        "slg": 0.41,
                        "iso": 0.16,
                        "xbh_rate": 0.10 + slot / 100,
                        "hr_rate": 0.03,
                        "speed": 0.60,
                        "gdp_rate": 0.05,
                        "cs_rate": 0.03,
                        "runner_out_rate": 0.02,
                    }
                    for slot in range(1, 10)
                ],
            },
        }

    def visual_side(team_id):
        return {
            "team_id": team_id,
            "players": [
                {
                    "player_id": f"{team_id}-{slot}",
                    "source_player_code": f"{team_id}-{slot}",
                    "pitch_avg": 0.25,
                    "pitch_opportunities": 20 if slot <= 8 else 0,
                    "velocity_avg": 0.26,
                    "velocity_opportunities": 10 if slot <= 8 else 0,
                }
                for slot in range(1, 10)
            ],
        }

    snapshot_game = {
        "game_id": game.game_id,
        "game_date": game.game_date.isoformat(),
        "away_team_id": game.away_team_id,
        "home_team_id": game.home_team_id,
        "away_starter": {},
        "home_starter": {},
        "away_lineup": lineup(game.away_team_id),
        "home_lineup": lineup(game.home_team_id),
        "scheduled_first_pitch": game.scheduled_first_pitch.isoformat(),
        "source_captured_at": generated_at.isoformat(),
        "referenced_source_ids": [],
        "venue_id": "fixture-venue",
    }
    snapshot = {
        "schema_version": "kbo-pregame-snapshot.v1",
        "game_date": game.game_date.isoformat(),
        "phase": "FINAL",
        "generated_at": generated_at.isoformat(),
        "games": [snapshot_game],
        "source_provenance": {},
    }
    baseball = {
        "schema_version": "baseball-evidence-bundle.v1",
        "game_date": game.game_date.isoformat(),
        "games": [
            {
                "schema_version": "baseball-evidence.v1",
                "game_id": game.game_id,
                "away_team_id": game.away_team_id,
                "home_team_id": game.home_team_id,
                "away": hitter_side(game.away_team_id),
                "home": hitter_side(game.home_team_id),
            }
        ],
        "source_provenance": {},
    }
    visual = {
        "schema_version": "visual-response-bundle.v1",
        "game_date": game.game_date.isoformat(),
        "games": [
            {
                "schema_version": "visual-response.v1",
                "game_id": game.game_id,
                "away_team_id": game.away_team_id,
                "home_team_id": game.home_team_id,
                "away": visual_side(game.away_team_id),
                "home": visual_side(game.home_team_id),
            }
        ],
        "source_provenance": {},
    }
    nested = {
        "final-snapshot.json": snapshot,
        "baseball-evidence.json": baseball,
        "visual-response.json": visual,
    }
    for name, value in nested.items():
        (bundle / name).write_bytes(_json_bytes(value))
    (bundle / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256((bundle / name).read_bytes()).hexdigest()}  {name}\n"
            for name in sorted(nested)
        ),
        encoding="ascii",
    )

    input_contract = {
        "run_id": "run-calibration-fixture",
        "game_date": game.game_date.isoformat(),
        "frozen_input_hash": "sha256:" + "c" * 64,
        "source_tree_hash": "sha256:" + "d" * 64,
        "v1_capture_hashes": {},
        "fitted_artifact_hash": "sha256:" + "e" * 64,
        "config_hash": "sha256:" + "f" * 64,
    }
    build_key = hashlib.sha256(_json_bytes(input_contract)).hexdigest()
    pipeline = {
        "schema_version": "pregame-pipeline-run.v1",
        "status": "complete",
        "run_id": input_contract["run_id"],
        "game_date": game.game_date.isoformat(),
        "staging_root": str(final),
        "publication": {
            "published_at": published_at.isoformat(),
            "immutable_root": f"data/pregame/{game.game_date.isoformat()}/final",
            "frozen_input_hash": input_contract["frozen_input_hash"],
            "build_key": build_key,
            "build_input_hash": "sha256:" + build_key,
            "source_tree_hash": input_contract["source_tree_hash"],
            "v1_capture_hashes": input_contract["v1_capture_hashes"],
            "fitted_artifact_hash": input_contract["fitted_artifact_hash"],
            "config_hash": input_contract["config_hash"],
        },
    }
    (final / "pipeline-run.json").write_bytes(_json_bytes(pipeline))
    artifact_files = [
        path for path in final.rglob("*") if path.is_file()
    ]
    artifact_checksums = {
        path.relative_to(final).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(artifact_files)
    }
    build = {
        "schema_version": "pregame-publication-build.v1",
        "build_key": build_key,
        "inputs": input_contract,
        "artifact_checksums": artifact_checksums,
    }
    (final / "PUBLICATION-BUILD.json").write_bytes(_json_bytes(build))
    (final / "FINALIZED").write_bytes(
        _json_bytes(
            {
                "schema_version": "pregame-final-marker.v1",
                "run_id": input_contract["run_id"],
                "game_date": game.game_date.isoformat(),
                "published_at": published_at.isoformat(),
            }
        )
    )
    checksum_files = [
        path
        for path in final.rglob("*")
        if path.is_file()
        and not (path.parent == final and path.name in {"FINALIZED", "SHA256SUMS"})
    ]
    (final / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  "
            f"{path.relative_to(final).as_posix()}\n"
            for path in sorted(checksum_files)
        ),
        encoding="ascii",
    )
    return final


def first_five_row(game_date=date(2025, 12, 31), **changes):
    first_pitch = datetime.combine(game_date, datetime.min.time(), KST) + timedelta(hours=18)
    values = {
        "schema_version": "first-five-training-row.v1",
        "game_id": f"{game_date:%Y%m%d}-LG-HH",
        "game_date": game_date,
        "scheduled_first_pitch": first_pitch,
        "source_sha256": (SOURCE_HASH,),
        "feature_as_of": first_pitch - timedelta(hours=1),
        "label_as_of": first_pitch + timedelta(hours=5),
        "exclusion_reasons": (),
        "team_id": "LG",
        "first_five_runs": 2,
        "full_game_runs": 4,
        "park_id": None,
        "starter_entry_band": "5",
    }
    values.update(changes)
    return FirstFiveTrainingRow(**values)


def handoff_row(game_date=date(2025, 12, 31), **changes):
    first_pitch = datetime.combine(game_date, datetime.min.time(), KST) + timedelta(hours=18)
    values = {
        "schema_version": "handoff-training-row.v1",
        "game_id": f"{game_date:%Y%m%d}-LG-HH",
        "game_date": game_date,
        "scheduled_first_pitch": first_pitch,
        "source_sha256": (SOURCE_HASH,),
        "feature_as_of": first_pitch - timedelta(hours=1),
        "label_as_of": first_pitch + timedelta(hours=5),
        "exclusion_reasons": (),
        "pitching_team_id": "LG",
        "starter_outs": 12,
        "bridge_outs": 3,
        "official_bridge_runs": 2,
        "base_bridge_expected_runs": 0.7,
    }
    values.update(changes)
    return HandoffTrainingRow(**values)


def conversion_row(game_date=date(2025, 12, 31), **changes):
    first_pitch = datetime.combine(game_date, datetime.min.time(), KST) + timedelta(hours=18)
    values = {
        "schema_version": "conversion-support-training-row.v1",
        "game_id": f"{game_date:%Y%m%d}-LG-HH",
        "game_date": game_date,
        "scheduled_first_pitch": first_pitch,
        "source_sha256": (SOURCE_HASH,),
        "feature_as_of": first_pitch - timedelta(hours=1),
        "label_as_of": first_pitch + timedelta(hours=5),
        "exclusion_reasons": (),
        "batting_team_id": "LG",
        "lineup_player_ids": tuple(f"p{index}" for index in range(1, 10)),
        "top_six_extra_base_hit_density": 0.12,
        "top_six_extra_base_hit_opportunities": 100,
        "top_six_connected_pairs": 3,
        "top_six_lineup_break_count": 2,
        "top_six_adjacency_opportunities": 5,
        "ground_ball_double_play_rate": 0.08,
        "ground_ball_double_play_opportunities": 50,
        "runner_advancement_rate": 0.31,
        "runner_advancement_opportunities": 40,
        "visual_players": 6,
        "lineup_size": 9,
        "effective_plate_appearances": 190,
    }
    values.update(changes)
    return ConversionSupportTrainingRow(**values)


class CalibrationContractTest(unittest.TestCase):
    def test_rows_are_frozen_strict_kst_contracts_with_explicit_lineage(self):
        row = first_five_row()
        self.assertEqual(row.source_sha256, (SOURCE_HASH,))
        self.assertIsNone(row.park_id)
        self.assertLess(row.feature_as_of, row.scheduled_first_pitch)
        with self.assertRaises(FrozenInstanceError):
            row.game_id = "changed"
        with self.assertRaisesRegex(ValueError, "KST"):
            replace(row, feature_as_of=row.feature_as_of.replace(tzinfo=None))
        with self.assertRaisesRegex(ValueError, "before scheduled_first_pitch"):
            replace(row, feature_as_of=row.scheduled_first_pitch)
        with self.assertRaisesRegex(ValueError, "source_sha256"):
            replace(row, source_sha256=("sha256:" + "2" * 64, SOURCE_HASH))

    def test_json_contract_rejects_unknown_keys_and_nonfinite_values(self):
        payload = first_five_row().to_dict()
        payload["unknown"] = True
        with self.assertRaisesRegex(ValueError, "fields"):
            calibration_row_from_dict(payload)

        payload = conversion_row().to_dict()
        payload["top_six_extra_base_hit_density"] = float("nan")
        with self.assertRaisesRegex(ValueError, "finite"):
            calibration_row_from_dict(payload)


class CalibrationCohortTest(unittest.TestCase):
    def test_training_rows_never_cross_initial_training_end(self):
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(
                first_five_row(date(2025, 12, 31)),
                first_five_row(date(2026, 1, 1)),
                first_five_row(date(2026, 3, 1)),
                first_five_row(date(2026, 6, 19)),
            ),
            handoff_rows=(),
            conversion_rows=(),
        )

        cohort = build_calibration_cohort(
            generation=generation,
            training_window=INITIAL_TRAINING_WINDOW,
            initial_validation=INITIAL_VALIDATION_WINDOW,
        )

        self.assertTrue(
            all(row.game_date <= date(2025, 12, 31) for row in cohort.training_rows)
        )
        self.assertEqual(
            tuple(row.game_date for row in cohort.initial_validation_rows),
            (date(2026, 3, 1),),
        )
        self.assertEqual(
            [row.game_date for row in cohort.excluded_rows],
            [date(2026, 1, 1), date(2026, 6, 19)],
        )

    def test_partitions_are_hard_coded_not_inferred_from_today(self):
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(first_five_row(),),
            handoff_rows=(),
            conversion_rows=(),
        )
        with self.assertRaisesRegex(ValueError, "hard initial training window"):
            build_calibration_cohort(
                generation,
                training_window=(date(2024, 3, 2), date(2025, 12, 31)),
                initial_validation=INITIAL_VALIDATION_WINDOW,
            )

    def test_missing_historical_lineup_is_counted_not_imputed(self):
        missing = conversion_row(
            lineup_player_ids=(),
            top_six_extra_base_hit_density=None,
            top_six_extra_base_hit_opportunities=None,
            top_six_connected_pairs=None,
            top_six_lineup_break_count=None,
            top_six_adjacency_opportunities=None,
            ground_ball_double_play_rate=None,
            ground_ball_double_play_opportunities=None,
            runner_advancement_rate=None,
            runner_advancement_opportunities=None,
            visual_players=None,
            lineup_size=None,
            effective_plate_appearances=None,
            exclusion_reasons=("missing_historical_lineup",),
        )
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(),
            handoff_rows=(),
            conversion_rows=(missing,),
        )

        coverage = inspect_calibration_coverage(generation)

        self.assertEqual(coverage.exclusions["missing_historical_lineup"], 1)
        self.assertEqual(coverage.conversion_rows, 0)
        self.assertEqual(coverage.family_statuses["run_conversion"], "deferred")
        self.assertEqual(coverage.excluded_by_component["run_conversion"], 1)
        self.assertEqual(
            coverage.excluded_by_date_block["training:run_conversion"], 1
        )
        self.assertEqual(coverage.excluded_by_team["run_conversion:LG"], 1)

    def test_cohort_and_coverage_are_strict_frozen_contracts(self):
        generation = CalibrationGeneration(
            source_generation_id="g-" + "1" * 64,
            source_manifest_hash=SOURCE_HASH,
            source_logical_schema_hash=SOURCE_HASH,
            base_dataset=None,
            first_five_rows=(first_five_row(),),
            handoff_rows=(),
            conversion_rows=(),
        )
        cohort = build_calibration_cohort(generation)
        coverage = inspect_calibration_coverage(cohort)

        with self.assertRaises(FrozenInstanceError):
            cohort.training_end = date(2026, 1, 1)
        with self.assertRaisesRegex(ValueError, "hard date boundaries"):
            replace(cohort, training_end=date(2026, 1, 1))
        with self.assertRaisesRegex(ValueError, "schema_version"):
            replace(coverage, schema_version="calibration-coverage.v2")
        with self.assertRaisesRegex(ValueError, "family_status"):
            replace(
                coverage,
                family_status_items=(("first_five", "ready"),),
            )

        self.assertIsInstance(cohort, CalibrationCohort)
        self.assertIsInstance(coverage, CalibrationCoverage)


class CalibrationPublicationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.games = load_normalized_history(FIXTURE)
        cls.dataset = build_training_rows(cls.games, regular_season_only=True)

    def _canonical_pointer(self, root: Path):
        write_training_dataset(self.dataset, root, builder_commit="a" * 40)
        (root / "CURRENT").rename(root / "current")
        return root / "current"

    def test_lowercase_pointer_verifies_generation_and_manifest_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "training"
            pointer_path = self._canonical_pointer(root)

            pointer = resolve_training_pointer(pointer_path)

            self.assertRegex(pointer.generation_id, r"^g-[0-9a-f]{64}$")
            self.assertEqual(pointer.manifest["generation_id"], pointer.generation_id)
            manifest_path = pointer.generation_path / "training-manifest-v3.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["builder_commit"] = "b" * 40
            manifest_path.write_text(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "manifest hash mismatch"):
                resolve_training_pointer(pointer_path)

    def test_rehashed_source_manifest_still_rejects_unknown_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "training"
            pointer_path = self._canonical_pointer(root)
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
            manifest_path = (
                root / "generations" / pointer["generation_id"]
                / "training-manifest-v3.json"
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["unknown"] = True
            manifest_bytes = (
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode()
            manifest_path.write_bytes(manifest_bytes)
            pointer["manifest_hash"] = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
            pointer_path.write_text(
                json.dumps(pointer, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "manifest fields"):
                resolve_training_pointer(pointer_path)

    def test_rehashed_source_manifest_cannot_fabricate_ledger_source_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "training"
            pointer_path = self._canonical_pointer(root)
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
            manifest_path = (
                root / "generations" / pointer["generation_id"]
                / "training-manifest-v3.json"
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["source_hashes"] = sorted(
                {*manifest["source_hashes"], "sha256:" + "f" * 64}
            )
            manifest_bytes = (
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode()
            manifest_path.write_bytes(manifest_bytes)
            pointer["manifest_hash"] = (
                "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
            )
            pointer_path.write_text(
                json.dumps(pointer, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "source hashes"):
                resolve_training_pointer(pointer_path)

    def test_arbitrary_json_is_not_accepted_as_frozen_evidence(self):
        game = next(game for game in self.games if game.game_id == "20260620-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = {
                "game_id": game.game_id,
                "scheduled_first_pitch": game.scheduled_first_pitch.isoformat(),
                "generated_at": (game.scheduled_first_pitch - timedelta(hours=1)).isoformat(),
                "identity_lock": {
                    "game_date": game.game_date.isoformat(),
                    "away_team_id": game.away_team_id,
                    "home_team_id": game.home_team_id,
                },
                "baseball_input": {
                    "away_team": game.away_team_id,
                    "home_team": game.home_team_id,
                    "bullpen": {
                        "away": {"bridge_runs": 1.2},
                        "home": {"bridge_runs": 0.8},
                    },
                },
            }
            after = {
                **before,
                "generated_at": (game.scheduled_first_pitch + timedelta(minutes=1)).isoformat(),
                "baseball_input": {
                    **before["baseball_input"],
                    "bullpen": {
                        "away": {"bridge_runs": 0.0},
                        "home": {"bridge_runs": 0.0},
                    },
                },
            }
            (root / "before.json").write_text(json.dumps(before), encoding="utf-8")
            (root / "after.json").write_text(json.dumps(after), encoding="utf-8")

            frozen = _load_frozen_publication_evidence(root, (game,))

            self.assertEqual(frozen.bridge_expectations, {})
            self.assertEqual(frozen.conversion_evidence, {})
            self.assertEqual(frozen.source_sha256, ())
            self.assertIn(
                "missing_bound_frozen_publication",
                frozen.exclusion_reasons[(game.game_id, game.away_team_id)],
            )

    def test_bound_frozen_publication_builds_conversion_evidence(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_frozen_conversion_publication(root, game)

            frozen = _load_frozen_publication_evidence(root, (game,))

            evidence = frozen.conversion_evidence[(game.game_id, game.away_team_id)]
            self.assertAlmostEqual(evidence.top_six_extra_base_hit_density, 0.135)
            self.assertEqual(evidence.top_six_extra_base_hit_opportunities, 600)
            self.assertEqual(evidence.top_six_connected_pairs, 5)
            self.assertEqual(evidence.top_six_lineup_break_count, 0)
            self.assertEqual(evidence.top_six_adjacency_opportunities, 5)
            self.assertAlmostEqual(evidence.ground_ball_double_play_rate, 0.05)
            self.assertEqual(evidence.ground_ball_double_play_opportunities, 900)
            self.assertAlmostEqual(evidence.runner_advancement_rate, 0.57036)
            self.assertEqual(evidence.runner_advancement_opportunities, 900)
            self.assertEqual(evidence.visual_players, 8)
            self.assertEqual(evidence.lineup_size, 9)
            self.assertEqual(evidence.effective_plate_appearances, 900)
            self.assertEqual(frozen.exclusion_reasons, {})
            pointer = resolve_training_pointer(
                self._canonical_pointer(root / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted(
                    set(pointer.manifest["source_hashes"])
                    | set(frozen.source_sha256)
                )),
                historical_lineups=frozen.lineups,
                historical_conversion_evidence=frozen.conversion_evidence,
                conversion_exclusion_reasons=frozen.exclusion_reasons,
            )
            row = next(
                row
                for row in generation.conversion_rows
                if row.game_id == game.game_id
                and row.batting_team_id == game.away_team_id
            )
            self.assertTrue(row.eligible)

    def test_tampered_frozen_publication_is_excluded(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            final = _write_frozen_conversion_publication(root, game)
            path = final / "v2-input" / "baseball-evidence.json"
            path.write_bytes(path.read_bytes() + b" ")

            frozen = _load_frozen_publication_evidence(root, (game,))

            self.assertEqual(frozen.conversion_evidence, {})
            self.assertIn(
                "invalid_bound_frozen_publication",
                frozen.exclusion_reasons[(game.game_id, game.away_team_id)],
            )

    def test_exact_source_backed_conversion_evidence_can_make_a_row_eligible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(root))
            game = next(
                game for game in self.games if game.game_id == "20240401-LG-HH"
            )
            lineup = tuple(f"p{slot}" for slot in range(1, 10))
            evidence = HistoricalConversionEvidence(
                schema_version="historical-conversion-evidence.v1",
                game_id=game.game_id,
                game_date=game.game_date,
                scheduled_first_pitch=game.scheduled_first_pitch,
                batting_team_id=game.away_team_id,
                lineup_player_ids=lineup,
                source_sha256=(game.source_hashes[0],),
                feature_as_of=game.scheduled_first_pitch - timedelta(minutes=30),
                top_six_extra_base_hit_density=0.14,
                top_six_extra_base_hit_opportunities=720,
                top_six_connected_pairs=4,
                top_six_lineup_break_count=1,
                top_six_adjacency_opportunities=5,
                ground_ball_double_play_rate=0.07,
                ground_ball_double_play_opportunities=990,
                runner_advancement_rate=0.62,
                runner_advancement_opportunities=990,
                visual_players=8,
                lineup_size=9,
                effective_plate_appearances=990,
            )

            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
                historical_conversion_evidence={
                    (game.game_id, game.away_team_id): evidence,
                },
            )

            row = next(
                row
                for row in generation.conversion_rows
                if row.game_id == game.game_id
                and row.batting_team_id == game.away_team_id
            )
            self.assertTrue(row.eligible)
            self.assertEqual(row.lineup_player_ids, lineup)
            self.assertEqual(row.top_six_extra_base_hit_opportunities, 720)
            self.assertEqual(row.top_six_connected_pairs, 4)
            self.assertEqual(row.top_six_lineup_break_count, 1)
            self.assertEqual(row.visual_players, 8)
            self.assertEqual(row.effective_plate_appearances, 990)

    def test_publication_is_immutable_deep_validated_and_updates_only_lowercase_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer_path = self._canonical_pointer(canonical_root)
            pointer_bytes = pointer_path.read_bytes()
            pointer = resolve_training_pointer(pointer_path)
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            self.assertTrue(
                all(
                    row.game_date <= INITIAL_VALIDATION_WINDOW[1]
                    for row in generation.all_rows
                )
            )
            self.assertTrue(
                all(
                    row.game_date <= INITIAL_VALIDATION_WINDOW[1]
                    for row in generation.base_dataset.all_rows
                )
            )

            publication = publish_calibration_generation(
                generation,
                root / "calibration",
                builder_revision="b" * 40,
            )
            validated = validate_calibration_generation(root / "calibration" / "current")

            self.assertEqual(validated.generation_id, publication.generation_id)
            self.assertEqual(
                validated.manifest["logical_schema_version"],
                CALIBRATION_LOGICAL_SCHEMA_VERSION,
            )
            self.assertTrue((root / "calibration" / "current").is_file())
            self.assertNotIn(
                "CURRENT", {path.name for path in (root / "calibration").iterdir()}
            )
            self.assertEqual(pointer_path.read_bytes(), pointer_bytes)
            self.assertEqual(
                validated.manifest["row_counts"]["first-five-training"],
                len(generation.first_five_rows),
            )
            self.assertEqual(
                publish_calibration_generation(
                    generation,
                    root / "calibration",
                    builder_revision="b" * 40,
                ).generation_id,
                publication.generation_id,
            )

    def test_publication_rejects_source_root_overlap_without_changing_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer_path = self._canonical_pointer(canonical_root)
            pointer_bytes = pointer_path.read_bytes()
            pointer = resolve_training_pointer(pointer_path)
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            alias = root / "canonical-alias"
            alias.symlink_to(canonical_root, target_is_directory=True)

            for output_root in (
                canonical_root,
                canonical_root / "calibration",
                root,
                alias / "calibration",
            ):
                with self.subTest(output_root=output_root):
                    with self.assertRaisesRegex(ValueError, "source training root"):
                        publish_calibration_generation(
                            generation,
                            output_root,
                            builder_revision="b" * 40,
                        )
                    self.assertEqual(pointer_path.read_bytes(), pointer_bytes)

    def test_deep_validation_rejects_base_row_after_validation_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(canonical_root))
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            output_root = root / "calibration"
            publish_calibration_generation(
                generation,
                output_root,
                builder_revision="b" * 40,
            )
            current_bytes = (output_root / "current").read_bytes()
            invalid = replace(generation, base_dataset=self.dataset)

            with self.assertRaisesRegex(ValueError, "calibration date boundaries"):
                publish_calibration_generation(
                    invalid,
                    output_root,
                    builder_revision="b" * 40,
                )

            self.assertEqual((output_root / "current").read_bytes(), current_bytes)

    def test_deep_validation_rejects_calibration_row_after_validation_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(canonical_root))
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            source_row = generation.first_five_rows[0]
            future_pitch = datetime(2026, 6, 20, 18, 30, tzinfo=KST)
            future_row = replace(
                source_row,
                game_id="20260620-LG-HH",
                game_date=date(2026, 6, 20),
                scheduled_first_pitch=future_pitch,
                feature_as_of=future_pitch - timedelta(hours=1),
                label_as_of=future_pitch + timedelta(hours=5),
            )
            invalid = replace(
                generation,
                first_five_rows=tuple(sorted(
                    (*generation.first_five_rows, future_row),
                    key=lambda row: (
                        row.game_date,
                        row.game_id,
                        type(row).__name__,
                        row.team_id,
                    ),
                )),
            )

            with self.assertRaisesRegex(ValueError, "calibration date boundaries"):
                publish_calibration_generation(
                    invalid,
                    root / "calibration",
                    builder_revision="b" * 40,
                )

            self.assertFalse((root / "calibration" / "current").exists())

    def test_deep_validation_recomputes_coverage_and_family_statuses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(canonical_root))
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            publication = publish_calibration_generation(
                generation, root / "calibration", builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            manifest = json.loads(publication.manifest_path.read_text(encoding="utf-8"))
            manifest["family_statuses"]["first_five"] = "deferred"
            identity = {key: value for key, value in manifest.items() if key != "generation_id"}
            manifest["generation_id"] = "g-" + hashlib.sha256(
                json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            manifest_bytes = (
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode()
            publication.manifest_path.write_bytes(manifest_bytes)
            replacement = generation_path.with_name(manifest["generation_id"])
            generation_path.rename(replacement)
            current = {
                "generation_id": manifest["generation_id"],
                "manifest_hash": "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
            }
            (root / "calibration" / "current").write_text(
                json.dumps(current, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "coverage"):
                validate_calibration_generation(root / "calibration" / "current")

    def test_deep_validation_rejects_reidentified_outer_base_row_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(canonical_root))
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=self.games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
            )
            publication = publish_calibration_generation(
                generation, root / "calibration", builder_revision="b" * 40,
            )
            generation_path = publication.manifest_path.parent
            manifest = json.loads(publication.manifest_path.read_text(encoding="utf-8"))
            manifest["row_counts"]["starter-appearance"] += 1
            identity = {key: value for key, value in manifest.items() if key != "generation_id"}
            manifest["generation_id"] = "g-" + hashlib.sha256(
                json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            manifest_bytes = (
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode()
            publication.manifest_path.write_bytes(manifest_bytes)
            replacement = generation_path.with_name(manifest["generation_id"])
            generation_path.rename(replacement)
            current = {
                "generation_id": manifest["generation_id"],
                "manifest_hash": "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
            }
            (root / "calibration" / "current").write_text(
                json.dumps(current, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "row_counts"):
                validate_calibration_generation(root / "calibration" / "current")

    def test_missing_early_exit_relay_interval_is_an_explicit_handoff_exclusion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(root))
            target = next(game for game in self.games if game.game_id == "20240401-LG-HH")
            early_pitchers = tuple(
                replace(pitcher, outs=14)
                if pitcher.team_id == "LG" and pitcher.starter
                else pitcher
                for pitcher in target.pitchers
            )
            games = tuple(
                replace(target, pitchers=early_pitchers)
                if game.game_id == target.game_id
                else game
                for game in self.games
            )

            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
                handoff_labels={},
            )

            early = next(
                row
                for row in generation.handoff_rows
                if row.game_id == "20240401-LG-HH" and row.pitching_team_id == "LG"
            )
            self.assertEqual(
                early.exclusion_reasons, ("missing_handoff_relay_interval",)
            )
            self.assertIsNone(early.official_bridge_runs)
            self.assertIsNone(early.base_bridge_expected_runs)

    def test_handoff_base_is_scaled_to_exact_exposure_and_uses_latest_feature_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(root))
            target = next(game for game in self.games if game.game_id == "20240401-LG-HH")
            early_pitchers = tuple(
                replace(pitcher, outs=14)
                if pitcher.team_id == "LG" and pitcher.starter
                else pitcher
                for pitcher in target.pitchers
            )
            games = tuple(
                replace(target, pitchers=early_pitchers)
                if game.game_id == target.game_id
                else game
                for game in self.games
            )
            source_hash = target.source_hashes[0]
            bullpen_row = next(
                row
                for row in self.dataset.bullpen_segments
                if row.game_id == target.game_id and row.team_id == "LG"
            )
            base_as_of = bullpen_row.feature_as_of - timedelta(days=1)

            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
                handoff_labels={
                    target.game_id: (
                        NormalizedHandoffLabel("LG", 14, 1, 1, (source_hash,)),
                    )
                },
                base_bridge_expectations={
                    (target.game_id, "LG"): (1.2, base_as_of, (source_hash,))
                },
            )

            handoff = next(
                row
                for row in generation.handoff_rows
                if row.game_id == target.game_id and row.pitching_team_id == "LG"
            )
            self.assertAlmostEqual(handoff.base_bridge_expected_runs, 0.2)
            self.assertEqual(handoff.feature_as_of, bullpen_row.feature_as_of)

    def test_handoff_base_exposure_is_clamped_for_zero_out_starter(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "canonical"
            pointer = resolve_training_pointer(self._canonical_pointer(root))
            target = next(game for game in self.games if game.game_id == "20240401-LG-HH")
            games = tuple(
                replace(
                    target,
                    pitchers=tuple(
                        replace(pitcher, outs=0)
                        if pitcher.team_id == "LG" and pitcher.starter
                        else pitcher
                        for pitcher in target.pitchers
                    ),
                )
                if game.game_id == target.game_id
                else game
                for game in self.games
            )
            source_hash = target.source_hashes[0]

            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(pointer.manifest["source_hashes"]),
                handoff_labels={
                    target.game_id: (
                        NormalizedHandoffLabel("LG", 0, 3, 1, (source_hash,)),
                    )
                },
                base_bridge_expectations={
                    (target.game_id, "LG"): (
                        1.2,
                        target.scheduled_first_pitch - timedelta(hours=1),
                        (source_hash,),
                    )
                },
            )

            handoff = next(
                row
                for row in generation.handoff_rows
                if row.game_id == target.game_id and row.pitching_team_id == "LG"
            )
            self.assertAlmostEqual(handoff.base_bridge_expected_runs, 1.8)

    def test_malformed_handoff_game_does_not_erase_valid_game(self):
        source_games = [
            game for game in self.games if game.game_id in {
                "20240401-LG-HH", "20240402-HH-LG",
            }
        ]
        games = tuple(
            replace(
                game,
                pitchers=tuple(
                    replace(pitcher, outs=14)
                    if pitcher.starter and index == 0
                    else pitcher
                    for index, pitcher in enumerate(game.pitchers)
                ),
            )
            for game in source_games
        )
        valid = games[0]
        valid_starter = next(pitcher for pitcher in valid.pitchers if pitcher.starter)
        label = NormalizedHandoffLabel(
            valid_starter.team_id,
            14,
            1,
            1,
            (valid.source_hashes[0],),
        )
        official_hash = "sha256:" + "9" * 64

        with patch(
            "analysis_tools.model_v2.calibration_data._load_handoff_game",
            side_effect=[((label,), (official_hash,)), ValueError("bad relay envelope")],
        ):
            evidence = _load_handoff_labels(
                Path("unused-cache"),
                games,
                Path("unused-postgame"),
            )

        self.assertEqual(evidence.labels[valid.game_id], (label,))
        self.assertIn(official_hash, evidence.source_sha256)
        malformed = games[1]
        malformed_team = next(
            pitcher.team_id for pitcher in malformed.pitchers
            if pitcher.starter and pitcher.outs < 15
        )
        self.assertEqual(
            evidence.exclusion_reasons[(malformed.game_id, malformed_team)],
            ("malformed_handoff_evidence",),
        )
        with tempfile.TemporaryDirectory() as directory:
            pointer = resolve_training_pointer(
                self._canonical_pointer(Path(directory) / "canonical")
            )
            generation = build_calibration_generation(
                source_dataset=self.dataset,
                games=games,
                source_pointer=pointer,
                verified_source_sha256=tuple(sorted(
                    set(pointer.manifest["source_hashes"]) | {official_hash}
                )),
                handoff_labels=evidence.labels,
                handoff_exclusion_reasons=evidence.exclusion_reasons,
                base_bridge_expectations={
                    (valid.game_id, valid_starter.team_id): (
                        0.8,
                        valid.scheduled_first_pitch - timedelta(hours=1),
                        (valid.source_hashes[0],),
                    )
                },
            )
        valid_row = next(
            row
            for row in generation.handoff_rows
            if row.game_id == valid.game_id
            and row.pitching_team_id == valid_starter.team_id
        )
        malformed_row = next(
            row
            for row in generation.handoff_rows
            if row.game_id == malformed.game_id
            and row.pitching_team_id == malformed_team
        )
        self.assertTrue(valid_row.eligible)
        self.assertFalse(malformed_row.eligible)
        self.assertEqual(
            malformed_row.exclusion_reasons,
            ("malformed_handoff_evidence",),
        )

    def test_official_handoff_uses_canonical_latest_correction_reader(self):
        game = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        with tempfile.TemporaryDirectory() as directory:
            data_root = Path(directory) / "data"
            postgame_root = data_root / "postgame"
            postgame_root.mkdir(parents=True)
            with patch(
                "analysis_tools.model_v2.calibration_data.read_latest_artifact",
                side_effect=FileNotFoundError,
            ) as reader:
                with self.assertRaisesRegex(ValueError, "official_postgame_missing"):
                    _read_official_handoff_result(postgame_root, game)

            reader.assert_called_once_with(
                data_root,
                "postgame",
                game.game_id,
                game_date=game.game_date,
            )

    def test_missing_source_hashes_defer_every_affected_family_without_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer_path = self._canonical_pointer(canonical_root)
            pointer_bytes = pointer_path.read_bytes()
            source_cache = root / "sources"
            source_cache.mkdir()
            frozen = root / "pregame"
            frozen.mkdir()
            postgame = root / "postgame"
            postgame.mkdir()
            output_root = root / "calibration"
            report_path = root / "preflight.json"

            report = run_calibration_preflight(
                training_pointer=pointer_path,
                source_cache=source_cache,
                frozen_pregame_root=frozen,
                official_postgame_root=postgame,
                output_generation_root=output_root,
                output=report_path,
                builder_revision="b" * 40,
            )

            self.assertEqual(report["status"], "deferred")
            self.assertTrue(report["missing_source_sha256"])
            self.assertEqual(
                set(report["family_statuses"].values()), {"deferred"}
            )
            missing = set(report["missing_source_sha256"])
            self.assertTrue(report["family_missing_source_sha256"]["first_five"])
            self.assertTrue(
                report["family_missing_source_sha256"]["run_conversion"]
            )
            self.assertEqual(
                report["family_missing_source_sha256"]["handoff"],
                [],
            )
            self.assertTrue(all(
                set(values).issubset(missing)
                for values in report["family_missing_source_sha256"].values()
            ))
            self.assertFalse((output_root / "current").exists())
            self.assertEqual(pointer_path.read_bytes(), pointer_bytes)
            self.assertEqual(
                report_path.read_bytes(),
                (json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n").encode(),
            )

    def test_preflight_report_cannot_target_canonical_training_current(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical_root = root / "canonical"
            pointer_path = self._canonical_pointer(canonical_root)
            pointer_bytes = pointer_path.read_bytes()
            source_cache = root / "sources"
            frozen = root / "pregame"
            postgame = root / "postgame"
            for path in (source_cache, frozen, postgame):
                path.mkdir()

            with self.assertRaisesRegex(ValueError, "report path"):
                run_calibration_preflight(
                    training_pointer=pointer_path,
                    source_cache=source_cache,
                    frozen_pregame_root=frozen,
                    official_postgame_root=postgame,
                    output_generation_root=root / "calibration",
                    output=pointer_path,
                    builder_revision="b" * 40,
                )

            self.assertEqual(pointer_path.read_bytes(), pointer_bytes)


if __name__ == "__main__":
    unittest.main()
