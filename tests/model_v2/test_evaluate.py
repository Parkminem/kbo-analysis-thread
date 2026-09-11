import json
import hashlib
import os
from pathlib import Path
import random
import shutil
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import (
    ExitStack,
    contextmanager,
    nullcontext as _nullcontext,
    redirect_stderr,
    redirect_stdout,
)
from copy import deepcopy
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from analysis_tools.model_v2.cli import build_parser, main
from analysis_tools.model_v2 import evaluate as evaluate_module
from analysis_tools.model_v2.evaluate import (
    brier_score,
    evaluate_conversion_acceptance,
    evaluate_first_five_acceptance,
    evaluate_games,
    evaluate_handoff_acceptance,
    evaluate_repeated_error_replay_roots,
    mean_absolute_error,
    _load_official_postgame_rows,
    _read_official_publication,
    _read_pinned_regular_file,
    _require_exact_replay_publication,
    _write_immutable_evaluation,
    _evaluator_revision,
    _first_five_metric_row,
    _five_bin_ece,
    _has_first_five_market,
    _paired_brier_delta,
    _selective_brier_interval,
)
from analysis_tools.model_v2.training_data import (
    build_training_rows,
    load_normalized_history,
    write_training_dataset,
)


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "evaluation_games.jsonl"
HISTORY = Path(__file__).parents[1] / "fixtures" / "model_v2" / "historical_games.jsonl"


