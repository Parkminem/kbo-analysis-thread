import json
import hashlib
import os
from pathlib import Path
import random
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from analysis_tools.model_v2.cli import build_parser, main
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


class EvaluationContractTest(unittest.TestCase):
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

    def test_official_reader_returns_the_same_bytes_it_checksum_verified(self):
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
            expected = summary_path.read_bytes()
            summary_metadata = os.stat(summary_path, follow_symlinks=False)
            original_read = os.read
            attacked = False

            def replace_after_open_file_read(file_descriptor, size):
                nonlocal attacked
                value = original_read(file_descriptor, size)
                opened = os.fstat(file_descriptor)
                if (
                    value
                    and not attacked
                    and (opened.st_dev, opened.st_ino)
                    == (summary_metadata.st_dev, summary_metadata.st_ino)
                ):
                    attacked = True
                    replacement_path = directory / "replacement.json"
                    replacement_path.write_bytes(replacement)
                    os.replace(replacement_path, summary_path)
                return value

            with patch(
                "analysis_tools.model_v2.evaluate.os.read",
                side_effect=replace_after_open_file_read,
            ):
                actual, _checksum = _read_official_publication(directory)

        self.assertTrue(attacked)
        self.assertEqual(actual, expected)

    def test_official_loader_keeps_the_original_root_pinned_during_replacement(self):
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
            original_listdir = os.listdir
            original_identity = (
                os.stat(root, follow_symlinks=False).st_dev,
                os.stat(root, follow_symlinks=False).st_ino,
            )
            swapped = False

            def replace_root_after_enumeration(directory_fd):
                nonlocal swapped
                names = original_listdir(directory_fd)
                opened = os.fstat(directory_fd)
                if not swapped and (opened.st_dev, opened.st_ino) == original_identity:
                    root.rename(displaced)
                    replacement.rename(root)
                    swapped = True
                return names

            with patch(
                "analysis_tools.model_v2.evaluate.os.listdir",
                side_effect=replace_root_after_enumeration,
            ):
                rows, lineage = _load_official_postgame_rows(root)

        self.assertTrue(swapped)
        self.assertEqual([row["game_id"] for row in rows], ["20260901-AWAY-HOME"])
        self.assertEqual(lineage["game_count"], 1)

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