def _sha256(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _json_hash(value):
    encoded = json.dumps(
        value, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return _sha256(encoded)


def _write_official_publication(directory, payload):
    directory.mkdir()
    summary = json.dumps(
        payload, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    (directory / "summary.json").write_bytes(summary)
    (directory / "SHA256SUMS").write_text(
        f"{hashlib.sha256(summary).hexdigest()}  ./summary.json\n",
        encoding="ascii",
    )


def _rewrite_official(directory, mutate):
    payload = json.loads((directory / "summary.json").read_text())
    mutate(payload)
    summary = json.dumps(
        payload, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    (directory / "summary.json").write_bytes(summary)
    (directory / "SHA256SUMS").write_text(
        f"{hashlib.sha256(summary).hexdigest()}  ./summary.json\n",
        encoding="ascii",
    )


def _append_official_checksum(directory, relative, payload):
    marker = directory / "SHA256SUMS"
    marker.write_text(
        marker.read_text(encoding="ascii")
        + f"{hashlib.sha256(payload).hexdigest()}  ./{relative}\n",
        encoding="ascii",
    )


@contextmanager
def _stacked_patches(patches):
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        yield


def _first_five_acceptance_rows(count, *, replay=False):
    rows = []
    market_floor = 30 if replay else 60
    for index in range(count):
        outcome = index % 2
        feature_lineage = _pregame_feature_lineage(
            "2026-07-01" if replay else "2026-03-01"
        )
        row = {
            "game_id": f"{'replay' if replay else 'initial'}-ff-{index:03d}",
            "game_date": "2026-07-01" if replay else "2026-03-01",
            "baseline_first_five_total": 5.0,
            "candidate_first_five_total": 4.0,
            "actual_first_five_total": 4.0,
            "baseline_full_game_total": 8.2,
            "candidate_full_game_total": 8.0,
            "actual_full_game_total": 8.0,
            "baseline_row_sha256": _json_hash({
                "variant": "baseline", "game_id": f"{'replay' if replay else 'initial'}-ff-{index:03d}"
            }),
            "candidate_row_sha256": _json_hash({
                "variant": "first-five", "game_id": f"{'replay' if replay else 'initial'}-ff-{index:03d}"
            }),
            "scheduled_first_pitch": (
                "2026-07-01T18:30:00+09:00"
                if replay else "2026-03-01T18:30:00+09:00"
            ),
            "feature_lineage": feature_lineage,
            "authoritative_source_references": (
                _authoritative_source_references(feature_lineage)
            ),
            "repeated_error_tags": (
                ["first_five_total_direction_instability"]
                if index < 3
                else []
            ),
        }
        if index < market_floor:
            row.update({
                "market_line": 4.5,
                "baseline_selected_outcome": outcome,
                "candidate_selected_outcome": outcome,
                "baseline_selected_probability": 0.6 if outcome else 0.4,
                "candidate_selected_probability": 0.95 if outcome else 0.05,
            })
        rows.append(row)
    return rows


def _first_five_replay_pair(
    *,
    baseline_event,
    baseline_probabilities,
    candidate_event,
    candidate_probabilities,
    actual_first_five_total,
    line=4.5,
):
    def replay_row(variant, event, probabilities):
        return {
            "sha256": _json_hash({"variant": variant}),
            "scores": {
                "first_five_total_mean": 4.0,
                "full_game_total_mean": 8.0,
            },
            "market_products": [{
                "product_id": "first_five_total",
                "selected_event": event,
                "selected_probability": probabilities[event],
                "probabilities": probabilities,
                "line": line,
            }],
        }

    return {
        "game_id": "20260301-AWAY-HOME",
        "game_date": "2026-03-01",
        "baseline": replay_row(
            "baseline", baseline_event, baseline_probabilities
        ),
        "candidate": replay_row(
            "first-five", candidate_event, candidate_probabilities
        ),
        "official": {
            "actual_first_five_total": actual_first_five_total,
            "actual_full_game_total": 8.0,
        },
    }


def _leaf_paths(value, prefix=""):
    if isinstance(value, dict):
        return [
            path
            for key in sorted(value)
            for path in _leaf_paths(
                value[key], f"{prefix}.{key}" if prefix else key
            )
        ]
    if isinstance(value, list):
        return [
            path
            for index, item in enumerate(value)
            for path in _leaf_paths(item, f"{prefix}[{index}]")
        ]
    return [prefix]


def _pregame_feature_lineage(game_date):
    specifications = {
        "starter": ({"home": {"starter_id": "H"}, "away": {"starter_id": "A"}}, ("final_snapshot", "baseball_evidence")),
        "offense": ({"home": {"traffic_mean": 1.0}, "away": {"traffic_mean": 1.0}}, ("final_snapshot", "baseball_evidence", "visual_response")),
        "bullpen": ({"home": {"bridge_runs": 1.0}, "away": {"bridge_runs": 1.0}}, ("baseball_evidence",)),
        "handoff": ({"home": {"status": "available"}, "away": {"status": "available"}}, ("baseball_evidence",)),
        "context": ({"uncertainty": 0.1}, ("game_context",)),
        "market": ({"thresholds": {"full_game_total": 8.5}}, ("market_thresholds",)),
    }
    families = {}
    for family, (material, source_kinds) in specifications.items():
        families[family] = {
            "material": material,
            "input_sha256": _json_hash(material),
            "fields": _leaf_paths(material),
            "sources": [
                {
                    "source_id": f"opaque-{family}-{source_kind}",
                    "source_kind": source_kind,
                    "source_sha256": "sha256:" + "a" * 64,
                    "as_of": f"{game_date}T12:00:00+09:00",
                    "evidence_class": "immutable_pregame",
                }
                for source_kind in source_kinds
            ],
        }
    lineage = {
        "schema_version": "calibration-feature-lineage.v1",
        "families": families,
        "sha256": None,
    }
    lineage["sha256"] = _json_hash({
        key: value for key, value in lineage.items() if key != "sha256"
    })
    return lineage


def _authoritative_source_references(lineage):
    by_id = {}
    for family in lineage["families"].values():
        for source in family["sources"]:
            by_id[source["source_id"]] = {
                key: source[key]
                for key in ("source_id", "source_kind", "source_sha256", "as_of")
            }
    return [by_id[source_id] for source_id in sorted(by_id)]


def _handoff_acceptance_rows(count, *, replay=False):
    rows = []
    for index in range(count):
        actual = float(index % 3)
        covered = index % 10 != 0
        rows.append({
            "game_id": f"{'replay' if replay else 'initial'}-handoff-{index:03d}",
            "game_date": "2026-07-01" if replay else "2026-03-01",
            "team_id": f"TEAM-{index % 5}",
            "baseline_row_sha256": _json_hash({
                "variant": "baseline", "game_id": f"handoff-{index:03d}"
            }),
            "candidate_row_sha256": _json_hash({
                "variant": "handoff", "game_id": f"handoff-{index:03d}"
            }),
            "expected_starter_outs": 14.5,
            "actual_starter_outs": 14,
            "baseline_bridge_mean": actual + 0.5,
            "candidate_bridge_mean": actual,
            "baseline_bridge_q90": actual + 3.0,
            "candidate_bridge_q90": actual + (1.0 if covered else -1.0),
            "actual_bridge_runs": actual,
            "baseline_late_draws_sha256": "sha256:" + "a" * 64,
            "candidate_late_draws_sha256": "sha256:" + "a" * 64,
        })
    return rows


def _conversion_acceptance_rows(count, *, replay=False):
    retained_n = int(count * 0.6)
    rows = []
    for index in range(count):
        retained = index < retained_n
        probability = 0.9 if retained else 0.1
        rows.append({
            "game_id": f"{'replay' if replay else 'initial'}-conversion-{index:03d}",
            "game_date": "2026-07-01" if replay else "2026-03-01",
            "product_id": f"product-{index:03d}",
            "baseline_row_sha256": _json_hash({
                "variant": "baseline", "game_id": f"conversion-{index:03d}"
            }),
            "candidate_row_sha256": _json_hash({
                "variant": "run-conversion", "game_id": f"conversion-{index:03d}"
            }),
            "response_active": True,
            "non_push": True,
            "baseline_priority_eligible": True,
            "candidate_retained": retained,
            "baseline_selected_probability": probability,
            "candidate_selected_probability": probability,
            "baseline_raw_probabilities": {
                "selected": probability,
                "other": 1.0 - probability,
            },
            "candidate_raw_probabilities": {
                "selected": probability,
                "other": 1.0 - probability,
            },
            "selected_outcome": 1,
            "baseline_score_array_sha256": "sha256:" + "b" * 64,
            "candidate_score_array_sha256": "sha256:" + "b" * 64,
        })
    return rows


def _first_five_build():
    row = {
        "schema_version": "first-five-monitor-row.v1",
        "game_id": "20260714-LG-KT",
        "game_date": "2026-07-14",
        "model": "v2",
        "pregame_artifact_sha256": "sha256:" + "a" * 64,
        "market_line": 4.5,
        "over_probability": 0.6,
        "under_probability": 0.4,
        "push_probability": 0.0,
        "selected_direction": "over",
        "predicted_first_five_total": 5.1,
        "predicted_full_game_total": 8.9,
        "actual_first_five_total": 6,
        "actual_full_game_total": 9,
        "official_result_sha256": "sha256:" + "b" * 64,
    }
    return {
        "schema_version": "first-five-monitor-build.v1",
        "candidate_n": 2,
        "eligible_n": 1,
        "excluded_n": 1,
        "reasons": {"v1_required_fields_missing": 1},
        "exclusions": [
            {
                "game_id": row["game_id"],
                "game_date": row["game_date"],
                "model": "v1",
                "reason": "v1_required_fields_missing",
            }
        ],
        "rows": [row],
    }


class MetricPrimitiveTest(unittest.TestCase):
    def test_mae_and_brier_are_hand_computable(self):
        self.assertAlmostEqual(mean_absolute_error([4.0, 2.0], [5, 0]), 1.5)
        self.assertAlmostEqual(brier_score([0.8, 0.3], [1, 0]), 0.065)

    def test_first_five_under_selection_uses_matching_event_probability(self):
        row = _first_five_metric_row(_first_five_replay_pair(
            baseline_event="under",
            baseline_probabilities={"over": 0.25, "under": 0.65, "push": 0.10},
            candidate_event="under",
            candidate_probabilities={"over": 0.30, "under": 0.60, "push": 0.10},
            actual_first_five_total=4.0,
        ))

        self.assertEqual(row.get("baseline_selected_event"), "under")
        self.assertEqual(row.get("candidate_selected_event"), "under")
        self.assertEqual(row["baseline_selected_probability"], 0.65)
        self.assertEqual(row["candidate_selected_probability"], 0.60)
        self.assertEqual(row.get("baseline_selected_outcome"), 1)
        self.assertEqual(row.get("candidate_selected_outcome"), 1)
        self.assertTrue(_has_first_five_market(row))
        self.assertAlmostEqual(
            _five_bin_ece([row], "candidate_selected_probability"), 0.40
        )

    def test_first_five_push_excludes_both_selected_events_with_push_mass(self):
        row = _first_five_metric_row(_first_five_replay_pair(
            baseline_event="over",
            baseline_probabilities={"over": 0.55, "under": 0.35, "push": 0.10},
            candidate_event="under",
            candidate_probabilities={"over": 0.25, "under": 0.65, "push": 0.10},
            actual_first_five_total=4.5,
        ))

        self.assertEqual(row["baseline_selected_probability"], 0.55)
        self.assertEqual(row["candidate_selected_probability"], 0.65)
        self.assertIsNone(row.get("baseline_selected_outcome"))
        self.assertIsNone(row.get("candidate_selected_outcome"))
        self.assertFalse(_has_first_five_market(row))

    def test_first_five_mixed_directions_use_model_specific_brier_and_ece(self):
        row = _first_five_metric_row(_first_five_replay_pair(
            baseline_event="over",
            baseline_probabilities={"over": 0.60, "under": 0.30, "push": 0.10},
            candidate_event="under",
            candidate_probabilities={"over": 0.20, "under": 0.70, "push": 0.10},
            actual_first_five_total=6.0,
        ))

        self.assertEqual(row.get("baseline_selected_outcome"), 1)
        self.assertEqual(row.get("candidate_selected_outcome"), 0)
        metric = _paired_brier_delta([row], seed=20260714, resamples=2000)
        self.assertAlmostEqual(metric["baseline"], 0.16)
        self.assertAlmostEqual(metric["candidate"], 0.49)
        self.assertAlmostEqual(metric["delta"], 0.33)
        self.assertAlmostEqual(
            _five_bin_ece([row], "candidate_selected_probability"), 0.70
        )


class PublicReplayRootIntegrityTest(unittest.TestCase):
    def _public_replay_case(self, *, include_candidate=False):
        from analysis_tools.model_v2.calibration_acceptance import (
            compile_repeated_error_replay,
        )
        from tests.model_v2.test_live_pipeline import (
            _SlateFixture,
            _install_replay_frozen_root,
            _write_component_artifacts,
        )

        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        frozen_root = _install_replay_frozen_root(fixture)
        baseline_root = fixture.root / "integrity-baseline"
        baseline_manifest = compile_repeated_error_replay(
            variant="baseline",
            config=fixture.config_path,
            fitted=fixture.fitted_path,
            frozen_pregame_root=frozen_root,
            active_artifacts={
                "first_five": None,
                "handoff": None,
                "run_conversion": None,
            },
            seed=20260714,
            output_root=baseline_root,
        )
        candidate_roots = {
            "first_five": None,
            "handoff": None,
            "run_conversion": None,
            "combined": None,
        }
        active_artifacts = {
            "first_five": None,
            "handoff": None,
            "run_conversion": None,
        }
        if include_candidate:
            _artifacts, artifact_paths = _write_component_artifacts(fixture)
            candidate_root = fixture.root / "integrity-first-five"
            compile_repeated_error_replay(
                variant="first-five",
                config=fixture.config_path,
                fitted=fixture.fitted_path,
                frozen_pregame_root=frozen_root,
                active_artifacts={
                    "first_five": artifact_paths["first_five"],
                    "handoff": None,
                    "run_conversion": None,
                },
                seed=20260714,
                output_root=candidate_root,
            )
            candidate_roots["first_five"] = candidate_root
            active_artifacts["first_five"] = artifact_paths["first_five"]
        official_root = fixture.root / "empty-official"
        official_root.mkdir()
        return {
            "fixture": fixture,
            "baseline_root": baseline_root,
            "baseline_manifest": baseline_manifest,
            "candidate_roots": candidate_roots,
            "kwargs": {
                "config": fixture.config_path,
                "fitted": fixture.fitted_path,
                "baseline_root": baseline_root,
                "candidate_roots": candidate_roots,
                "active_artifacts": active_artifacts,
                "frozen_pregame_root": frozen_root,
                "official_postgame_root": official_root,
                "implementation_revision": _evaluator_revision(),
                "bootstrap_seed": 20260714,
                "bootstrap_resamples": 2000,
                "output": fixture.root / "integrity-acceptance.json",
            },
        }

    @staticmethod
    def _legacy_loader_guard():
        return patch.object(
            evaluate_module,
            "load_repeated_error_replay_root",
            side_effect=AssertionError("legacy replay loader was called"),
            create=True,
        )

    @staticmethod
    def _frozen_manifest(case):
        return next(
            case["kwargs"]["frozen_pregame_root"].glob(
                "*/final/v2-input/manifest.json"
            )
        )

    def _source_candidates(self, case):
        manifest_path = self._frozen_manifest(case)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        return [
            (
                source["path"],
                case["fixture"].repository_root / source["path"],
                manifest_path.parent / source["path"],
            )
            for source in manifest["sources"]
        ]

    def _install_local_source_candidates(self, case):
        candidates = self._source_candidates(case)
        for _relative, repository_path, local_path in candidates:
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_bytes(repository_path.read_bytes())
        return candidates

    @staticmethod
    def _corrupt_same_size(path):
        payload = path.read_bytes()
        path.write_bytes(bytes([payload[0] ^ 1]) + payload[1:])

    @staticmethod
    def _authoritative_semantics(root):
        try:
            inventory = evaluate_module._load_authoritative_frozen_snapshots(root)
        except ValueError as error:
            return ("error", str(error))
        return (
            "ok",
            tuple(
                (record["status"], record["snapshot_sha256"])
                for record in inventory["ordered_snapshots"]
            ),
            tuple(inventory["game_ids"]),
        )

    def _materialized_authoritative_semantics(self, case):
        budget = evaluate_module.SecureReadBudget(
            max_total_bytes=evaluate_module._MAX_EVALUATOR_CAPTURE_TOTAL_BYTES,
            max_members=evaluate_module._MAX_EVALUATOR_CAPTURE_MEMBERS,
        )
        captured = evaluate_module._capture_frozen_inputs(
            case["kwargs"]["frozen_pregame_root"], budget=budget
        )
        with tempfile.TemporaryDirectory() as directory:
            private_root = evaluate_module._materialize_frozen_inputs(
                captured, Path(directory) / "repository"
            )
            semantics = self._authoritative_semantics(private_root)
        return semantics, budget, captured

    def test_frozen_capture_preserves_both_valid_source_root_ambiguity(self):
        case = self._public_replay_case()
        self._install_local_source_candidates(case)
        expected = self._authoritative_semantics(
            case["kwargs"]["frozen_pregame_root"]
        )

        actual, _budget, _captured = self._materialized_authoritative_semantics(case)

        self.assertEqual(expected[0], "error")
        self.assertIn("ambiguous", expected[1])
        self.assertEqual(actual, expected)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

    def test_frozen_capture_preserves_local_corrupt_repository_valid(self):
        case = self._public_replay_case()
        candidates = self._install_local_source_candidates(case)
        final_local = next(
            local for relative, _repository, local in candidates
            if relative.endswith("final.json")
        )
        self._corrupt_same_size(final_local)
        expected = self._authoritative_semantics(
            case["kwargs"]["frozen_pregame_root"]
        )

        actual, _budget, _captured = self._materialized_authoritative_semantics(case)

        self.assertEqual(expected[0], "ok")
        self.assertEqual(actual, expected)
        with self._legacy_loader_guard() as legacy_loader:
            report = evaluate_repeated_error_replay_roots(**case["kwargs"])
        legacy_loader.assert_not_called()
        self.assertEqual(
            report["baseline_sha256"], case["baseline_manifest"]["sha256"]
        )

    def test_frozen_capture_preserves_repository_corrupt_local_valid(self):
        case = self._public_replay_case()
        candidates = self._install_local_source_candidates(case)
        final_repository = next(
            repository for relative, repository, _local in candidates
            if relative.endswith("final.json")
        )
        self._corrupt_same_size(final_repository)
        expected = self._authoritative_semantics(
            case["kwargs"]["frozen_pregame_root"]
        )

        actual, _budget, _captured = self._materialized_authoritative_semantics(case)

        self.assertEqual(expected[0], "ok")
        self.assertEqual(actual, expected)
        with self._legacy_loader_guard() as legacy_loader:
            report = evaluate_repeated_error_replay_roots(**case["kwargs"])
        legacy_loader.assert_not_called()
        self.assertEqual(
            report["baseline_sha256"], case["baseline_manifest"]["sha256"]
        )

    def test_frozen_capture_preserves_missing_source_candidates(self):
        case = self._public_replay_case()
        candidates = self._source_candidates(case)
        for _relative, repository_path, _local_path in candidates:
            repository_path.unlink()
        candidates[0][1].parent.rmdir()
        expected = self._authoritative_semantics(
            case["kwargs"]["frozen_pregame_root"]
        )

        actual, _budget, _captured = self._materialized_authoritative_semantics(case)

        self.assertEqual(expected[0], "error")
        self.assertIn("unavailable", expected[1])
        self.assertEqual(actual, expected)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

    def test_frozen_capture_deduplicates_identical_repository_candidate_paths(self):
        case = self._public_replay_case()
        manifest_path = self._frozen_manifest(case)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        repeated = deepcopy(
            next(source for source in manifest["sources"] if source["kind"] != "final_snapshot")
        )
        repeated["source_id"] = repeated["source_id"] + "-duplicate"
        manifest["sources"].append(repeated)
        manifest_path.write_bytes(
            (
                json.dumps(manifest, sort_keys=True, separators=(",", ":"))
                + "\n"
            ).encode("utf-8")
        )
        expected = self._authoritative_semantics(
            case["kwargs"]["frozen_pregame_root"]
        )
        reads = []
        real_hook = evaluate_module._integrity_read_hook

        def record(stage, root, relative):
            if stage == "after_read_file" and Path(root) == case["fixture"].repository_root:
                reads.append(relative)
            return real_hook(stage, root, relative)

        with patch.object(evaluate_module, "_integrity_read_hook", side_effect=record):
            actual, _budget, captured = self._materialized_authoritative_semantics(case)

        self.assertEqual(actual, expected)
        self.assertEqual(reads.count(repeated["path"]), 1)
        self.assertEqual(set(captured.source_files), set(reads))

    def test_frozen_capture_accepts_loader_valid_dot_and_slash_aliases(self):
        case = self._public_replay_case()
        manifest_path = self._frozen_manifest(case)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for source in manifest["sources"]:
            parent, name = source["path"].split("/", 1)
            source["path"] = f"./{parent}//./{name}"
        manifest_path.write_bytes(
            (
                json.dumps(manifest, sort_keys=True, separators=(",", ":"))
                + "\n"
            ).encode("utf-8")
        )
        expected = self._authoritative_semantics(
            case["kwargs"]["frozen_pregame_root"]
        )

        actual, _budget, _captured = self._materialized_authoritative_semantics(case)

        self.assertEqual(expected[0], "ok")
        self.assertEqual(actual, expected)

    def test_frozen_capture_canonical_aliases_share_one_read_and_budget_charge(self):
        case = self._public_replay_case()
        manifest_path = self._frozen_manifest(case)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        repeated = deepcopy(
            next(source for source in manifest["sources"] if source["kind"] != "final_snapshot")
        )
        repeated["source_id"] = repeated["source_id"] + "-alias"
        repeated["path"] = "./" + repeated["path"].replace("/", "//./", 1)
        manifest["sources"].append(repeated)
        manifest_path.write_bytes(
            (
                json.dumps(manifest, sort_keys=True, separators=(",", ":"))
                + "\n"
            ).encode("utf-8")
        )
        expected = self._authoritative_semantics(
            case["kwargs"]["frozen_pregame_root"]
        )
        reads = []

        def record(stage, root, relative):
            if stage == "after_read_file" and Path(root) == case["fixture"].repository_root:
                reads.append(relative)

        budget = evaluate_module.SecureReadBudget(
            max_total_bytes=evaluate_module._MAX_EVALUATOR_CAPTURE_TOTAL_BYTES,
            max_members=evaluate_module._MAX_EVALUATOR_CAPTURE_MEMBERS,
        )
        with patch.object(evaluate_module, "_integrity_read_hook", side_effect=record):
            captured = evaluate_module._capture_frozen_inputs(
                case["kwargs"]["frozen_pregame_root"], budget=budget
            )
        with tempfile.TemporaryDirectory() as directory:
            private_root = evaluate_module._materialize_frozen_inputs(
                captured, Path(directory) / "repository"
            )
            actual = self._authoritative_semantics(private_root)
        canonical_sources = {
            Path(source["path"]).as_posix() for source in manifest["sources"]
        }
        source_bytes = sum(
            (case["fixture"].repository_root / path).stat().st_size
            for path in canonical_sources
        )
        traversal_members = sum(len(Path(path).parts) for path in canonical_sources)

        self.assertEqual(actual, expected)
        self.assertEqual(set(reads), canonical_sources)
        self.assertEqual(len(reads), len(canonical_sources))
        self.assertEqual(
            budget.used_bytes,
            captured.snapshot.total_bytes + source_bytes,
        )
        self.assertEqual(
            budget.used_members,
            captured.snapshot.member_count + traversal_members,
        )

    def test_frozen_capture_rejects_unsafe_source_path_aliases(self):
        unsafe = (
            "../sources/final.json",
            "sources/../final.json",
            "/sources/final.json",
            "C:/sources/final.json",
            "C:\\sources\\final.json",
            "sources\\final.json",
            ".",
        )
        for source_path in unsafe:
            with self.subTest(source_path=source_path):
                case = self._public_replay_case()
                manifest_path = self._frozen_manifest(case)
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["sources"][0]["path"] = source_path
                manifest_path.write_bytes(
                    (
                        json.dumps(manifest, sort_keys=True, separators=(",", ":"))
                        + "\n"
                    ).encode("utf-8")
                )

                with self.assertRaisesRegex(ValueError, "path.*invalid|invalid.*path"):
                    evaluate_module._capture_frozen_inputs(
                        case["kwargs"]["frozen_pregame_root"],
                        budget=evaluate_module.SecureReadBudget(
                            max_total_bytes=evaluate_module._MAX_EVALUATOR_CAPTURE_TOTAL_BYTES,
                            max_members=evaluate_module._MAX_EVALUATOR_CAPTURE_MEMBERS,
                        ),
                    )

    def test_frozen_capture_rejects_symlink_and_fifo_source_candidates(self):
        for candidate_kind in ("symlink", "fifo"):
            with self.subTest(candidate_kind=candidate_kind):
                case = self._public_replay_case()
                _relative, repository_path, _local = self._source_candidates(case)[0]
                payload = repository_path.read_bytes()
                repository_path.unlink()
                if candidate_kind == "symlink":
                    target = case["fixture"].root / "source-target.json"
                    target.write_bytes(payload)
                    repository_path.symlink_to(target)
                else:
                    os.mkfifo(repository_path)

                with self.assertRaisesRegex(
                    ValueError, "symlink|regular|safely"
                ):
                    evaluate_repeated_error_replay_roots(**case["kwargs"])

    def test_optional_source_candidates_close_fds_and_obey_run_budget(self):
        case = self._public_replay_case()
        candidates = self._install_local_source_candidates(case)
        repository_bytes = sum(
            repository.stat().st_size for _relative, repository, _local in candidates
        )
        frozen_bytes = sum(
            path.stat().st_size
            for path in case["kwargs"]["frozen_pregame_root"].rglob("*")
            if path.is_file()
        )
        opened = []
        outstanding = {}
        real_open = os.open
        real_close = os.close

        def recording_open(*args, **kwargs):
            descriptor = real_open(*args, **kwargs)
            opened.append(descriptor)
            outstanding[descriptor] = outstanding.get(descriptor, 0) + 1
            return descriptor

        def recording_close(descriptor):
            if outstanding.get(descriptor, 0):
                outstanding[descriptor] -= 1
            return real_close(descriptor)

        with patch.object(
            evaluate_module.os, "open", side_effect=recording_open
        ), patch.object(
            evaluate_module.os, "close", side_effect=recording_close
        ), self.assertRaisesRegex(ValueError, "aggregate.*byte|byte.*budget"):
            evaluate_module._capture_frozen_inputs(
                case["kwargs"]["frozen_pregame_root"],
                budget=evaluate_module.SecureReadBudget(
                    max_total_bytes=frozen_bytes + repository_bytes - 1,
                    max_members=evaluate_module._MAX_EVALUATOR_CAPTURE_MEMBERS,
                ),
            )

        self.assertTrue(opened)
        self.assertEqual(sum(outstanding.values()), 0)

    def test_public_evaluator_captures_frozen_root_once_and_uses_private_copy(self):
        case = self._public_replay_case(include_candidate=True)
        original_frozen = case["kwargs"]["frozen_pregame_root"]
        captured_roots = []
        consumed_frozen_roots = []
        real_read_pinned_tree = evaluate_module.read_pinned_tree
        real_inventory_loader = evaluate_module._load_authoritative_frozen_snapshots
        real_compiler = evaluate_module.compile_repeated_error_replay

        def recording_read_pinned_tree(root, **kwargs):
            captured_roots.append(Path(root))
            return real_read_pinned_tree(root, **kwargs)

        def private_inventory(root):
            root = Path(root)
            self.assertNotEqual(root, original_frozen)
            self.assertTrue(root.is_relative_to(case["fixture"].root) is False)
            consumed_frozen_roots.append(root)
            return real_inventory_loader(root)

        def private_compile(**kwargs):
            root = Path(kwargs["frozen_pregame_root"])
            self.assertNotEqual(root, original_frozen)
            consumed_frozen_roots.append(root)
            return real_compiler(**kwargs)

        with self._legacy_loader_guard() as legacy_loader, patch.object(
            evaluate_module,
            "read_pinned_tree",
            side_effect=recording_read_pinned_tree,
        ), patch.object(
            evaluate_module,
            "_load_authoritative_frozen_snapshots",
            side_effect=private_inventory,
        ), patch.object(
            evaluate_module,
            "compile_repeated_error_replay",
            side_effect=private_compile,
        ):
            report = evaluate_repeated_error_replay_roots(**case["kwargs"])

        legacy_loader.assert_not_called()
        self.assertEqual(captured_roots.count(original_frozen), 1)
        self.assertTrue(consumed_frozen_roots)
        self.assertEqual(len(set(consumed_frozen_roots)), 1)
        self.assertEqual(
            report["baseline_sha256"], case["baseline_manifest"]["sha256"]
        )

    def test_public_evaluator_rejects_oversized_frozen_member(self):
        case = self._public_replay_case()

        with patch.object(
            evaluate_module,
            "_MAX_FROZEN_INPUT_FILE_BYTES",
            16,
            create=True,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "size|limit"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_hardlink_and_nonregular_frozen_member(self):
        for member_kind in ("hardlink", "directory"):
            with self.subTest(member_kind=member_kind):
                case = self._public_replay_case()
                manifest = self._frozen_manifest(case)
                if member_kind == "hardlink":
                    os.link(manifest, case["fixture"].root / "frozen-hardlink")
                else:
                    manifest.unlink()
                    manifest.mkdir()

                with self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
                    ValueError, "frozen|hardlink|regular"
                ):
                    evaluate_repeated_error_replay_roots(**case["kwargs"])

                legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_frozen_fifo_substitution_without_hanging(self):
        case = self._public_replay_case()
        frozen_root = case["kwargs"]["frozen_pregame_root"]
        manifest = self._frozen_manifest(case)
        relative = manifest.relative_to(frozen_root).as_posix()
        attacked = False

        def attack(stage, root, member):
            nonlocal attacked
            if (
                not attacked
                and stage == "after_lstat_file"
                and Path(root) == frozen_root
                and member == relative
            ):
                attacked = True
                manifest.unlink()
                os.mkfifo(manifest)

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|regular|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_same_size_frozen_mutation(self):
        case = self._public_replay_case()
        frozen_root = case["kwargs"]["frozen_pregame_root"]
        manifest = self._frozen_manifest(case)
        relative = manifest.relative_to(frozen_root).as_posix()
        attacked = False

        def attack(stage, root, member):
            nonlocal attacked
            if (
                not attacked
                and stage == "after_read_file"
                and Path(root) == frozen_root
                and member == relative
            ):
                attacked = True
                payload = manifest.read_bytes()
                manifest.write_bytes(bytes([payload[0] ^ 1]) + payload[1:])

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_frozen_member_replacement(self):
        case = self._public_replay_case()
        frozen_root = case["kwargs"]["frozen_pregame_root"]
        manifest = self._frozen_manifest(case)
        relative = manifest.relative_to(frozen_root).as_posix()
        attacked = False

        def attack(stage, root, member):
            nonlocal attacked
            if (
                not attacked
                and stage == "after_read_file"
                and Path(root) == frozen_root
                and member == relative
            ):
                attacked = True
                replacement = case["fixture"].root / "replacement-frozen-manifest"
                replacement.write_bytes(manifest.read_bytes())
                os.replace(replacement, manifest)

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_frozen_root_replacement(self):
        case = self._public_replay_case()
        frozen_root = case["kwargs"]["frozen_pregame_root"]
        attacked = False

        def attack(stage, root, relative):
            nonlocal attacked
            if (
                not attacked
                and stage == "before_final_verify"
                and Path(root) == frozen_root
                and relative == ""
            ):
                attacked = True
                displaced = case["fixture"].root / "displaced-frozen-root"
                frozen_root.rename(displaced)
                shutil.copytree(displaced, frozen_root)

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_frozen_nested_directory_replacement(self):
        case = self._public_replay_case()
        frozen_root = case["kwargs"]["frozen_pregame_root"]
        date_root = next(path for path in frozen_root.iterdir() if path.is_dir())
        replacement = case["fixture"].root / "replacement-frozen-date"
        displaced = case["fixture"].root / "displaced-frozen-date"
        shutil.copytree(date_root, replacement)
        attacked = False

        def attack(stage, root, relative):
            nonlocal attacked
            if (
                not attacked
                and stage == "after_read_file"
                and Path(root) == frozen_root
            ):
                attacked = True
                date_root.rename(displaced)
                replacement.rename(date_root)

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_enforces_run_aggregate_byte_budget(self):
        case = self._public_replay_case()
        frozen_root = case["kwargs"]["frozen_pregame_root"]
        manifest = json.loads(self._frozen_manifest(case).read_text(encoding="utf-8"))
        source_sizes = [
            (case["fixture"].repository_root / source["path"]).stat().st_size
            for source in manifest["sources"]
        ]
        group_sizes = [
            sum(path.stat().st_size for path in frozen_root.rglob("*") if path.is_file()),
            sum(
                path.stat().st_size
                for path in case["baseline_root"].iterdir()
                if path.is_file()
            ),
            case["fixture"].config_path.stat().st_size,
            case["fixture"].fitted_path.stat().st_size,
            *source_sizes,
        ]
        aggregate_limit = max(group_sizes)

        with patch.object(
            evaluate_module,
            "_MAX_EVALUATOR_CAPTURE_TOTAL_BYTES",
            aggregate_limit,
            create=True,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "aggregate.*byte|byte.*budget"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(all(size <= aggregate_limit for size in group_sizes))
        legacy_loader.assert_not_called()

    def test_public_evaluator_enforces_run_aggregate_member_budget(self):
        case = self._public_replay_case()
        frozen_root = case["kwargs"]["frozen_pregame_root"]
        largest_individual_tree = max(
            sum(1 for _entry in frozen_root.rglob("*")),
            sum(1 for _entry in case["baseline_root"].iterdir()),
        )

        with patch.object(
            evaluate_module,
            "_MAX_EVALUATOR_CAPTURE_MEMBERS",
            largest_individual_tree,
            create=True,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "aggregate.*member|member.*budget"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        legacy_loader.assert_not_called()

    def test_public_evaluator_never_uses_legacy_loader_for_published_roots(self):
        case = self._public_replay_case(include_candidate=True)
        captured_roots = []
        real_read_pinned_tree = evaluate_module.read_pinned_tree

        def recording_read_pinned_tree(root, **kwargs):
            captured_roots.append(Path(root))
            return real_read_pinned_tree(root, **kwargs)

        with self._legacy_loader_guard() as legacy_loader, patch.object(
            evaluate_module,
            "read_pinned_tree",
            side_effect=recording_read_pinned_tree,
        ):
            report = evaluate_repeated_error_replay_roots(**case["kwargs"])

        legacy_loader.assert_not_called()
        self.assertEqual(captured_roots.count(case["baseline_root"]), 1)
        self.assertEqual(
            captured_roots.count(case["candidate_roots"]["first_five"]),
            1,
        )
        self.assertEqual(
            report["baseline_sha256"],
            case["baseline_manifest"]["sha256"],
        )
        self.assertEqual(
            report["config_sha256"],
            _sha256(case["fixture"].config_path.read_bytes()),
        )
        self.assertEqual(
            report["evaluation"]["replay_roots"]["first_five"]["variant"],
            "first-five",
        )

    def test_public_evaluator_rejects_oversized_replay_member(self):
        case = self._public_replay_case()

        with patch.object(
            evaluate_module,
            "_MAX_REPLAY_PUBLICATION_FILE_BYTES",
            16,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "size|limit"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_hardlink_and_nonregular_member(self):
        for member_kind in ("hardlink", "directory"):
            with self.subTest(member_kind=member_kind):
                case = self._public_replay_case()
                rows = case["baseline_root"] / "rows.jsonl"
                if member_kind == "hardlink":
                    os.link(rows, case["fixture"].root / "rows-hardlink")
                else:
                    rows.unlink()
                    rows.mkdir()

                with self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
                    ValueError, "hardlink|regular|members"
                ):
                    evaluate_repeated_error_replay_roots(**case["kwargs"])

                legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_fifo_substitution(self):
        case = self._public_replay_case()
        attacked = False

        def attack(stage, root, relative):
            nonlocal attacked
            if (
                not attacked
                and stage == "after_lstat_file"
                and Path(root) == case["baseline_root"]
                and relative == "rows.jsonl"
            ):
                attacked = True
                target = case["baseline_root"] / relative
                target.unlink()
                os.mkfifo(target)

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|regular|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_same_size_in_place_mutation(self):
        case = self._public_replay_case()
        attacked = False

        def attack(stage, root, relative):
            nonlocal attacked
            if (
                not attacked
                and stage == "after_read_file"
                and Path(root) == case["baseline_root"]
                and relative == "manifest.json"
            ):
                attacked = True
                target = case["baseline_root"] / relative
                payload = target.read_bytes()
                target.write_bytes(bytes([payload[0] ^ 1]) + payload[1:])

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_member_replacement(self):
        case = self._public_replay_case(include_candidate=True)
        candidate_root = case["candidate_roots"]["first_five"]
        attacked = False

        def attack(stage, root, relative):
            nonlocal attacked
            if (
                not attacked
                and stage == "after_read_file"
                and Path(root) == candidate_root
                and relative == "rows.jsonl"
            ):
                attacked = True
                target = candidate_root / relative
                replacement = case["fixture"].root / "replacement-rows"
                replacement.write_bytes(target.read_bytes())
                os.replace(replacement, target)

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_expected_member_replacement(self):
        case = self._public_replay_case()
        attacked = False

        def attack(stage, root, relative):
            nonlocal attacked
            expected_root = Path(root)
            if (
                not attacked
                and stage == "after_read_file"
                and expected_root != case["baseline_root"]
                and expected_root.name == "baseline"
                and relative == "rows.jsonl"
            ):
                attacked = True
                target = expected_root / relative
                replacement = case["fixture"].root / "replacement-expected-rows"
                replacement.write_bytes(target.read_bytes())
                os.replace(replacement, target)

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_rejects_root_replacement(self):
        case = self._public_replay_case()
        attacked = False

        def attack(stage, root, relative):
            nonlocal attacked
            if (
                not attacked
                and stage == "before_final_verify"
                and Path(root) == case["baseline_root"]
                and relative == ""
            ):
                attacked = True
                displaced = case["fixture"].root / "displaced-baseline"
                case["baseline_root"].rename(displaced)
                shutil.copytree(displaced, case["baseline_root"])

        with patch.object(
            evaluate_module,
            "_integrity_read_hook",
            side_effect=attack,
        ), self._legacy_loader_guard() as legacy_loader, self.assertRaisesRegex(
            ValueError, "changed|safely"
        ):
            evaluate_repeated_error_replay_roots(**case["kwargs"])

        self.assertTrue(attacked)
        legacy_loader.assert_not_called()

    def test_public_evaluator_closes_descriptors_on_success_and_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                case = self._public_replay_case(include_candidate=True)
                opened = []
                outstanding = {}
                real_open = os.open
                real_close = os.close

                def recording_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    outstanding[descriptor] = outstanding.get(descriptor, 0) + 1
                    return descriptor

                def recording_close(descriptor):
                    if outstanding.get(descriptor, 0):
                        outstanding[descriptor] -= 1
                    return real_close(descriptor)

                def attack(stage, root, relative):
                    if (
                        fail
                        and stage == "after_read_file"
                        and Path(root)
                        == case["kwargs"]["frozen_pregame_root"]
                    ):
                        raise OSError("synthetic replay read failure")

                context = self.assertRaises(ValueError) if fail else _nullcontext()
                with patch.object(
                    evaluate_module,
                    "_integrity_read_hook",
                    side_effect=attack,
                ), self._legacy_loader_guard() as legacy_loader, patch.object(
                    evaluate_module.os,
                    "open",
                    side_effect=recording_open,
                ), patch.object(
                    evaluate_module.os,
                    "close",
                    side_effect=recording_close,
                ), context:
                    evaluate_repeated_error_replay_roots(**case["kwargs"])

                legacy_loader.assert_not_called()
                self.assertTrue(opened)
                self.assertEqual(sum(outstanding.values()), 0)


class SecureOptionalCandidateReadTest(unittest.TestCase):
    def _read(self, root, relative, *, budget=None, hook=None):
        return evaluate_module.read_optional_pinned_regular_file_at(
            root,
            relative,
            maximum=1024,
            max_depth=8,
            label="optional source candidate",
            hook=hook,
            budget=budget,
        )

    def test_rejects_over_depth_existing_and_missing_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            existing = root
            for index in range(9):
                existing /= f"d{index}"
                existing.mkdir()
            (existing / "source.json").write_bytes(b"{}")
            over_depth = "/".join(
                [*(f"d{index}" for index in range(9)), "source.json"]
            )
            missing = "/".join(
                [*(f"m{index}" for index in range(9)), "source.json"]
            )

            for relative in (over_depth, missing):
                with self.subTest(relative=relative), self.assertRaisesRegex(
                    evaluate_module.SecureReadError, "depth"
                ):
                    self._read(root, relative)

    def test_accepts_boundary_depth_and_accounts_for_every_traversed_member(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root
            directories = [f"d{index}" for index in range(8)]
            for name in directories:
                target /= name
                target.mkdir()
            payload = b'{"ok":true}'
            (target / "source.json").write_bytes(payload)
            relative = "/".join([*directories, "source.json"])
            budget = evaluate_module.SecureReadBudget(
                max_total_bytes=len(payload), max_members=9
            )

            result = self._read(root, relative, budget=budget)

            self.assertEqual(result, payload)
            self.assertEqual(budget.used_bytes, len(payload))
            self.assertEqual(budget.used_members, 9)

    def test_many_missing_candidates_exhaust_shared_lookup_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            budget = evaluate_module.SecureReadBudget(
                max_total_bytes=1024, max_members=3
            )

            for index in range(3):
                self.assertIsNone(
                    self._read(root, f"missing-{index}.json", budget=budget)
                )
            with self.assertRaisesRegex(
                evaluate_module.SecureReadError, "aggregate member budget"
            ):
                self._read(root, "missing-3.json", budget=budget)

            self.assertEqual(budget.used_bytes, 0)
            self.assertEqual(budget.used_members, 3)

    def test_closes_descriptors_for_existing_missing_and_budget_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            nested = root / "one" / "two"
            nested.mkdir(parents=True)
            (nested / "source.json").write_bytes(b"{}")
            opened = []
            outstanding = {}
            real_open = os.open
            real_close = os.close

            def recording_open(*args, **kwargs):
                descriptor = real_open(*args, **kwargs)
                opened.append(descriptor)
                outstanding[descriptor] = outstanding.get(descriptor, 0) + 1
                return descriptor

            def recording_close(descriptor):
                if outstanding.get(descriptor, 0):
                    outstanding[descriptor] -= 1
                return real_close(descriptor)

            with patch.object(
                evaluate_module.os, "open", side_effect=recording_open
            ), patch.object(
                evaluate_module.os, "close", side_effect=recording_close
            ):
                self.assertEqual(self._read(root, "one/two/source.json"), b"{}")
                self.assertIsNone(self._read(root, "one/missing.json"))
                with self.assertRaisesRegex(
                    evaluate_module.SecureReadError, "aggregate member budget"
                ):
                    self._read(
                        root,
                        "one/two/source.json",
                        budget=evaluate_module.SecureReadBudget(
                            max_total_bytes=1024, max_members=2
                        ),
                    )

            self.assertTrue(opened)
            self.assertEqual(sum(outstanding.values()), 0)


class EvaluationContractTest(unittest.TestCase):
    def test_standalone_evaluator_input_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.json"
            path.write_bytes(b"x" * 4096)
            with patch.object(
                evaluate_module,
                "_MAX_EVALUATOR_INPUT_BYTES",
                1024,
                create=True,
            ), self.assertRaisesRegex(ValueError, "size|limit"):
                _read_pinned_regular_file(path, "evaluation input")

    def test_standalone_evaluator_input_rejects_hardlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.json"
            path.write_bytes(b"payload")
            os.link(path, Path(tmp) / "second-name.json")

            with self.assertRaisesRegex(ValueError, "regular|hardlink|link"):
                _read_pinned_regular_file(path, "evaluation input")

    def test_standalone_evaluator_input_rejects_symlink_fifo_and_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target.json"
            target.write_bytes(b"payload")
            symlink = root / "symlink.json"
            symlink.symlink_to(target)
            fifo = root / "fifo"
            os.mkfifo(fifo)

            for name, path in (
                ("symlink", symlink),
                ("fifo", fifo),
                ("device", Path("/dev/null")),
            ):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    _read_pinned_regular_file(path, "evaluation input")

    def test_standalone_evaluator_input_rejects_same_size_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.json"
            path.write_bytes(b"original")
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "after_read_file":
                    attacked = True
                    path.write_bytes(b"mutated!")

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(ValueError, "changed"):
                _read_pinned_regular_file(path, "evaluation input")

            self.assertTrue(attacked)

    def test_standalone_evaluator_input_rejects_entry_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.json"
            path.write_bytes(b"original")
            replacement = Path(tmp) / "replacement.json"
            replacement.write_bytes(b"original")
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "after_read_file":
                    attacked = True
                    os.replace(replacement, path)

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(ValueError, "changed"):
                _read_pinned_regular_file(path, "evaluation input")

            self.assertTrue(attacked)

    def test_standalone_evaluator_input_rejects_replacement_before_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.json"
            path.write_bytes(b"original")
            replacement = Path(tmp) / "replacement.json"
            replacement.write_bytes(b"original")
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "after_lstat_file":
                    attacked = True
                    os.replace(replacement, path)

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(ValueError, "changed|opened"):
                _read_pinned_regular_file(path, "evaluation input")

            self.assertTrue(attacked)

    def test_standalone_evaluator_input_does_not_block_on_fifo_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.json"
            path.write_bytes(b"original")
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "after_lstat_file":
                    attacked = True
                    path.unlink()
                    os.mkfifo(path)

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=attack,
            ), self.assertRaises(ValueError):
                _read_pinned_regular_file(path, "evaluation input")

            self.assertTrue(attacked)

    def test_exact_replay_rejects_member_substitution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            actual = root / "actual"
            expected = root / "expected"
            actual.mkdir()
            expected.mkdir()
            for name, payload in (
                ("manifest.json", b"manifest"),
                ("rows.jsonl", b"rows-old"),
            ):
                (actual / name).write_bytes(payload)
                (expected / name).write_bytes(payload)
            replacement = root / "replacement"
            replacement.write_bytes(b"rows-new")
            attacked = False

            def attack(stage, snapshot_root, relative):
                nonlocal attacked
                if (
                    stage == "after_read_file"
                    and Path(snapshot_root) == actual
                    and relative == "rows.jsonl"
                ):
                    attacked = True
                    os.replace(replacement, actual / "rows.jsonl")

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(ValueError, "changed|replay"):
                _require_exact_replay_publication(
                    actual, expected, label="candidate"
                )

            self.assertTrue(attacked)

    def test_exact_replay_rejects_root_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            actual = root / "actual"
            expected = root / "expected"
            replacement = root / "replacement"
            displaced = root / "displaced"
            for directory in (actual, expected, replacement):
                directory.mkdir()
                (directory / "manifest.json").write_bytes(b"manifest")
                (directory / "rows.jsonl").write_bytes(b"rows")
            attacked = False

            def attack(stage, snapshot_root, relative):
                nonlocal attacked
                if stage == "before_final_verify" and Path(snapshot_root) == actual:
                    attacked = True
                    actual.rename(displaced)
                    replacement.rename(actual)

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(ValueError, "changed|replay"):
                _require_exact_replay_publication(
                    actual, expected, label="candidate"
                )

            self.assertTrue(attacked)

    def test_exact_replay_rejects_expected_member_substitution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            actual = root / "actual"
            expected = root / "expected"
            actual.mkdir()
            expected.mkdir()
            for name, payload in (
                ("manifest.json", b"manifest"),
                ("rows.jsonl", b"rows-old"),
            ):
                (actual / name).write_bytes(payload)
                (expected / name).write_bytes(payload)
            replacement = root / "replacement"
            replacement.write_bytes(b"rows-new")
            attacked = False

            def attack(stage, snapshot_root, relative):
                nonlocal attacked
                if (
                    stage == "after_read_file"
                    and Path(snapshot_root) == expected
                    and relative == "rows.jsonl"
                ):
                    attacked = True
                    os.replace(replacement, expected / "rows.jsonl")

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=attack,
            ), self.assertRaisesRegex(ValueError, "changed|replay"):
                _require_exact_replay_publication(
                    actual, expected, label="candidate"
                )

            self.assertTrue(attacked)

    def test_evaluator_rejects_caller_asserted_implementation_revision(self):
        missing = Path("/definitely/missing/repeated-error-evaluation")
        with self.assertRaisesRegex(ValueError, "authoritative|revision"):
            evaluate_repeated_error_replay_roots(
                config=missing,
                fitted=missing,
                baseline_root=missing,
                candidate_roots={
                    "first_five": None,
                    "handoff": None,
                    "run_conversion": None,
                    "combined": None,
                },
                active_artifacts={
                    "first_five": None,
                    "handoff": None,
                    "run_conversion": None,
                },
                frozen_pregame_root=missing,
                official_postgame_root=missing,
                implementation_revision="9" * 40,
                bootstrap_seed=20260714,
                bootstrap_resamples=2000,
                output=missing,
            )

    def test_official_reader_records_nonfinal_publications_and_games_as_exclusions(self):
        base = {
            "schema_version": "kbo-postgame-review.v1",
            "game_date": "2026-09-01",
            "audit_record_status": "FINAL",
            "repeated_error_candidates": [],
            "games": [{
                "game_id": "20260901-AWAY-HOME",
                "home_team": "HOME",
                "away_team": "AWAY",
                "official_status": "FINAL",
                "final_score": {"home": 4, "away": 3},
                "first_five_score": {"home": 2, "away": 1},
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_publication = deepcopy(base)
            missing_publication["game_date"] = "2026-08-30"
            missing_publication["games"][0]["game_id"] = "20260830-AWAY-HOME"
            missing_publication.pop("audit_record_status")
            _write_official_publication(root / "2026-08-30", missing_publication)

            draft_publication = deepcopy(base)
            draft_publication["game_date"] = "2026-08-31"
            draft_publication["games"][0]["game_id"] = "20260831-AWAY-HOME"
            draft_publication["audit_record_status"] = "DRAFT"
            _write_official_publication(root / "2026-08-31", draft_publication)

            mixed = deepcopy(base)
            mixed["games"].extend([
                {
                    "game_id": "20260901-AWAY-HOME-02",
                    "home_team": "HOME",
                    "away_team": "AWAY",
                },
                {
                    "game_id": "20260901-AWAY-HOME-03",
                    "home_team": "HOME",
                    "away_team": "AWAY",
                    "official_status": "POSTPONED",
                },
                {
                    "game_id": "20260901-AWAY-HOME-04",
                    "home_team": "HOME",
                    "away_team": "AWAY",
                    "official_status": "CANCELLED",
                },
            ])
            _write_official_publication(root / "2026-09-01", mixed)

            rows, lineage = _load_official_postgame_rows(root)

        self.assertEqual([row["game_id"] for row in rows], ["20260901-AWAY-HOME"])
        self.assertEqual(lineage["publication_count"], 3)
        self.assertEqual(lineage["game_count"], 1)
        self.assertEqual(lineage["excluded_publication_count"], 2)
        self.assertEqual(lineage["excluded_game_count"], 5)
        self.assertEqual(
            [(row["game_date"], row["reason"]) for row in lineage["excluded_publications"]],
            [
                ("2026-08-30", "publication_status_missing"),
                ("2026-08-31", "publication_status_not_final"),
            ],
        )
        self.assertEqual(
            [(row["game_id"], row["reason"]) for row in lineage["excluded_games"]],
            [
                ("20260901-AWAY-HOME-02", "official_status_missing"),
                ("20260901-AWAY-HOME-03", "official_status_not_final"),
                ("20260901-AWAY-HOME-04", "official_status_not_final"),
            ],
        )

    def test_repeated_error_summary_tags_are_limited_to_audit_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for game_date, game_id in (
                ("2026-08-14", "20260814-HH-SS"),
                ("2026-09-01", "20260901-HH-KT"),
            ):
                directory = root / game_date
                _write_official_publication(
                    directory,
                    {
                        "schema_version": "kbo-postgame-review.v1",
                        "game_date": game_date,
                        "audit_record_status": "FINAL",
                        "repeated_error_candidates": ["first_five_total_direction_instability"],
                        "games": [{
                            "game_id": game_id,
                            "official_status": "FINAL",
                            "final_score": {"home": 4, "away": 3},
                            "first_five_score": {"home": 2, "away": 1},
                        }],
                    },
                )

            rows, _hashes = _load_official_postgame_rows(root)

        by_date = {row["game_date"]: row for row in rows}
        self.assertEqual(by_date["2026-08-14"]["repeated_error_tags"], [])
        self.assertEqual(
            by_date["2026-09-01"]["repeated_error_tags"],
            ["first_five_total_direction_instability"],
        )

    def test_official_reader_rejects_corrupt_publications_and_nested_results(self):
        attacks = {
            "missing checksum": lambda directory: (directory / "SHA256SUMS").unlink(),
            "corrupt checksum": lambda directory: (directory / "summary.json").write_bytes(b"{}"),
            "score unknown": lambda directory: _rewrite_official(
                directory, lambda value: value["games"][0]["final_score"].update({"unknown": 1})
            ),
            "score range": lambda directory: _rewrite_official(
                directory, lambda value: value["games"][0]["first_five_score"].update({"home": -1})
            ),
            "handoff unknown": lambda directory: _rewrite_official(
                directory, lambda value: value["games"][0]["handoff"][0].update({"unknown": True})
            ),
            "game unknown": lambda directory: _rewrite_official(
                directory, lambda value: value["games"][0].update({"unknown": True})
            ),
        }
        payload = {
            "schema_version": "kbo-postgame-review.v1",
            "game_date": "2026-09-01",
            "audit_record_status": "FINAL",
            "repeated_error_candidates": [],
            "games": [{
                "game_id": "20260901-AWAY-HOME",
                "official_status": "FINAL",
                "home_team": "HOME",
                "away_team": "AWAY",
                "final_score": {"home": 4, "away": 3},
                "first_five_score": {"home": 2, "away": 1},
                "handoff": [{
                    "team_id": "HOME",
                    "actual_starter_outs": 14,
                    "actual_bridge_runs": 1,
                }],
            }],
        }
        for name, attack in attacks.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                directory = root / "2026-09-01"
                _write_official_publication(directory, payload)
                attack(directory)
                with self.assertRaises(ValueError):
                    _load_official_postgame_rows(root)

    def test_official_reader_rejects_duplicate_keys_and_nonfinite_numbers(self):
        raw_summaries = {
            "duplicate": b'{"schema_version":"kbo-postgame-review.v1","game_date":"2026-09-01","games":[],"games":[]}',
            "nan": b'{"schema_version":"kbo-postgame-review.v1","game_date":"2026-09-01","games":[{"game_id":"20260901-AWAY-HOME","final_score":{"home":NaN,"away":3}}]}',
        }
        for name, summary in raw_summaries.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp) / "2026-09-01"
                directory.mkdir()
                (directory / "summary.json").write_bytes(summary)
                (directory / "SHA256SUMS").write_text(
                    f"{hashlib.sha256(summary).hexdigest()}  ./summary.json\n",
                    encoding="ascii",
                )
                with self.assertRaises(ValueError):
                    _load_official_postgame_rows(Path(tmp))

    def test_official_reader_rejects_member_replacement_after_read(self):
        payload = {
            "schema_version": "kbo-postgame-review.v1",
            "game_date": "2026-09-01",
            "audit_record_status": "FINAL",
            "games": [],
        }
        replacement = json.dumps(
            {**payload, "audit_record_status": "DRAFT"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "2026-09-01"
            _write_official_publication(directory, payload)
            summary_path = directory / "summary.json"
            attacked = False

            def replace_after_open_file_read(stage, root, relative):
                nonlocal attacked
                if stage == "after_read_file" and relative == "summary.json":
                    attacked = True
                    replacement_path = directory / "replacement.json"
                    replacement_path.write_bytes(replacement)
                    os.replace(replacement_path, summary_path)

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=replace_after_open_file_read,
                create=True,
            ), self.assertRaisesRegex(ValueError, "changed"):
                _read_official_publication(directory)

        self.assertTrue(attacked)

    def test_official_loader_rejects_root_replacement_during_read(self):
        def payload(game_id, home_team, away_team):
            return {
                "schema_version": "kbo-postgame-review.v1",
                "game_date": "2026-09-01",
                "audit_record_status": "FINAL",
                "games": [{
                    "game_id": game_id,
                    "official_status": "FINAL",
                    "home_team": home_team,
                    "away_team": away_team,
                    "final_score": {"home": 4, "away": 3},
                    "first_five_score": {"home": 2, "away": 1},
                    "handoff": [],
                }],
            }

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "postgame"
            replacement = base / "replacement"
            displaced = base / "displaced"
            root.mkdir()
            replacement.mkdir()
            _write_official_publication(
                root / "2026-09-01",
                payload("20260901-AWAY-HOME", "HOME", "AWAY"),
            )
            _write_official_publication(
                replacement / "2026-09-01",
                payload("20260901-NEWAWAY-NEWHOME", "NEWHOME", "NEWAWAY"),
            )
            swapped = False

            def replace_root_after_enumeration(stage, snapshot_root, relative):
                nonlocal swapped
                if stage == "before_final_verify" and Path(snapshot_root) == root:
                    root.rename(displaced)
                    replacement.rename(root)
                    swapped = True

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=replace_root_after_enumeration,
                create=True,
            ), self.assertRaisesRegex(ValueError, "changed"):
                _load_official_postgame_rows(root)

        self.assertTrue(swapped)

    def test_official_loader_rejects_cross_publication_mixed_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "postgame"
            root.mkdir()
            for game_date in ("2026-09-01", "2026-09-02"):
                _write_official_publication(
                    root / game_date,
                    {
                        "schema_version": "kbo-postgame-review.v1",
                        "game_date": game_date,
                        "audit_record_status": "FINAL",
                        "games": [],
                    },
                )
            first_summary = root / "2026-09-01" / "summary.json"
            original = first_summary.read_bytes()
            attacked = False

            def attack(stage, snapshot_root, relative):
                nonlocal attacked
                if (
                    not attacked
                    and stage == "after_read_file"
                    and (
                        (
                            Path(snapshot_root).name == "2026-09-02"
                            and relative == "summary.json"
                        )
                        or relative == "2026-09-02/summary.json"
                    )
                ):
                    attacked = True
                    first_summary.write_bytes(
                        bytes([original[0] ^ 1]) + original[1:]
                    )

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=attack,
            ), self.assertRaisesRegex(ValueError, "changed"):
                _load_official_postgame_rows(root)

            self.assertTrue(attacked)

    def test_official_loader_applies_aggregate_limit_across_publications(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "postgame"
            root.mkdir()
            for game_date in ("2026-09-01", "2026-09-02"):
                _write_official_publication(
                    root / game_date,
                    {
                        "schema_version": "kbo-postgame-review.v1",
                        "game_date": game_date,
                        "audit_record_status": "FINAL",
                        "games": [],
                    },
                )
            one_publication_bytes = sum(
                path.stat().st_size
                for path in (root / "2026-09-01").iterdir()
                if path.is_file()
            )

            with patch.object(
                evaluate_module,
                "_MAX_OFFICIAL_PUBLICATION_TOTAL_BYTES",
                one_publication_bytes + 1,
            ), self.assertRaisesRegex(ValueError, "aggregate"):
                _load_official_postgame_rows(root)

    def test_official_publication_rejects_tree_limits_and_hardlinks(self):
        payload = {
            "schema_version": "kbo-postgame-review.v1",
            "game_date": "2026-09-01",
            "audit_record_status": "FINAL",
            "games": [],
        }
        cases = (
            "depth",
            "members",
            "per_file",
            "aggregate",
            "hardlink",
            "symlink",
            "fifo",
        )
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp) / "2026-09-01"
                _write_official_publication(directory, payload)
                patches = []
                if case == "depth":
                    leaf = directory / "one" / "two" / "three.bin"
                    leaf.parent.mkdir(parents=True)
                    leaf.write_bytes(b"x")
                    _append_official_checksum(directory, "one/two/three.bin", b"x")
                    patches.append(
                        patch.object(
                            evaluate_module,
                            "_MAX_OFFICIAL_PUBLICATION_DEPTH",
                            1,
                            create=True,
                        )
                    )
                elif case == "members":
                    for index in range(3):
                        name = f"extra-{index}.bin"
                        (directory / name).write_bytes(b"x")
                        _append_official_checksum(directory, name, b"x")
                    patches.append(
                        patch.object(
                            evaluate_module,
                            "_MAX_OFFICIAL_PUBLICATION_MEMBERS",
                            3,
                            create=True,
                        )
                    )
                elif case == "per_file":
                    patches.append(
                        patch.object(
                            evaluate_module,
                            "_MAX_OFFICIAL_PUBLICATION_FILE_BYTES",
                            16,
                            create=True,
                        )
                    )
                elif case == "aggregate":
                    patches.append(
                        patch.object(
                            evaluate_module,
                            "_MAX_OFFICIAL_PUBLICATION_TOTAL_BYTES",
                            32,
                            create=True,
                        )
                    )
                elif case == "hardlink":
                    os.link(
                        directory / "summary.json",
                        Path(tmp) / "summary-hardlink.json",
                    )
                elif case == "symlink":
                    outside = Path(tmp) / "outside.bin"
                    outside.write_bytes(b"x")
                    (directory / "linked.bin").symlink_to(outside)
                else:
                    os.mkfifo(directory / "named-pipe")

                with _stacked_patches(patches), self.assertRaises(ValueError):
                    _read_official_publication(directory)

    def test_official_publication_rejects_nested_directory_replacement(self):
        payload = {
            "schema_version": "kbo-postgame-review.v1",
            "game_date": "2026-09-01",
            "audit_record_status": "FINAL",
            "games": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            directory = base / "2026-09-01"
            _write_official_publication(directory, payload)
            nested = directory / "nested"
            nested.mkdir()
            (nested / "evidence.bin").write_bytes(b"evidence")
            _append_official_checksum(
                directory, "nested/evidence.bin", b"evidence"
            )
            replacement = base / "replacement-nested"
            displaced = base / "displaced-nested"
            shutil.copytree(nested, replacement)
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "after_read_file" and relative == "nested/evidence.bin":
                    attacked = True
                    nested.rename(displaced)
                    replacement.rename(nested)

            with patch.object(
                evaluate_module,
                "_integrity_read_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(ValueError, "changed"):
                _read_official_publication(directory)

            self.assertTrue(attacked)

    def test_official_publication_closes_descriptors_on_success_and_failure(self):
        payload = {
            "schema_version": "kbo-postgame-review.v1",
            "game_date": "2026-09-01",
            "audit_record_status": "FINAL",
            "games": [],
        }
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp) / "2026-09-01"
                _write_official_publication(directory, payload)
                opened = []
                closed = []
                real_open = os.open
                real_close = os.close

                def recording_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                def recording_close(descriptor):
                    closed.append(descriptor)
                    return real_close(descriptor)

                def attack(stage, root, relative):
                    if fail and stage == "after_read_file":
                        raise OSError("synthetic read failure")

                context = self.assertRaises(ValueError) if fail else _nullcontext()
                with patch.object(
                    evaluate_module,
                    "_integrity_read_hook",
                    side_effect=attack,
                    create=True,
                ), patch.object(
                    evaluate_module.os, "open", side_effect=recording_open
                ), patch.object(
                    evaluate_module.os, "close", side_effect=recording_close
                ), context:
                    _read_official_publication(directory)

                self.assertTrue(opened)
                self.assertEqual(sorted(opened), sorted(closed))

    def test_evaluation_writer_is_atomic_and_never_clobbers_a_conflict(self):
        first = {"writer": "first"}
        second = {"writer": "second"}
        barrier = Barrier(2)
        original_link = os.link
        link_calls = []

        def synchronized_link(
            source,
            target,
            *,
            src_dir_fd=None,
            dst_dir_fd=None,
            follow_symlinks=True,
        ):
            link_calls.append((src_dir_fd, dst_dir_fd, follow_symlinks))
            barrier.wait(timeout=5)
            return original_link(
                source,
                target,
                src_dir_fd=src_dir_fd,
                dst_dir_fd=dst_dir_fd,
                follow_symlinks=follow_symlinks,
            )

        with tempfile.TemporaryDirectory() as tmp, patch(
            "analysis_tools.model_v2.evaluate.os.link",
            side_effect=synchronized_link,
        ):
            output = Path(tmp) / "acceptance.json"

            def write(report):
                try:
                    _write_immutable_evaluation(output, report)
                    return "written"
                except FileExistsError:
                    return "conflict"

            with ThreadPoolExecutor(max_workers=2) as executor:
                outcomes = list(executor.map(write, (first, second)))

            self.assertEqual(sorted(outcomes), ["conflict", "written"])
            self.assertIn(json.loads(output.read_text()), (first, second))
            self.assertEqual(len(link_calls), 2)
            self.assertTrue(all(source is not None for source, _, _ in link_calls))
            self.assertTrue(all(target is not None for _, target, _ in link_calls))
            self.assertTrue(all(not follow for _, _, follow in link_calls))

    def test_evaluation_writer_rejects_symlinked_parent_components(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            linked_parent = base / "linked-parent"
            linked_parent.symlink_to(outside, target_is_directory=True)

            with self.assertRaises((OSError, ValueError, FileExistsError)):
                _write_immutable_evaluation(
                    linked_parent / "acceptance.json", {"status": "deferred"}
                )

            self.assertFalse((outside / "acceptance.json").exists())

    def test_evaluation_writer_rejects_symlink_destination_even_when_bytes_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target.json"
            output = root / "acceptance.json"
            report = {"status": "deferred"}
            _write_immutable_evaluation(target, report)
            output.symlink_to(target)

            with self.assertRaises((OSError, ValueError, FileExistsError)):
                _write_immutable_evaluation(output, report)

    def test_evaluation_writer_rejects_every_nonregular_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "acceptance.json"
            output.mkdir()

            with self.assertRaises((OSError, ValueError, FileExistsError)):
                _write_immutable_evaluation(output, {"status": "deferred"})

    def test_repeated_error_evaluator_defers_omitted_roots_without_lifecycle_advance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.yaml"
            config.write_bytes(b"version: test\n")
            fitted = root / "fitted.json"
            fitted.write_bytes(b"fitted")
            baseline = root / "baseline"
            baseline.mkdir()
            rows_bytes = b""
            (baseline / "rows.jsonl").write_bytes(rows_bytes)
            manifest = {
                "schema_version": "calibration-replay-manifest.v1",
                "variant": "baseline",
                "active_components": [],
                "created_at": "2026-09-08T00:00:00+09:00",
                "config_sha256": _sha256(config.read_bytes()),
                "fitted_sha256": _sha256(b"fitted"),
                "compiler_commit": "1" * 40,
                "simulator_commit": "2" * 40,
                "model_revision": "2.0",
                "seed": 20260714,
                "artifact_lineage": {
                    "first_five": None,
                    "handoff": None,
                    "run_conversion": None,
                },
                "paired_baseline_sha256": None,
                "snapshot_identity_sha256": _json_hash({"identities": []}),
                "candidate_n": 0,
                "eligible_n": 0,
                "excluded_n": 0,
                "exclusions": [],
                "rows": [],
                "rows_file_sha256": _sha256(rows_bytes),
            }
            manifest["sha256"] = _json_hash(manifest)
            (baseline / "manifest.json").write_text(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            official = root / "postgame"
            official.mkdir()
            frozen_pregame = root / "data" / "pregame"
            frozen_pregame.mkdir(parents=True)
            _write_official_publication(
                official / "2026-09-01",
                {
                    "schema_version": "kbo-postgame-review.v1",
                    "game_date": "2026-09-01",
                    "audit_record_status": "DRAFT",
                    "games": [{"game_id": "20260901-AWAY-HOME"}],
                },
            )
            output = root / "acceptance.json"

            loaded_roots = {
                "first_five": None,
                "handoff": None,
                "run_conversion": None,
                "combined": None,
            }
            with patch(
                "analysis_tools.model_v2.evaluate._independently_recompile_replay_roots",
                return_value=(
                    {"manifest": manifest, "rows": []},
                    loaded_roots,
                    {"config_sha256": _sha256(config.read_bytes())},
                ),
            ):
                report = evaluate_repeated_error_replay_roots(
                    config=config,
                    fitted=fitted,
                    baseline_root=baseline,
                    candidate_roots=loaded_roots,
                    active_artifacts={
                        "first_five": None,
                        "handoff": None,
                        "run_conversion": None,
                    },
                    frozen_pregame_root=frozen_pregame,
                    official_postgame_root=official,
                    implementation_revision=_evaluator_revision(),
                    bootstrap_seed=20260714,
                    bootstrap_resamples=2000,
                    output=output,
                )

            self.assertEqual(
                {name: row["status"] for name, row in report["decisions"].items()},
                {
                    "first_five": "deferred",
                    "handoff": "deferred",
                    "run_conversion": "deferred",
                    "combined": "deferred",
                },
            )
            self.assertEqual(
                set(report["evaluation"]["lifecycle"].values()),
                {"legacy_uncalibrated"},
            )
            official_lineage = report["evaluation"]["official_result_lineage"]
            self.assertEqual(official_lineage["game_count"], 0)
            self.assertEqual(official_lineage["excluded_publication_count"], 1)
            self.assertEqual(official_lineage["excluded_game_count"], 1)
            self.assertEqual(
                official_lineage["excluded_publications"][0]["reason"],
                "publication_status_not_final",
            )
            self.assertEqual(
                json.loads(output.read_text(encoding="utf-8")), report
            )

    @classmethod
    def setUpClass(cls):
        with FIXTURE.open(encoding="utf-8") as handle:
            cls.games = [json.loads(line) for line in handle if line.strip()]

    def test_metrics_have_values_denominators_and_reasons(self):
        report = evaluate_games(self.games)

        metric = report["metrics"]["v2_run_mae"]
        self.assertEqual(set(metric), {"value", "eligible_n", "excluded_n", "reasons"})
        self.assertEqual(metric["eligible_n"], 4)
        self.assertEqual(report["denominators"], {"candidate_n": 3, "scored_n": 2, "excluded_n": 1})
        self.assertIn("missing_pregame", metric["reasons"])
        self.assertIn("baseline_run_mae", report["metrics"])
        self.assertIn("baseline_win_brier", report["metrics"])
        calibration = report["calibration"]["v2_win"]
        self.assertEqual(set(calibration), {"value", "eligible_n", "excluded_n", "reasons"})
        self.assertEqual(calibration["eligible_n"], 2)

    def test_v1_only_enters_metrics_for_fields_it_emitted(self):
        report = evaluate_games(self.games)

        self.assertEqual(report["metrics"]["v1_score_mae"]["eligible_n"], 1)
        self.assertEqual(report["metrics"]["v1_win_brier"]["eligible_n"], 1)
        self.assertEqual(report["metrics"]["v1_uo_brier"]["eligible_n"], 1)
        self.assertEqual(report["metrics"]["v1_score_mae"]["excluded_n"], 2)

    def test_script_grade_market_hit_and_transfer_are_separate(self):
        report = evaluate_games(self.games)

        self.assertEqual(report["script_distribution"], {"A": 1, "C": 1})
        self.assertEqual(report["market_results"]["total"]["hit"], 1)
        self.assertEqual(report["market_results"]["total"]["eligible_n"], 2)
        self.assertIn("correct_total_wrong_source", report["metrics"])
        self.assertIn("first_five_full_game_transfer_mae", report["metrics"])

    def test_v1_first_five_under_stays_in_monitoring_until_thirty_results(self):
        rows = [
            {
                "game_id": f"monitor-{index}",
                "status": "scored",
                "actual": {},
                "v2": {},
                "v1": {"totals": {"first_five": "under"}},
                "market": {"first_five_total_hit": index % 2 == 0},
            }
            for index in range(30)
        ]

        provisional = evaluate_games(rows[:29])["market_results"][
            "v1_first_five_under"
        ]
        ready = evaluate_games(rows)["market_results"][
            "v1_first_five_under"
        ]

        self.assertEqual(provisional["sample_status"], "monitoring")
        self.assertEqual(provisional["minimum_sample_size"], 30)
        self.assertEqual(ready["sample_status"], "review_ready")
        self.assertEqual(ready["eligible_n"], 30)

    def test_direction_aware_first_five_monitor_is_authoritative(self):
        row = {
            "schema_version": "first-five-monitor-row.v1",
            "game_id": "20260714-LG-KT",
            "game_date": "2026-07-14",
            "model": "v2",
            "pregame_artifact_sha256": "sha256:" + "a" * 64,
            "market_line": 4.5,
            "over_probability": 0.6,
            "under_probability": 0.4,
            "push_probability": 0.0,
            "selected_direction": "over",
            "predicted_first_five_total": 5.1,
            "predicted_full_game_total": 8.9,
            "actual_first_five_total": 6,
            "actual_full_game_total": 9,
            "official_result_sha256": "sha256:" + "b" * 64,
        }

        build = {
            "schema_version": "first-five-monitor-build.v1",
            "candidate_n": 2,
            "eligible_n": 1,
            "excluded_n": 1,
            "reasons": {"v1_required_fields_missing": 1},
            "exclusions": [
                {
                    "game_id": row["game_id"],
                    "game_date": row["game_date"],
                    "model": "v1",
                    "reason": "v1_required_fields_missing",
                }
            ],
            "rows": [row],
        }

        report = evaluate_games([], first_five_monitor_rows=build)

        monitor = report["first_five_total_monitor"]
        self.assertEqual(
            monitor["schema_version"], "first_five_total_monitor.v1"
        )
        self.assertEqual(
            monitor["groups"]["v2"]["over"]["hit_rate"]["value"], 1.0
        )
        self.assertEqual(
            monitor["source_build"]["reasons"],
            {"v1_required_fields_missing": 1},
        )
        self.assertEqual(monitor["source_build"]["excluded_n"], 1)
        self.assertIn("v1_first_five_under", report["market_results"])

    def test_fit_and_evaluate_commands_are_registered(self):
        fit_args = build_parser().parse_args([
            "fit",
            "--config", "config/model_v2.yaml",
            "--training-root", "data/training",
            "--training-through-season", "2025",
            "--validation-start", "2026-01-01",
            "--validation-end", "2026-06-18",
            "--output", "data/fitted/v2-initial.json",
        ])
        evaluate_args = build_parser().parse_args([
            "evaluate",
            "--predictions", str(FIXTURE),
            "--postgame", str(FIXTURE),
            "--v1", str(FIXTURE),
            "--enrollment", str(FIXTURE),
            "--output", "reports/model_v2/evaluation.json",
        ])

        self.assertEqual(fit_args.command, "fit")
        self.assertEqual(evaluate_args.command, "evaluate")

        replay_args = build_parser().parse_args([
            "replay-repeated-error-calibration",
            "--variant", "first-five",
            "--config", "config/model_v2.yaml",
            "--fitted", "data/fitted/v2-initial.json",
            "--frozen-pregame-root", "data/pregame",
            "--first-five-artifact", "data/fitted/first-five-calibration-v1.json",
            "--seed", "20260714",
            "--output-root", "/tmp/replay-first-five",
        ])
        acceptance_args = build_parser().parse_args([
            "evaluate-repeated-error-calibration",
            "--config", "config/model_v2.yaml",
            "--fitted", "data/fitted/v2-initial.json",
            "--baseline-root", "/tmp/replay-baseline",
            "--frozen-pregame-root", "data/pregame",
            "--official-postgame-root", "data/postgame",
            "--implementation-revision", "1" * 40,
            "--bootstrap-seed", "20260714",
            "--bootstrap-resamples", "2000",
            "--output", "/tmp/acceptance.json",
        ])

        self.assertEqual(replay_args.variant, "first-five")
        self.assertEqual(acceptance_args.bootstrap_resamples, 2000)

    def test_first_five_acceptance_records_all_metrics_and_exact_floors(self):
        initial = _first_five_acceptance_rows(100)
        replay = _first_five_acceptance_rows(50, replay=True)

        result = evaluate_first_five_acceptance(
            initial,
            replay,
            seed=20260714,
            resamples=2000,
        )

        self.assertEqual(result["status"], "passed")
        initial_result = result["phases"]["initial_validation"]
        self.assertEqual(initial_result["denominators"]["score_rows"], 100)
        self.assertEqual(initial_result["denominators"]["market_rows"], 60)
        self.assertEqual(
            [block["row_count"] for block in initial_result["blocks"]],
            [34, 33, 33],
        )
        self.assertEqual(set(initial_result["metrics"]), {
            "signed_bias",
            "block_signed_bias",
            "scoring_share_error",
            "first_five_mae_delta",
            "first_five_brier_delta",
            "full_game_total_mae_delta",
            "five_bin_ece",
            "selection_share",
        })
        self.assertLessEqual(initial_result["metrics"]["five_bin_ece"]["candidate"], 0.08)
        self.assertEqual(
            initial_result["metrics"]["first_five_mae_delta"]["interval"]["resamples"],
            2000,
        )
        self.assertEqual(
            result["diagnostic_slices"]["repeated_error"]["initial_validation"]["row_count"],
            3,
        )
        block_metrics = {
            "signed_bias",
            "scoring_share_error",
            "first_five_mae_delta",
            "first_five_brier_delta",
            "full_game_total_mae_delta",
            "five_bin_ece",
            "selection_share",
        }
        for block in initial_result["blocks"]:
            self.assertEqual(
                set(block["denominators"]),
                {"score_rows", "market_rows"},
            )
            self.assertEqual(set(block["metrics"]), block_metrics)

    def test_first_five_missing_floor_defers_but_hindsight_lineage_fails(self):
        short = _first_five_acceptance_rows(99)
        failing_replay = _first_five_acceptance_rows(50, replay=True)
        for row in failing_replay:
            row["candidate_first_five_total"] = row["baseline_first_five_total"]
        deferred = evaluate_first_five_acceptance(
            short,
            failing_replay,
            seed=20260714,
            resamples=2000,
        )
        self.assertEqual(deferred["status"], "deferred")

        source = short[0]["feature_lineage"]["families"]["starter"]["sources"][0]
        source["source_kind"] = "official_postgame"
        source["evidence_class"] = "hindsight_only"
        authoritative = short[0]["authoritative_source_references"]
        next(row for row in authoritative if row["source_id"] == source["source_id"])[
            "source_kind"
        ] = "official_postgame"
        short[0]["feature_lineage"]["sha256"] = _json_hash({
            key: value
            for key, value in short[0]["feature_lineage"].items()
            if key != "sha256"
        })
        failed = evaluate_first_five_acceptance(
            short,
            [],
            seed=20260714,
            resamples=2000,
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["gates"]["pregame_feature_lineage"]["passed"])
        self.assertTrue(failed["gates"]["pregame_feature_lineage"]["hindsight_fields"])

    def test_hindsight_lineage_covers_every_input_family_with_opaque_ids(self):
        families = (
            "starter", "offense", "bullpen", "handoff", "context", "market"
        )
        for family in families:
            with self.subTest(family=family):
                initial = _first_five_acceptance_rows(100)
                replay = _first_five_acceptance_rows(50, replay=True)
                lineage = deepcopy(initial[0]["feature_lineage"])
                lineage["families"][family]["sources"][0]["source_kind"] = (
                    "official_postgame"
                )
                lineage["families"][family]["sources"][0][
                    "evidence_class"
                ] = "hindsight_only"
                lineage["sha256"] = _json_hash({
                    key: value for key, value in lineage.items()
                    if key != "sha256"
                })
                initial[0]["feature_lineage"] = lineage
                source = lineage["families"][family]["sources"][0]
                authoritative = initial[0]["authoritative_source_references"]
                next(
                    row for row in authoritative
                    if row["source_id"] == source["source_id"]
                )["source_kind"] = "official_postgame"

                result = evaluate_first_five_acceptance(
                    initial,
                    replay,
                    seed=20260714,
                    resamples=2000,
                )
                self.assertEqual(result["status"], "failed")
                gate = result["gates"]["pregame_feature_lineage"]
                self.assertFalse(gate["passed"])
                self.assertTrue(
                    any(field.startswith(f"{family}.") for field in gate["hindsight_fields"])
                )

    def test_handoff_acceptance_enforces_early_exit_tail_and_late_draw_identity(self):
        initial = _handoff_acceptance_rows(40)
        replay = _handoff_acceptance_rows(20, replay=True)

        result = evaluate_handoff_acceptance(
            initial,
            replay,
            seed=20260714,
            resamples=2000,
        )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(
            result["phases"]["initial_validation"]["denominators"],
            {
                "candidate_rows": 40,
                "early_exit_games": 40,
                "early_exit_rows": 40,
                "represented_teams": 5,
            },
        )
        population = result["phases"]["initial_validation"][
            "population_identities"
        ]
        self.assertEqual(len(population["candidate_rows"]), 40)
        self.assertEqual(population["early_exit_rows"], population["candidate_rows"])
        self.assertEqual(population["excluded_rows"], [])
        self.assertAlmostEqual(
            result["phases"]["initial_validation"]["metrics"]["q90_coverage"],
            0.9,
        )
        self.assertLess(
            result["phases"]["initial_validation"]["metrics"]["q90_pinball"]["candidate"],
            result["phases"]["initial_validation"]["metrics"]["q90_pinball"]["baseline"],
        )

        initial[0]["candidate_late_draws_sha256"] = "sha256:" + "c" * 64
        failed = evaluate_handoff_acceptance(
            initial,
            replay,
            seed=20260714,
            resamples=2000,
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["gates"]["late_draw_byte_identity"]["passed"])

    def test_conversion_acceptance_uses_complete_baseline_selective_risk(self):
        initial = _conversion_acceptance_rows(60)
        replay = _conversion_acceptance_rows(30, replay=True)

        result = evaluate_conversion_acceptance(
            initial,
            replay,
            seed=20260714,
            resamples=2000,
        )

        self.assertEqual(result["status"], "passed")
        phase = result["phases"]["initial_validation"]
        self.assertEqual(phase["denominators"]["complete_active_baseline"], 60)
        self.assertEqual(phase["denominators"]["retained"], 36)
        self.assertEqual(phase["denominators"]["rejected"], 24)
        population = phase["population_identities"]
        self.assertEqual(len(population["candidate_products"]), 60)
        self.assertEqual(len(population["active_non_push"]), 60)
        self.assertEqual(len(population["retained"]), 36)
        self.assertEqual(len(population["rejected"]), 24)
        self.assertEqual(phase["metrics"]["retention"], 0.6)
        self.assertLess(
            phase["metrics"]["retained_brier"],
            phase["metrics"]["complete_baseline_brier"],
        )
        self.assertGreater(
            phase["metrics"]["rejected_brier"],
            phase["metrics"]["retained_brier"],
        )
        self.assertLessEqual(
            phase["metrics"]["selective_brier_delta"]["interval"]["upper"],
            0.01,
        )

        initial[0]["candidate_selected_probability"] = 0.89
        failed = evaluate_conversion_acceptance(
            initial,
            replay,
            seed=20260714,
            resamples=2000,
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["gates"]["raw_probability_byte_identity"]["passed"])

    def test_conversion_floor_is_active_non_push_and_raw_mapping_is_immutable(self):
        initial = _conversion_acceptance_rows(60)
        replay = _conversion_acceptance_rows(30, replay=True)
        initial[-1]["baseline_priority_eligible"] = False

        result = evaluate_conversion_acceptance(
            initial,
            replay,
            seed=20260714,
            resamples=2000,
        )

        self.assertEqual(result["status"], "passed")
        phase = result["phases"]["initial_validation"]
        self.assertEqual(phase["denominators"]["active_non_push"], 60)
        self.assertEqual(phase["denominators"]["complete_active_baseline"], 59)
        self.assertEqual(
            result["gates"]["raw_probability_byte_identity"]["compared_rows"],
            90,
        )
        self.assertEqual(
            result["gates"]["per_product_brier_byte_identity"]["compared_rows"],
            90,
        )

        initial[-1]["candidate_raw_probabilities"]["other"] = 0.2
        replay[-1]["candidate_selected_probability"] = 0.09
        failed = evaluate_conversion_acceptance(
            initial,
            replay,
            seed=20260714,
            resamples=2000,
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(
            failed["gates"]["raw_probability_byte_identity"]["passed"]
        )
        self.assertFalse(
            failed["gates"]["per_product_brier_byte_identity"]["passed"]
        )

    def test_conversion_rejects_nonboolean_retention_and_incomplete_partition(self):
        initial = _conversion_acceptance_rows(62)
        replay = _conversion_acceptance_rows(32, replay=True)
        initial[-1]["candidate_retained"] = None
        replay[-1]["candidate_retained"] = "retained"

        result = evaluate_conversion_acceptance(
            initial,
            replay,
            seed=20260714,
            resamples=2000,
        )

        self.assertEqual(result["status"], "failed")
        for phase in result["phases"].values():
            denominator = phase["denominators"]
            self.assertEqual(
                denominator["retained"] + denominator["rejected"],
                denominator["complete_active_baseline"],
            )
            self.assertIs(
                phase["gates"]["retention_partition"]["passed"],
                False,
            )

    def test_selective_brier_records_exactly_2000_effective_draws(self):
        rows = _conversion_acceptance_rows(4)
        complete = rows
        retained = rows[:1]

        result = _selective_brier_interval(
            complete,
            retained,
            seed=20260714,
            resamples=2000,
        )

        self.assertEqual(result["interval"]["resamples"], 2000)
        self.assertEqual(result["interval"]["effective_resamples"], 2000)

    def test_selective_brier_matches_ordinary_game_bootstrap_reference(self):
        complete = []
        for game_id, probabilities in {
            "game-a": (0.9, 0.6),
            "game-b": (0.2,),
            "game-c": (0.7, 0.4),
        }.items():
            for index, probability in enumerate(probabilities):
                complete.append({
                    "game_id": game_id,
                    "product_id": f"{game_id}-{index}",
                    "baseline_selected_probability": probability,
                    "candidate_selected_probability": probability,
                    "selected_outcome": 1 if index == 0 else 0,
                })
        retained = [complete[0], complete[1]]
        seed = 20260714
        target = 2000

        baseline_by_game = {}
        retained_by_game = {}
        for row in complete:
            error = (
                row["baseline_selected_probability"] - row["selected_outcome"]
            ) ** 2
            baseline_by_game.setdefault(row["game_id"], []).append(error)
        for row in retained:
            error = (
                row["candidate_selected_probability"] - row["selected_outcome"]
            ) ** 2
            retained_by_game.setdefault(row["game_id"], []).append(error)
        game_ids = sorted(baseline_by_game)
        rng = random.Random(seed)
        reference = []
        attempts = 0
        while len(reference) < target:
            attempts += 1
            sampled = [rng.choice(game_ids) for _ in game_ids]
            retained_values = [
                value
                for game_id in sampled
                for value in retained_by_game.get(game_id, ())
            ]
            if not retained_values:
                continue
            baseline_values = [
                value
                for game_id in sampled
                for value in baseline_by_game[game_id]
            ]
            reference.append(
                sum(retained_values) / len(retained_values)
                - sum(baseline_values) / len(baseline_values)
            )
        reference.sort()

        def percentile(values, probability):
            position = (len(values) - 1) * probability
            lower = int(position)
            upper = min(lower + 1, len(values) - 1)
            fraction = position - lower
            return values[lower] * (1.0 - fraction) + values[upper] * fraction

        interval = _selective_brier_interval(
            complete, retained, seed=seed, resamples=target
        )["interval"]

        self.assertEqual(
            interval["sampling_design"],
            "paired_game_cluster_discard_empty_retained",
        )
        self.assertEqual(interval["attempted_resamples"], attempts)
        self.assertEqual(
            interval["discarded_empty_retained"], attempts - target
        )
        self.assertEqual(interval["effective_resamples"], target)
        self.assertEqual(interval["lower"], percentile(reference, 0.025))
        self.assertEqual(interval["upper"], percentile(reference, 0.975))

    def test_evaluate_command_writes_denominator_aware_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "evaluation.json"
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = main([
                    "evaluate",
                    "--predictions", str(FIXTURE),
                    "--postgame", str(FIXTURE),
                    "--v1", str(FIXTURE),
                    "--enrollment", str(FIXTURE),
                    "--output", str(output),
                ])

            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["denominators"]["candidate_n"], 3)

    def test_evaluate_command_accepts_full_first_five_build_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "evaluation.json"
            build_path = root / "first-five-build.json"
            build_path.write_text(
                json.dumps(_first_five_build()), encoding="utf-8"
            )
            with redirect_stdout(StringIO()):
                code = main(
                    [
                        "evaluate",
                        "--predictions",
                        str(FIXTURE),
                        "--postgame",
                        str(FIXTURE),
                        "--v1",
                        str(FIXTURE),
                        "--enrollment",
                        str(FIXTURE),
                        "--first-five-monitor-build",
                        str(build_path),
                        "--output",
                        str(output),
                    ]
                )

            self.assertEqual(code, 0)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(
                report["first_five_total_monitor"]["source_build"]["reasons"],
                {"v1_required_fields_missing": 1},
            )

    def test_fit_reads_published_training_dataset_and_records_validation_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            dataset = build_training_rows(
                load_normalized_history(HISTORY), regular_season_only=True
            )
            write_training_dataset(dataset, root, builder_commit="a" * 40)
            fitted = Path(tmp) / "v2-initial.json"

            stdout = StringIO()
            with redirect_stdout(stdout):
                code = main([
                    "fit",
                    "--config", "config/model_v2.yaml",
                    "--training-root", str(root),
                    "--training-through-season", "2025",
                    "--validation-start", "2026-06-20",
                    "--validation-end", "2026-06-20",
                    "--output", str(fitted),
                ])

            self.assertEqual(code, 0)
            payload = json.loads(fitted.read_text(encoding="utf-8"))
            provenance = payload["metrics"]["provenance"]
            self.assertEqual(provenance["validation_date_range"], {
                "start": "2026-06-20",
                "end": "2026-06-20",
            })
            self.assertGreater(provenance["validation_row_count"], 0)

    def test_fit_rejects_overlapping_training_and_validation_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            dataset = build_training_rows(
                load_normalized_history(HISTORY), regular_season_only=True
            )
            write_training_dataset(dataset, root, builder_commit="a" * 40)
            fitted = Path(tmp) / "v2-initial.json"

            stderr = StringIO()
            with redirect_stderr(stderr):
                code = main([
                    "fit",
                    "--config", "config/model_v2.yaml",
                    "--training-root", str(root),
                    "--training-through-season", "2025",
                    "--validation-start", "2025-05-17",
                    "--validation-end", "2025-05-17",
                    "--output", str(fitted),
                ])

            self.assertEqual(code, 2)
            self.assertIn("validation window must start after training window", stderr.getvalue())
            self.assertFalse(fitted.exists())


if __name__ == "__main__":
    unittest.main()
