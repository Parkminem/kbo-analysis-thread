from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from argparse import Namespace
from contextlib import redirect_stdout
from datetime import datetime
import hashlib
import inspect
from io import StringIO
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from analysis_tools.model_v2 import live_pipeline
from analysis_tools.model_v2 import report as report_module
from analysis_tools.model_v2.cli import _project_slate
from analysis_tools.model_v2.live_pipeline import (
    _canonical_bytes,
    _write_immutable,
    project_live_slate,
)
from analysis_tools.model_v2.identities import IdentityError
from analysis_tools.model_v2.live_input import LiveInputError
from analysis_tools.model_v2.live_priors import LivePriorError
from analysis_tools.model_v2.market import canonical_json_hash as threshold_hash
from analysis_tools.model_v2.live_report import (
    render_live_game_report,
    render_live_slate_report,
    write_live_reports,
)
from analysis_tools.model_v2.v1_shadow import ShadowValidationError
from tests.model_v2.live_test_support import (
    bundle as baseball_evidence,
    fitted_artifact,
    game,
)


def _json_bytes(value):
    return (
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            default=lambda item: item.isoformat()
            if isinstance(item, datetime)
            else TypeError(type(item).__name__),
        ).encode("utf-8")
        + b"\n"
    )


def _sha256(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _cycle_window(traffic, damage, plate_appearances):
    return {
        "traffic": {"rate": traffic, "opportunities": plate_appearances},
        "damage": {"rate": damage, "opportunities": plate_appearances},
    }


def _short_window_cycle(
    team_id,
    *,
    confirm_30day=True,
    confirm_opponent=True,
):
    return {
        "team_id": team_id,
        "overall": {
            "season": _cycle_window(0.350, 0.420, 900),
            "windows": {
                "30day": _cycle_window(
                    0.320 if confirm_30day else 0.370,
                    0.390 if confirm_30day else 0.450,
                    120,
                ),
                "7day": _cycle_window(0.290, 0.350, 48),
                "3day": _cycle_window(0.270, 0.330, 24),
            },
        },
        "opposing_hand": {
            "season": _cycle_window(0.340, 0.410, 420),
            "windows": {
                "30day": _cycle_window(
                    0.300 if confirm_opponent else 0.360,
                    0.370 if confirm_opponent else 0.430,
                    38,
                ),
            },
        },
    }


def _named_contracts(value, fragment, path="$"):
    found = {}
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}"
            if fragment in key:
                found[child] = deepcopy(item)
            found.update(_named_contracts(item, fragment, child))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.update(
                _named_contracts(item, fragment, f"{path}[{index}]")
            )
    return found


def _install_short_window_source_cycles(fixture):
    for source in fixture.manifest["sources"]:
        if source["kind"] != "baseball_evidence":
            continue
        path = fixture.repository_root / source["path"]
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["away"]["batting_cycle"] = _short_window_cycle("AWAY")
        encoded = _json_bytes(payload)
        path.write_bytes(encoded)
        source["sha256"] = _sha256(encoded)
    fixture.write_manifest()


def _seal_payload(value):
    payload = deepcopy(value)
    payload.pop("sha256", None)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    value["sha256"] = _sha256(encoded)
    return value


def _first_five_artifact():
    return _seal_payload(
        {
            "schema_version": "first-five-calibration.v1",
            "created_at": "2026-07-20T12:00:00+09:00",
            "training_start": "2024-03-01",
            "training_end": "2025-12-31",
            "source_sha256": ["sha256:" + "1" * 64],
            "eligible_games": 100,
            "global_first_five_share": 0.52,
            "bootstrap_standard_error": 0.01,
            "calibration_confidence": 0.90,
            "minimum_calibration_confidence": 0.60,
            "park_adjustments": {},
            "starter_entry_band_adjustments": {},
            "shrinkage_strength": 8.0,
            "share_min": 0.40,
            "share_max": 0.65,
            "implementation_revision": "a" * 40,
        }
    )


def _handoff_artifact():
    parameters = {
        "residual_mean_delta_runs": 0.10,
        "residual_sigma_delta": 0.05,
        "residual_upper_tail_probability": 0.10,
        "residual_cluster_increment_runs": 0.20,
    }
    return _seal_payload(
        {
            "schema_version": "bullpen-handoff-residual.v1",
            "created_at": "2026-07-20T12:00:00+09:00",
            "training_start": "2024-03-01",
            "training_end": "2025-12-31",
            "source_sha256": ["sha256:" + "2" * 64],
            "eligible_rows": 24,
            "forward_fold_count": 3,
            "target_definition": (
                "official_bridge_runs_minus_existing_bridge_mean_same_exposure"
            ),
            "training_residual_mean_runs": 0.10,
            "parameter_scale": "per_unit_handoff_exposure",
            "feature_names": [],
            "shrinkage_strength": 8.0,
            "tail_quantile": 0.80,
            **parameters,
            "fitted_bounds": {
                "residual_mean_delta_runs": {"lower": -0.5, "upper": 0.5},
                "residual_sigma_delta": {"lower": 0.0, "upper": 0.10},
                "residual_upper_tail_probability": {
                    "lower": 0.0,
                    "upper": 0.2,
                },
                "residual_cluster_increment_runs": {
                    "lower": 0.0,
                    "upper": 0.5,
                },
            },
            "implementation_revision": "b" * 40,
            "seed": 20260714,
        }
    )


class _SlateFixture:
    def __init__(
        self,
        *,
        invalid_game=False,
        all_invalid=False,
        second_game=False,
        total=8.5,
        odds=None,
        with_thresholds=True,
        mode="prospective",
        with_shadow_start=False,
        with_v1_root=False,
        synthetic_evidence=False,
        nested_synthetic_marker_only=False,
        visual_nested_synthetic_marker_only=False,
    ):
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name).resolve()
        self.repository_root = self.root / "repository"
        self.repository_root.mkdir()
        self.output_root = self.root / "outputs"
        self.output_root.mkdir()
        self.report_root = self.root / "reports"
        self.report_root.mkdir()
        self.mode = mode
        self.thresholds = (
            {
                "full_game_total": total,
                "moneyline": deepcopy(odds or {"away": 1.95, "home": 1.85}),
            }
            if with_thresholds
            else None
        )

        artifact = fitted_artifact()
        self.fitted_path = self.repository_root / "fitted.json"
        fitted_bytes = _json_bytes(artifact)
        self.fitted_path.write_bytes(fitted_bytes)
        config_source = Path(__file__).resolve().parents[2] / "config" / "model_v2.yaml"
        self.config_path = self.repository_root / "model_v2.yaml"
        self.config_path.write_bytes(config_source.read_bytes())

        games = [game(unknown_hitter=all_invalid, total=total, odds=odds)]
        if invalid_game:
            bad = game(unknown_hitter=True, total=total, odds=odds)
            bad["game_id"] = "20260721-AWAY-HOME-02"
            games.append(bad)
        elif second_game:
            other = game(total=total, odds=odds)
            other["game_id"] = "20260721-AWAY-HOME-02"
            games.append(other)

        source_rows = []
        source_bytes = {}
        final_games = []
        captured_at = "2026-07-21T17:15:00+09:00"
        for index, snapshot in enumerate(games, 1):
            evidence = baseball_evidence()
            evidence_id = f"evidence-{index:02d}"
            market_id = f"market-{index:02d}"
            snapshot = deepcopy(snapshot)
            snapshot["away_starter"] = deepcopy(evidence["away"]["starter"]["identity"])
            snapshot["home_starter"] = deepcopy(evidence["home"]["starter"]["identity"])
            snapshot["referenced_source_ids"] = [evidence_id]

            evidence_payload = {
                "schema_version": "baseball-evidence.v1",
                "game_id": snapshot["game_id"],
                "away_team_id": snapshot["away_team_id"],
                "home_team_id": snapshot["home_team_id"],
                "away": deepcopy(evidence["away"]),
                "home": deepcopy(evidence["home"]),
            }
            if synthetic_evidence:
                evidence_payload.update(
                    {
                        "data_classification": "synthetic-minimum-v1",
                        "fixture_profile_contract": {
                            "name": "synthetic-minimum-v1",
                            "historical_player_rates": False,
                        },
                        "provenance": {
                            "data_classification": "synthetic-minimum-v1",
                            "original_source_hashes": {
                                "final_snapshot": "sha256:" + "1" * 64,
                                "visual_response": "sha256:" + "2" * 64,
                            },
                        },
                    }
                )
            if nested_synthetic_marker_only:
                evidence_payload["away"]["hitters"]["players"][0][
                    "fixture_profile"
                ] = "synthetic-minimum-v1"
            if visual_nested_synthetic_marker_only:
                visual_id = f"visual-{index:02d}"
                snapshot["referenced_source_ids"].append(visual_id)
                visual_payload = {
                    "schema_version": "visual-response.v1",
                    "game_id": snapshot["game_id"],
                    "away_team_id": snapshot["away_team_id"],
                    "home_team_id": snapshot["home_team_id"],
                    "away": evidence_payload["away"].pop("visual"),
                    "home": evidence_payload["home"].pop("visual"),
                }
                visual_payload["away"]["players"][0][
                    "fixture_profile"
                ] = "synthetic-minimum-v1"
                visual_path = f"sources/{visual_id}.json"
                source_bytes[visual_path] = _json_bytes(visual_payload)
                source_rows.append(
                    self._source_row(
                        visual_id,
                        "visual_response",
                        visual_path,
                        source_bytes[visual_path],
                        captured_at,
                        snapshot["game_id"],
                    )
                )

            evidence_path = f"sources/{evidence_id}.json"
            source_bytes[evidence_path] = _json_bytes(evidence_payload)
            source_rows.append(
                self._source_row(
                    evidence_id,
                    "baseball_evidence",
                    evidence_path,
                    source_bytes[evidence_path],
                    captured_at,
                    snapshot["game_id"],
                )
            )

            if with_thresholds:
                snapshot["referenced_source_ids"].append(market_id)
                market_payload = {
                    "schema_version": "market-thresholds.v1",
                    "game_id": snapshot["game_id"],
                    "thresholds": deepcopy(self.thresholds),
                }
                market_path = f"sources/{market_id}.json"
                source_bytes[market_path] = _json_bytes(market_payload)
                source_rows.append(
                    self._source_row(
                        market_id,
                        "market_thresholds",
                        market_path,
                        source_bytes[market_path],
                        captured_at,
                        snapshot["game_id"],
                    )
                )
            final_games.append(snapshot)

        final_payload = {
            "schema_version": "kbo-pregame-snapshot.v1",
            "games": final_games,
        }
        final_path = "sources/final.json"
        source_bytes[final_path] = _json_bytes(final_payload)
        source_rows.insert(
            0,
            self._source_row(
                "final",
                "final_snapshot",
                final_path,
                source_bytes[final_path],
                "2026-07-21T17:30:00+09:00",
                None,
            ),
        )
        for relative, encoded in source_bytes.items():
            target = self.repository_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)

        self.manifest_path = self.repository_root / "live-source-manifest.json"
        self.manifest = {
            "schema_version": "live-source-manifest.v1",
            "game_date": "2026-07-21",
            "generated_at": "2026-07-21T17:30:00+09:00",
            "phase": "FINAL",
            "final_snapshot_source_id": "final",
            "fitted_contract": {
                "feature_schema_hash": artifact["feature_schema_hash"],
                "parameter_hash": artifact["parameter_hash"],
                "fitted_artifact_hash": _sha256(fitted_bytes),
            },
            "sources": source_rows,
        }
        self.write_manifest()

        self.v1_root = None
        self.shadow_start_path = None
        if with_v1_root or with_shadow_start:
            self.v1_root = self.root / "v1"
            self.v1_root.mkdir()
        if with_shadow_start:
            shadow_root = self.root / "shadow"
            shadow_root.mkdir()
            self.shadow_start_path = shadow_root / "shadow-start.json"
            self.shadow_start_path.write_bytes(
                _json_bytes(
                    {
                        "schema_version": "shadow-start.v1",
                        "shadow_start": "2026-07-21T00:00:00+09:00",
                        "created_at": "2026-07-20T23:59:00+09:00",
                        "implementation_commit": "a" * 40,
                        "config_hash": _sha256(self.config_path.read_bytes()),
                        "feature_schema_hash": artifact["feature_schema_hash"],
                        "fitted_artifact_revision": _sha256(fitted_bytes),
                        "parameter_hash": artifact["parameter_hash"],
                        "v1_freeze_hash": "sha256:" + "c" * 64,
                        "artifact_store_revision": "sha256:" + "d" * 64,
                    }
                )
            )

    @staticmethod
    def _source_row(source_id, kind, path, encoded, captured_at, game_id):
        return {
            "source_id": source_id,
            "kind": kind,
            "path": path,
            "sha256": _sha256(encoded),
            "captured_at": captured_at,
            "game_id": game_id,
        }

    def write_manifest(self):
        self.manifest_path.write_bytes(_json_bytes(self.manifest))

    def replace_final_game_ids(self, game_ids):
        final_path = self.repository_root / "sources" / "final.json"
        payload = json.loads(final_path.read_text(encoding="utf-8"))
        template = payload["games"][0]
        payload["games"] = []
        for game_id in game_ids:
            row = deepcopy(template)
            row["game_id"] = game_id
            payload["games"].append(row)
        encoded = _json_bytes(payload)
        final_path.write_bytes(encoded)
        final_source = next(
            row for row in self.manifest["sources"] if row["source_id"] == "final"
        )
        final_source["sha256"] = _sha256(encoded)
        self.write_manifest()

    def arguments(self, **changes):
        values = {
            "manifest_path": self.manifest_path,
            "fitted_path": self.fitted_path,
            "config_path": self.config_path,
            "repository_root": self.repository_root,
            "mode": self.mode,
            "output_root": self.output_root,
            "report_root": self.report_root,
            "v1_root": self.v1_root,
            "shadow_start_path": self.shadow_start_path,
        }
        values.update(changes)
        return values

    def cleanup(self):
        self._temporary.cleanup()

    def write_v1_input(
        self,
        *,
        game_id="20260721-AWAY-HOME-01",
        scheduled_first_pitch="2026-07-21T18:30:00+09:00",
        generated_at="2026-07-21T17:20:00+09:00",
        stored_at="2026-07-21T17:20:05+09:00",
        freeze_hash=None,
        snapshot_hash=None,
        side="HOME",
        numeric=None,
    ):
        target = self.v1_root / "2026-07-21" / f"{game_id}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            _json_bytes(
                {
                    "schema_version": "v1-shadow-input.v1",
                    "game_id": game_id,
                    "away_team_id": "AWAY",
                    "home_team_id": "HOME",
                    "scheduled_first_pitch": scheduled_first_pitch,
                    "generated_at": generated_at,
                    "artifact_store": {
                        "revision": "sha256:" + "d" * 64,
                        "stored_at": stored_at,
                    },
                    "v1_freeze_hash": freeze_hash or "sha256:" + "c" * 64,
                    "threshold_snapshot_hash": snapshot_hash
                    or threshold_hash(self.thresholds),
                    "categorical": {
                        "side": side,
                        "run_line": {"team_id": side, "line": -1.5},
                        "first_five": side,
                        "totals": {"full_game": "over", "first_five": "over"},
                        "explicit_score": [3, 4],
                        "score_range": {"home": [3, 5], "away": [2, 4]},
                    },
                    "numeric": deepcopy(numeric or {}),
                    "narrative": {
                        "text": "HOME is the frozen V1 selection.",
                        "source_claims": ["HOME side"],
                        "source_hash": "sha256:" + "f" * 64,
                    },
                }
            )
        )
        return target


class LivePipelineTest(unittest.TestCase):
    def test_live_writer_has_no_unverified_promotion_input(self):
        self.assertNotIn(
            "promotion_eligible", inspect.signature(project_live_slate).parameters
        )

    def test_acceptance_requires_independent_expected_lineage(self):
        acceptance = _json_bytes({"baseline_sha256": "sha256:" + "3" * 64})

        with self.assertRaisesRegex(
            LiveInputError, "expected lineage is required"
        ):
            live_pipeline._live_acceptance_expected(
                acceptance_bytes=acceptance,
                supplied=None,
                artifact_hashes={
                    "first_five": None,
                    "handoff": "sha256:" + "2" * 64,
                    "run_conversion": None,
                },
                config_hash="sha256:" + "1" * 64,
                model_revision="kbo-v2-fit-v1",
                source_hashes=("sha256:" + "5" * 64,),
            )

    def test_v2_missing_first_five_is_local_diagnostic_fallback(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        market_path = fixture.repository_root / "sources" / "market-01.json"
        market_payload = json.loads(market_path.read_text(encoding="utf-8"))
        market_payload["thresholds"]["first_five_total"] = 4.5
        market_bytes = _json_bytes(market_payload)
        market_path.write_bytes(market_bytes)
        fixture.thresholds["first_five_total"] = 4.5
        market_source = next(
            row
            for row in fixture.manifest["sources"]
            if row["source_id"] == "market-01"
        )
        market_source["sha256"] = _sha256(market_bytes)
        fixture.write_manifest()

        fitted_root = fixture.repository_root / "data" / "fitted"
        fitted_root.mkdir(parents=True)
        handoff = _handoff_artifact()
        (fitted_root / "bullpen-handoff-residual-v1.json").write_bytes(
            _json_bytes(handoff)
        )
        expected = {
            "artifact_sha256": {
                "first_five": None,
                "handoff": handoff["sha256"],
                "run_conversion": None,
            },
            "source_sha256": sorted(
                {row["sha256"] for row in fixture.manifest["sources"]}
            ),
            "config_sha256": _sha256(fixture.config_path.read_bytes()),
            "baseline_sha256": "sha256:" + "3" * 64,
            "cohort_sha256": "sha256:" + "4" * 64,
            "compiler_commit": live_pipeline._source_revision(
                Path(live_pipeline.__file__)
            ),
            "simulator_commit": live_pipeline._source_revision(
                Path(live_pipeline.__file__).with_name("simulation.py")
            ),
            "model_revision": "kbo-v2-fit-v1",
            "evaluator_schema_version": (
                "repeated-error-calibration-evaluator.v1"
            ),
        }
        acceptance = _seal_payload(
            {
                "schema_version": "repeated-error-calibration-acceptance.v1",
                "created_at": "2026-07-21T17:00:00+09:00",
                **{
                    name: expected[name]
                    for name in (
                        "config_sha256",
                        "baseline_sha256",
                        "cohort_sha256",
                        "compiler_commit",
                        "simulator_commit",
                        "model_revision",
                        "evaluator_schema_version",
                    )
                },
                "decisions": {
                    "first_five": {
                        "status": "deferred",
                        "artifact_sha256": None,
                        "metrics_sha256": None,
                    },
                    "handoff": {
                        "status": "passed",
                        "artifact_sha256": handoff["sha256"],
                        "metrics_sha256": "sha256:" + "6" * 64,
                    },
                    "run_conversion": {
                        "status": "deferred",
                        "artifact_sha256": None,
                        "metrics_sha256": None,
                    },
                    "combined": {
                        "status": "deferred",
                        "artifact_sha256": None,
                        "metrics_sha256": None,
                    },
                },
            }
        )
        acceptance_path = fixture.repository_root / "acceptance.json"
        acceptance_path.write_bytes(_json_bytes(acceptance))

        slate = project_live_slate(
            **fixture.arguments(
                live_artifact_version="v2",
                acceptance_manifest_path=acceptance_path,
                acceptance_expected_lineage=expected,
            )
        )

        self.assertEqual(slate["counts"]["projected"], 1)
        artifact = json.loads(
            Path(
                slate["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text()
        )
        self.assertEqual(artifact["market_status"], "partial")
        first_five = artifact["market_evaluation"]["products"][
            "first_five_total"
        ]
        self.assertEqual(first_five["status"], "diagnostic_only")
        self.assertEqual(
            first_five["probabilities"],
            {"under": None, "over": None, "push": None},
        )
        self.assertIn(
            "legacy_first_five_total", artifact["diagnostics"]
        )
        self.assertIsNone(
            artifact["comparison"]["products"]["first_five_total"][
                "selection_probability"
            ]
        )
        self.assertEqual(
            artifact["calibration_evidence"]["run_conversion"]["status"],
            "artifact_unavailable",
        )

    def test_v2_writer_applies_only_independently_passing_components(self):
        from tests.model_v2.test_run_conversion_support import (
            artifact as run_conversion_artifact,
        )

        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        fitted_root = fixture.repository_root / "data" / "fitted"
        fitted_root.mkdir(parents=True)
        first_five = _first_five_artifact()
        handoff = _handoff_artifact()
        conversion = run_conversion_artifact(
            created_at="2026-07-20T12:00:00+09:00"
        )
        (fitted_root / "first-five-calibration-v1.json").write_bytes(
            _json_bytes(first_five)
        )
        (fitted_root / "bullpen-handoff-residual-v1.json").write_bytes(
            _json_bytes(handoff)
        )
        (fitted_root / "run-conversion-support-v1.json").write_bytes(
            _json_bytes(conversion)
        )
        expected = {
            "artifact_sha256": {
                "first_five": first_five["sha256"],
                "handoff": handoff["sha256"],
                "run_conversion": conversion["sha256"],
            },
            "source_sha256": sorted(
                {row["sha256"] for row in fixture.manifest["sources"]}
            ),
            "config_sha256": _sha256(fixture.config_path.read_bytes()),
            "baseline_sha256": "sha256:" + "3" * 64,
            "cohort_sha256": "sha256:" + "4" * 64,
            "compiler_commit": live_pipeline._source_revision(
                Path(live_pipeline.__file__)
            ),
            "simulator_commit": live_pipeline._source_revision(
                Path(live_pipeline.__file__).with_name("simulation.py")
            ),
            "model_revision": "kbo-v2-fit-v1",
            "evaluator_schema_version": (
                "repeated-error-calibration-evaluator.v1"
            ),
        }
        acceptance = _seal_payload(
            {
                "schema_version": "repeated-error-calibration-acceptance.v1",
                "created_at": "2026-07-21T17:00:00+09:00",
                "config_sha256": expected["config_sha256"],
                "baseline_sha256": expected["baseline_sha256"],
                "cohort_sha256": expected["cohort_sha256"],
                "compiler_commit": expected["compiler_commit"],
                "simulator_commit": expected["simulator_commit"],
                "model_revision": expected["model_revision"],
                "evaluator_schema_version": expected[
                    "evaluator_schema_version"
                ],
                "decisions": {
                    "first_five": {
                        "status": "passed",
                        "artifact_sha256": first_five["sha256"],
                        "metrics_sha256": "sha256:" + "5" * 64,
                    },
                    "handoff": {
                        "status": "passed",
                        "artifact_sha256": handoff["sha256"],
                        "metrics_sha256": "sha256:" + "6" * 64,
                    },
                    "run_conversion": {
                        "status": "deferred",
                        "artifact_sha256": conversion["sha256"],
                        "metrics_sha256": None,
                    },
                    "combined": {
                        "status": "deferred",
                        "artifact_sha256": None,
                        "metrics_sha256": None,
                    },
                },
            }
        )
        acceptance_path = fixture.repository_root / "acceptance.json"
        acceptance_path.write_bytes(_json_bytes(acceptance))

        slate = project_live_slate(
            **fixture.arguments(
                live_artifact_version="v2",
                acceptance_manifest_path=acceptance_path,
                acceptance_expected_lineage=expected,
            )
        )

        self.assertEqual(slate["counts"], {
            "projected": 1,
            "blocked": 0,
            "market_partial": 0,
        })
        row = slate["games"]["20260721-AWAY-HOME-01"]
        artifact = json.loads(Path(row["artifact_path"]).read_text())
        self.assertEqual(artifact["schema_version"], "v2-live-game.v2")
        self.assertEqual(
            sorted(artifact["provenance"]["source_timestamps"]["sources"]),
            expected["source_sha256"],
        )
        self.assertEqual(artifact["calibration_lifecycle"]["states"], {
            "first_five": "replay_accepted",
            "handoff": "replay_accepted",
            "run_conversion": "legacy_uncalibrated",
        })
        self.assertEqual(
            artifact["calibration_evidence"]["run_conversion"]["status"],
            "artifact_unavailable",
        )
        self.assertIsNone(
            artifact["calibration_lineage"]["artifact_sha256"][
                "run_conversion"
            ]
        )
        self.assertEqual(
            artifact["calibration_evidence"]["handoff"]["home"][
                "residual_mean_delta_runs"
            ],
            0.10,
        )
        self.assertIsNone(
            artifact["calibration_lineage"]["approval_sha256"]
        )
        self.assertEqual(
            artifact["calibration_lineage"]["source_sha256"],
            artifact["provenance"]["source_hashes"],
        )
        reports = write_live_reports(
            slate,
            fixture.report_root,
            expected_calibration_lineage=expected,
            calibration_max_age_days=30,
        )
        self.assertTrue(Path(reports["report_path"]).is_file())

    def test_checked_in_v1_replay_bytes_remain_exact_and_are_not_upgraded(self):
        fixture_root = (
            Path(__file__).resolve().parents[1]
            / "fixtures"
            / "model_v2"
            / "live_slate"
        )
        expected_game_hashes = {
            "20260719-KIA-SSG": "9a8a7468f49ce04bbbf95f5cababe19fb87df10b2dc652bcb8d26c2a1e51d705",
            "20260719-KT-LG": "b5a83e76588b56dd60e4492fce270d22c71e3acf3ca19522645b797710c878ef",
            "20260719-LT-SS": "a2f1ed7fdc7808d952320d064ec9c2f06ffc5af26694870209bcfce6a4778722",
            "20260719-OB-NC": "4b98519d520aac1b0c9d5b7817d7afd19c3b2aab7f6f7e2f2456627d5aa6e9ac",
            "20260719-WO-HH": "89a7101eb69b4fb86932fb16e0b8b488ade017ac2b7c283050abbd67c6271698",
        }
        expected_report_hashes = {
            "20260719-KIA-SSG": "ee9d8f330d8c189742fbf0017f607d3b15c2509c6fcc6ebccb539853c8dfae1d",
            "20260719-KT-LG": "eb0fbbc2918c18136f0458695b02cc458c12883969e96272ac6da79536a43e82",
            "20260719-LT-SS": "13f795efbb2a69d13049cc8301d86c6cdead4ddf0f24f777ed7d8ab6aff0416d",
            "20260719-OB-NC": "1bcee7eb84ab8845ba8ce2ddd0af6ce7f43b131e4a1fe8cf504c135614026dcf",
            "20260719-WO-HH": "6058bdfc9867198f779ecc3209600a87e0f2e3650975605391b64dd055f456b5",
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            slate = project_live_slate(
                manifest_path=fixture_root / "manifest.json",
                fitted_path=fixture_root / "fitted.json",
                config_path=Path(__file__).resolve().parents[2]
                / "config"
                / "model_v2.yaml",
                repository_root=fixture_root,
                mode="replay",
                output_root=root / "predictions",
                report_root=root / "reports",
                v1_root=fixture_root / "v1",
            )
            reports = write_live_reports(slate, root / "reports")

            self.assertEqual(slate["schema_version"], "v2-live-slate.v1")
            actual_game_hashes = {}
            actual_report_hashes = {}
            for game_id, row in slate["games"].items():
                artifact = Path(row["artifact_path"])
                actual_game_hashes[game_id] = hashlib.sha256(
                    artifact.read_bytes()
                ).hexdigest()
                self.assertEqual(
                    json.loads(artifact.read_text(encoding="utf-8"))[
                        "schema_version"
                    ],
                    "v2-live-game.v1",
                )
                actual_report_hashes[game_id] = hashlib.sha256(
                    Path(reports["game_report_paths"][game_id]).read_bytes()
                ).hexdigest()

            self.assertEqual(actual_game_hashes, expected_game_hashes)
            self.assertEqual(actual_report_hashes, expected_report_hashes)
            self.assertEqual(
                hashlib.sha256(Path(reports["report_path"]).read_bytes()).hexdigest(),
                "ec2de5b6ba1c8d05ca2c1edad4a6bb462e86d38f1b56b342e4727f4ee3727bbf",
            )

    def test_v2_writer_treats_missing_handoff_artifact_as_game_fatal(self):
        import inspect

        if "live_artifact_version" not in inspect.signature(
            project_live_slate
        ).parameters:
            self.fail("v2 live writer selection is not implemented")
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)

        slate = project_live_slate(
            **fixture.arguments(live_artifact_version="v2")
        )

        self.assertEqual(slate["schema_version"], "v2-live-slate.v2")
        self.assertEqual(slate["counts"]["blocked"], 1)
        row = slate["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual(row["artifact_schema_version"], "v2-live-game.v2")
        self.assertIn("handoff", row["error"]["message"])

    def test_v2_malformed_first_pitch_is_game_local_and_bound(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        final_path = fixture.repository_root / "sources" / "final.json"
        final = json.loads(final_path.read_text(encoding="utf-8"))
        final["games"][0]["scheduled_first_pitch"] = "not-a-timestamp"
        encoded = _json_bytes(final)
        final_path.write_bytes(encoded)
        final_source = next(
            row
            for row in fixture.manifest["sources"]
            if row["source_id"] == "final"
        )
        final_source["sha256"] = _sha256(encoded)
        fixture.write_manifest()

        slate = project_live_slate(
            **fixture.arguments(live_artifact_version="v2")
        )

        row = slate["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["artifact_schema_version"], "v2-live-game.v2")
        self.assertTrue(row["artifact_path"])
        artifact = json.loads(Path(row["artifact_path"]).read_text())
        self.assertIsNone(artifact["scheduled_first_pitch"])

    def test_v2_malformed_identity_uses_canonical_bound_blocked_artifact(self):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        fixture.replace_final_game_ids([[]])

        slate = project_live_slate(
            **fixture.arguments(live_artifact_version="v2")
        )

        row = slate["games"]["BLOCKED-GAME-0001"]
        self.assertEqual(row["game_id"], "BLOCKED-GAME-0001")
        self.assertEqual(row["artifact_schema_version"], "v2-live-game.v2")
        self.assertTrue(row["artifact_path"])
        self.assertTrue(row["artifact_hash"].startswith("sha256:"))

    def test_malformed_game_ids_use_unique_json_safe_ordinal_keys(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        raw_ids = ["BLOCKED-GAME-0002", [], {}, None, None, 7]
        fixture.replace_final_game_ids(raw_ids)

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(**fixture.arguments())

        expected_keys = [
            "BLOCKED-GAME-0002",
            "BLOCKED-GAME-0002-1",
            "BLOCKED-GAME-0003",
            "BLOCKED-GAME-0004",
            "BLOCKED-GAME-0005",
            "BLOCKED-GAME-0006",
        ]
        self.assertEqual(list(first["games"]), expected_keys)
        self.assertEqual(list(second["games"]), expected_keys)
        self.assertTrue(all(type(key) is str for key in first["games"]))
        self.assertEqual(first["games"], second["games"])
        self.assertEqual(
            [first["games"][key]["game_id"] for key in expected_keys],
            raw_ids,
        )
        self.assertEqual(first["counts"]["blocked"], len(first["games"]))
        self.assertEqual(first["blocked"], len(first["games"]))
        self.assertEqual(
            first["counts"],
            {
                "projected": 0,
                "blocked": len(raw_ids),
                "market_partial": 0,
            },
        )
        self.assertEqual(
            json.loads(json.dumps(first, allow_nan=False))["games"],
            first["games"],
        )

    def test_immutable_writer_handles_concurrent_identical_and_different_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            identical = {"schema_version": "test.v1", "value": 1}
            with ThreadPoolExecutor(max_workers=8) as executor:
                paths = list(
                    executor.map(
                        lambda _index: _write_immutable(
                            root, "2026-07-21", "same.json", identical
                        ),
                        range(8),
                    )
                )
            self.assertEqual(len(set(paths)), 1)
            self.assertEqual(paths[0].read_bytes(), _canonical_bytes(identical))

            barrier = threading.Barrier(2)

            def publish(value):
                barrier.wait()
                return _write_immutable(
                    root, "2026-07-21", "different.json", {"value": value}
                )

            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(publish, value) for value in (1, 2)]
                outcomes = []
                for future in futures:
                    try:
                        outcomes.append(future.result())
                    except FileExistsError as error:
                        outcomes.append(error)
            self.assertEqual(sum(isinstance(item, Path) for item in outcomes), 1)
            self.assertEqual(
                sum(isinstance(item, FileExistsError) for item in outcomes), 1
            )

    def test_immutable_writer_never_exposes_partial_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            first_write = threading.Event()
            release = threading.Event()
            real_write = __import__("os").write
            calls = 0

            def stalled_write(file_descriptor, value):
                nonlocal calls
                calls += 1
                if calls == 1:
                    size = max(1, len(value) // 2)
                    written = real_write(file_descriptor, value[:size])
                    first_write.set()
                    release.wait(5)
                    return written
                return real_write(file_descriptor, value)

            with patch("analysis_tools.model_v2.live_pipeline.os.write", stalled_write):
                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(
                        _write_immutable,
                        root,
                        "2026-07-21",
                        "artifact.json",
                        {"payload": "x" * 4096},
                    )
                    self.assertTrue(first_write.wait(5))
                    try:
                        self.assertFalse(target.exists())
                    finally:
                        release.set()
                    future.result()
            self.assertTrue(target.is_file())

    def test_immutable_writer_cleanup_never_unlinks_replacement_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            sentinel = b"outside-writer\n"

            def replace_then_fail(_file_descriptor, _value):
                if target.exists():
                    target.unlink()
                target.write_bytes(sentinel)
                raise OSError("injected write failure")

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.write",
                replace_then_fail,
            ):
                with self.assertRaisesRegex(OSError, "injected"):
                    _write_immutable(
                        root, "2026-07-21", "artifact.json", {"value": 1}
                    )
            self.assertEqual(target.read_bytes(), sentinel)

    def test_immutable_writer_never_accepts_a_substituted_temp_inode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            attacker = b"attacker-controlled\n"
            real_link = os.link
            substituted = False

            def substitute_before_publish(
                source,
                destination,
                *,
                src_dir_fd=None,
                dst_dir_fd=None,
                follow_symlinks=True,
            ):
                nonlocal substituted
                substituted = True
                os.unlink(source, dir_fd=src_dir_fd)
                attacker_fd = os.open(
                    source,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=src_dir_fd,
                )
                try:
                    os.write(attacker_fd, attacker)
                    os.fsync(attacker_fd)
                finally:
                    os.close(attacker_fd)
                return real_link(
                    source,
                    destination,
                    src_dir_fd=src_dir_fd,
                    dst_dir_fd=dst_dir_fd,
                    follow_symlinks=follow_symlinks,
                )

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.link",
                substitute_before_publish,
            ):
                with self.assertRaisesRegex(OSError, "trusted temp inode"):
                    _write_immutable(
                        root, "2026-07-21", "artifact.json", {"value": 1}
                    )

            self.assertTrue(substituted)
            self.assertEqual(target.read_bytes(), attacker)

    def test_immutable_writer_rejects_same_content_existing_file_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            value = {"schema_version": "test.v1", "value": 1}
            target = _write_immutable(
                root, "2026-07-21", "artifact.json", value
            )
            attacker = b"attacker-controlled\n"
            real_read = live_pipeline._read_fd
            swapped = False

            def replace_after_read(descriptor):
                nonlocal swapped
                encoded = real_read(descriptor)
                if not swapped:
                    swapped = True
                    target.unlink()
                    target.write_bytes(attacker)
                return encoded

            with patch(
                "analysis_tools.model_v2.live_pipeline._read_fd",
                replace_after_read,
            ):
                with self.assertRaisesRegex(OSError, "replaced"):
                    _write_immutable(
                        root, "2026-07-21", "artifact.json", value
                    )

            self.assertTrue(swapped)
            self.assertEqual(target.read_bytes(), attacker)

    def test_immutable_writer_rechecks_destination_after_directory_fsync(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            attacker = b"attacker-controlled\n"
            real_fsync = os.fsync
            swapped = False

            def swap_after_directory_fsync(descriptor):
                nonlocal swapped
                result = real_fsync(descriptor)
                if (
                    not swapped
                    and stat.S_ISDIR(os.fstat(descriptor).st_mode)
                    and target.exists()
                ):
                    swapped = True
                    target.unlink()
                    target.write_bytes(attacker)
                return result

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.fsync",
                swap_after_directory_fsync,
            ):
                with self.assertRaisesRegex(OSError, "replaced"):
                    _write_immutable(
                        root,
                        "2026-07-21",
                        "artifact.json",
                        {"value": 1},
                    )

            self.assertTrue(swapped)
            self.assertEqual(target.read_bytes(), attacker)

    def test_immutable_writer_closes_owned_root_on_component_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            real_open = os.open
            root_descriptor = None

            def record_root(path, flags, *args, dir_fd=None, **kwargs):
                nonlocal root_descriptor
                descriptor = real_open(
                    path, flags, *args, dir_fd=dir_fd, **kwargs
                )
                if dir_fd is None and Path(path) == root:
                    root_descriptor = descriptor
                return descriptor

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.open", record_root
            ):
                with self.assertRaises(IdentityError):
                    _write_immutable(root, "..", "artifact.json", {"value": 1})

            if root_descriptor is not None:
                with self.assertRaises(OSError):
                    os.fstat(root_descriptor)

    def test_immutable_writer_cleanup_failures_close_every_descriptor(self):
        for failure in ("stat", "unlink", "fsync"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                opened = []
                unlinked = False
                real_open = os.open
                real_stat = os.stat
                real_unlink = os.unlink
                real_fsync = os.fsync

                def record_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                def fail_stat(path, *args, **kwargs):
                    if failure == "stat" and str(path).endswith(".tmp"):
                        raise OSError("injected cleanup stat failure")
                    return real_stat(path, *args, **kwargs)

                def fail_unlink(path, *args, **kwargs):
                    nonlocal unlinked
                    if str(path).endswith(".tmp"):
                        if failure == "unlink":
                            raise OSError("injected cleanup unlink failure")
                        result = real_unlink(path, *args, **kwargs)
                        unlinked = True
                        return result
                    return real_unlink(path, *args, **kwargs)

                def fail_fsync(descriptor):
                    if failure == "fsync" and unlinked:
                        raise OSError("injected cleanup fsync failure")
                    return real_fsync(descriptor)

                with patch(
                    "analysis_tools.model_v2.live_pipeline.os.open", record_open
                ), patch(
                    "analysis_tools.model_v2.live_pipeline.os.stat", fail_stat
                ), patch(
                    "analysis_tools.model_v2.live_pipeline.os.unlink", fail_unlink
                ), patch(
                    "analysis_tools.model_v2.live_pipeline.os.fsync", fail_fsync
                ):
                    with self.assertRaisesRegex(OSError, "cleanup"):
                        _write_immutable(
                            root,
                            "2026-07-21",
                            "artifact.json",
                            {"value": failure},
                        )

                self.assertGreaterEqual(len(opened), 3)
                for descriptor in set(opened):
                    with self.assertRaises(OSError):
                        os.fstat(descriptor)

    def test_one_invalid_game_is_blocked_without_discarding_good_game(self):
        fixture = _SlateFixture(invalid_game=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(
            (result["projected"], result["blocked"], result["market_partial"]),
            (1, 1, 0),
        )
        self.assertEqual(
            result["counts"],
            {"projected": 1, "blocked": 1, "market_partial": 0},
        )
        games = result["games"]
        self.assertEqual(
            list(games),
            ["20260721-AWAY-HOME-01", "20260721-AWAY-HOME-02"],
        )
        serialized = json.loads(json.dumps(result, allow_nan=False))
        self.assertEqual(list(serialized["games"]), list(games))
        self.assertEqual(games["20260721-AWAY-HOME-02"]["status"], "blocked")
        self.assertTrue(Path(games["20260721-AWAY-HOME-01"]["artifact_path"]).is_file())

    def test_all_blocked_slate_preserves_validated_manifest_game_date(self):
        fixture = _SlateFixture(all_invalid=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertIn("game_date", result)
        self.assertEqual(result["game_date"], "2026-07-21")

    def test_output_root_does_not_change_baseball_or_draw_hashes(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        second_output = fixture.root / "outputs-copy"
        second_output.mkdir()

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(
            **fixture.arguments(
                output_root=second_output,
                report_root=fixture.root / "reports-copy",
            )
        )

        first_game = first["games"]["20260721-AWAY-HOME-01"]
        second_game = second["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual(first_game["baseball_hash"], second_game["baseball_hash"])
        self.assertEqual(first_game["draw_hash"], second_game["draw_hash"])

    def test_short_window_reporting_annotation_preserves_projection_bytes(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        artifact_path = Path(
            slate["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
        )
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        before = deepcopy(artifact)
        probabilities_before = _named_contracts(artifact, "probab")
        confidence_before = _named_contracts(artifact, "confidence")
        protected = {
            "baseball_input": artifact["baseball_input_hash"],
            "baseball": artifact["baseball_hash"],
            "draw": artifact["draw_hash"],
            "score": _sha256(_json_bytes(artifact["baseball_projection"])),
            "market": _sha256(_json_bytes(artifact["market_evaluation"])),
            "probabilities": _sha256(_json_bytes(artifact["comparison"])),
            "confidence": _sha256(_json_bytes(artifact["quality"])),
        }
        cycle = {
            "team_id": "AWAY",
            "overall": {
                "season": {
                    "traffic": {"rate": 0.350, "opportunities": 900},
                    "damage": {"rate": 0.420, "opportunities": 900},
                },
                "windows": {
                    "30day": {
                        "traffic": {"rate": 0.320, "opportunities": 120},
                        "damage": {"rate": 0.390, "opportunities": 120},
                    },
                    "7day": {
                        "traffic": {"rate": 0.290, "opportunities": 48},
                        "damage": {"rate": 0.350, "opportunities": 48},
                    },
                    "3day": {
                        "traffic": {"rate": 0.270, "opportunities": 24},
                        "damage": {"rate": 0.330, "opportunities": 24},
                    },
                },
            },
            "opposing_hand": {
                "season": {
                    "traffic": {"rate": 0.340, "opportunities": 420},
                    "damage": {"rate": 0.410, "opportunities": 420},
                },
                "windows": {
                    "30day": {
                        "traffic": {"rate": 0.300, "opportunities": 38},
                        "damage": {"rate": 0.370, "opportunities": 38},
                    }
                },
            },
        }
        if not hasattr(report_module, "short_window_signal"):
            self.fail("short_window_signal reporting helper is missing")
        annotation = report_module.short_window_signal(
            cycle,
            minimum_plate_appearances=20,
        )

        plain = render_live_game_report(artifact)
        annotated = render_live_game_report(
            artifact,
            short_window_signals={artifact["game_id"]: [annotation]},
        )

        self.assertNotEqual(plain, annotated)
        self.assertIn("short_window_signal", annotated)
        self.assertEqual(artifact, before)
        self.assertEqual(
            _named_contracts(artifact, "probab"), probabilities_before
        )
        self.assertEqual(
            _named_contracts(artifact, "confidence"), confidence_before
        )
        self.assertEqual(
            protected,
            {
                "baseball_input": artifact["baseball_input_hash"],
                "baseball": artifact["baseball_hash"],
                "draw": artifact["draw_hash"],
                "score": _sha256(_json_bytes(artifact["baseball_projection"])),
                "market": _sha256(_json_bytes(artifact["market_evaluation"])),
                "probabilities": _sha256(_json_bytes(artifact["comparison"])),
                "confidence": _sha256(_json_bytes(artifact["quality"])),
            },
        )

    def test_short_window_signal_routes_are_game_keyed_and_team_bound(self):
        fixture = _SlateFixture(second_game=True)
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_ids = tuple(sorted(slate["games"]))
        away = report_module.short_window_signal(
            _short_window_cycle("AWAY"),
            minimum_plate_appearances=20,
        )
        home = report_module.short_window_signal(
            _short_window_cycle("HOME"),
            minimum_plate_appearances=20,
        )

        with self.assertRaisesRegex(LiveInputError, "game-id keyed"):
            render_live_slate_report(
                slate,
                short_window_signals=[away],
            )

        with self.assertRaisesRegex(LiveInputError, "unknown game"):
            render_live_slate_report(
                slate,
                short_window_signals={"20260721-OTHER-GAME": [away]},
            )

        wrong_team = deepcopy(away)
        wrong_team["team_id"] = "OTHER"
        with self.assertRaisesRegex(LiveInputError, "team"):
            render_live_slate_report(
                slate,
                short_window_signals={game_ids[0]: [wrong_team]},
            )

        report_root = fixture.root / "routed-reports"
        report_root.mkdir()
        reports = write_live_reports(
            slate,
            report_root,
            short_window_signals={
                game_ids[0]: [away],
                game_ids[1]: [home],
            },
        )
        first = Path(reports["game_report_paths"][game_ids[0]]).read_text(
            encoding="utf-8"
        )
        second = Path(reports["game_report_paths"][game_ids[1]]).read_text(
            encoding="utf-8"
        )
        slate_report = Path(reports["report_path"]).read_text(
            encoding="utf-8"
        )

        self.assertEqual(first.count("AWAY: short_window_signal"), 1)
        self.assertNotIn("HOME: short_window_signal", first)
        self.assertEqual(second.count("HOME: short_window_signal"), 1)
        self.assertNotIn("AWAY: short_window_signal", second)
        self.assertEqual(slate_report.count("AWAY: short_window_signal"), 1)
        self.assertEqual(slate_report.count("HOME: short_window_signal"), 1)

    def test_slate_signal_lines_keep_game_ids_for_same_team_doubleheader(self):
        fixture = _SlateFixture(second_game=True)
        self.addCleanup(fixture.cleanup)
        slate = project_live_slate(**fixture.arguments())
        game_ids = tuple(sorted(slate["games"]))
        confirmed = report_module.short_window_signal(
            _short_window_cycle("AWAY"),
            minimum_plate_appearances=20,
        )
        suppressed = report_module.short_window_signal(
            _short_window_cycle("AWAY", confirm_30day=False),
            minimum_plate_appearances=20,
        )

        rendered = render_live_slate_report(
            slate,
            short_window_signals={
                game_ids[0]: [confirmed],
                game_ids[1]: [suppressed],
            },
        )

        signal_lines = [
            line for line in rendered.splitlines()
            if "AWAY: short_window_signal" in line
        ]
        self.assertEqual(len(signal_lines), 2)
        self.assertIn(game_ids[0], signal_lines[0])
        self.assertIn("suppressed=false", signal_lines[0])
        self.assertIn(game_ids[1], signal_lines[1])
        self.assertIn("suppressed=true", signal_lines[1])

    def test_project_slate_cli_writes_authenticated_short_window_evidence(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        _install_short_window_source_cycles(fixture)
        args = Namespace(
            manifest=fixture.manifest_path,
            fitted=fixture.fitted_path,
            config=fixture.config_path,
            repository_root=fixture.repository_root,
            mode=fixture.mode,
            output_root=fixture.output_root,
            report_root=fixture.report_root,
            v1_root=fixture.v1_root,
            shadow_start=fixture.shadow_start_path,
        )

        with redirect_stdout(StringIO()):
            status = _project_slate(args)

        report = (
            fixture.report_root
            / "2026-07-21"
            / "20260721-AWAY-HOME-01.md"
        ).read_text(encoding="utf-8")
        self.assertEqual(status, 0)
        self.assertIn("AWAY: short_window_signal", report)
        self.assertIn("suppressed=false", report)

    def test_fitted_contract_mismatch_is_fatal_before_any_output(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.manifest["fitted_contract"]["parameter_hash"] = "sha256:" + "f" * 64
        fixture.write_manifest()

        with self.assertRaisesRegex(LivePriorError, "fitted contract mismatch"):
            project_live_slate(**fixture.arguments())

        self.assertEqual(list(fixture.output_root.iterdir()), [])
        self.assertFalse((fixture.shadow_start_path.parent / "enrollment.jsonl").exists())

    def test_market_changes_do_not_change_baseball_projection(self):
        first_fixture = _SlateFixture(total=8.5, odds={"away": 1.95, "home": 1.85})
        second_fixture = _SlateFixture(total=9.5, odds={"away": 2.15, "home": 1.65})
        self.addCleanup(first_fixture.cleanup)
        self.addCleanup(second_fixture.cleanup)

        first = project_live_slate(**first_fixture.arguments())
        second = project_live_slate(**second_fixture.arguments())
        first_artifact = json.loads(
            Path(first["games"]["20260721-AWAY-HOME-01"]["artifact_path"]).read_text()
        )
        second_artifact = json.loads(
            Path(second["games"]["20260721-AWAY-HOME-01"]["artifact_path"]).read_text()
        )

        self.assertEqual(
            first_artifact["baseball_projection"],
            second_artifact["baseball_projection"],
        )
        self.assertNotEqual(
            first_artifact["market_evaluation"],
            second_artifact["market_evaluation"],
        )

    def test_artifact_preserves_priority_context_for_postgame_audit(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())
        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )

        self.assertEqual(
            artifact["data_quality"]["classification"], "source-backed"
        )
        self.assertIsNot(artifact["data_quality"].get("synthetic"), True)
        self.assertEqual(
            set(artifact["priority_context"]),
            {
                "priority_guardrails",
                "run_conversion_gate",
                "bullpen_tail_risk",
                "bullpen_confidence",
                "starter_survival",
                "starter_sample",
                "starter_collapse",
            },
        )
        self.assertEqual(
            set(artifact["priority_context"]["run_conversion_gate"]),
            {
                "schema_version",
                "status",
                "reason",
                "home",
                "away",
                "aggregation_policy",
            },
        )
        bullpen_tail_risk = artifact["priority_context"]["bullpen_tail_risk"]
        self.assertEqual(set(bullpen_tail_risk), {"home", "away"})
        for side in ("home", "away"):
            evidence = bullpen_tail_risk[side]
            self.assertEqual(
                set(evidence),
                {"risk", "variance_weight", "effective_sigma"},
            )
            self.assertTrue(
                all(math.isfinite(value) for value in evidence.values())
            )
            self.assertGreaterEqual(evidence["risk"], 0.0)
            self.assertLessEqual(evidence["risk"], 1.0)
            self.assertGreaterEqual(evidence["variance_weight"], 0.0)
            self.assertLessEqual(evidence["variance_weight"], 1.0)
            self.assertGreaterEqual(evidence["effective_sigma"], 0.0)
            self.assertLessEqual(evidence["effective_sigma"], 1.0)
            self.assertAlmostEqual(evidence["risk"], 0.21278323083333336)
            self.assertAlmostEqual(evidence["variance_weight"], 0.45)
            self.assertAlmostEqual(
                evidence["effective_sigma"], 0.09575245387500002
            )
            self.assertAlmostEqual(
                evidence["effective_sigma"],
                evidence["variance_weight"] * evidence["risk"],
            )
        starter_survival = artifact["priority_context"]["starter_survival"]
        self.assertEqual(set(starter_survival), {"home", "away"})
        for side in ("home", "away"):
            evidence = starter_survival[side]
            self.assertEqual(
                set(evidence),
                {"expected_outs", "exit_before_5", "uncertainty"},
            )
            self.assertTrue(
                all(
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                    for value in evidence.values()
                )
            )
            self.assertGreaterEqual(evidence["expected_outs"], 0.0)
            self.assertLessEqual(evidence["expected_outs"], 27.0)
            self.assertGreaterEqual(evidence["exit_before_5"], 0.0)
            self.assertLessEqual(evidence["exit_before_5"], 1.0)
            self.assertGreaterEqual(evidence["uncertainty"], 0.0)
            self.assertAlmostEqual(
                evidence["expected_outs"], 15.346153846153847
            )
            self.assertAlmostEqual(evidence["exit_before_5"], 0.25)
            self.assertAlmostEqual(evidence["uncertainty"], 0.7805269706572074)

    def test_replay_never_writes_shadow_enrollment(self):
        fixture = _SlateFixture(mode="replay", with_shadow_start=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(
            result["shadow"],
            {
                "eligible": False,
                "enrolled": False,
                "reason": "retrospective_replay",
            },
        )
        self.assertFalse((fixture.shadow_start_path.parent / "enrollment.jsonl").exists())

    def test_replay_uses_available_v1_for_comparison_without_shadow_epoch(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(artifact["comparison"]["authority"]["production"], "V1")
        self.assertEqual(result["shadow"]["reason"], "retrospective_replay")

    def test_prospective_without_shadow_epoch_still_compares_available_v1(self):
        fixture = _SlateFixture(with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(artifact["comparison"]["authority"]["production"], "V1")
        self.assertEqual(result["shadow"]["reason"], "shadow_start_unavailable")

    def test_missing_v1_keeps_comparison_authority_unavailable(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            artifact["comparison"]["authority"]["production"], "unavailable"
        )

    def test_prospective_shadow_enrollment_is_validated_and_idempotent(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(**fixture.arguments())

        self.assertEqual(first["shadow"]["reason"], "enrolled")
        self.assertEqual(second["shadow"], first["shadow"])
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_synthetic_prospective_compares_v1_without_shadow_writes(self):
        fixture = _SlateFixture(
            with_shadow_start=True,
            synthetic_evidence=True,
        )
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        game_result = result["games"]["20260721-AWAY-HOME-01"]
        artifact = json.loads(
            Path(game_result["artifact_path"]).read_text(encoding="utf-8")
        )
        expected_status = {
            "eligible": False,
            "enrolled": False,
            "reason": "input_not_prospective_eligible",
        }
        self.assertFalse(game_result["prospective_eligible"])
        self.assertEqual(game_result["shadow"], expected_status)
        self.assertEqual(result["shadow"], expected_status)
        self.assertEqual(
            artifact["comparison"]["authority"]["production"], "V1"
        )
        self.assertFalse(tuple(fixture.output_root.rglob("*.shadow.json")))
        self.assertFalse(
            (fixture.shadow_start_path.parent / "enrollment.jsonl").exists()
        )

    def test_nested_synthetic_marker_attack_creates_no_shadow_files(self):
        fixture = _SlateFixture(
            with_shadow_start=True,
            nested_synthetic_marker_only=True,
        )
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        game_result = result["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(game_result["status"], "blocked")
        self.assertEqual(game_result["error"]["type"], "LiveInputError")
        self.assertIn(
            "nested synthetic marker conflicts with top-level classification",
            game_result["error"]["message"],
        )
        self.assertFalse(game_result["prospective_eligible"])
        self.assertFalse(tuple(fixture.output_root.rglob("*.shadow.json")))
        self.assertFalse(
            (fixture.shadow_start_path.parent / "enrollment.jsonl").exists()
        )

    def test_visual_synthetic_marker_attack_creates_no_shadow_files(self):
        fixture = _SlateFixture(
            with_shadow_start=True,
            visual_nested_synthetic_marker_only=True,
        )
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        game_result = result["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(game_result["status"], "blocked")
        self.assertEqual(game_result["error"]["type"], "LiveInputError")
        self.assertIn("source_id=visual-01", game_result["error"]["message"])
        self.assertIn(
            "nested synthetic marker conflicts with top-level classification",
            game_result["error"]["message"],
        )
        self.assertFalse(tuple(fixture.output_root.rglob("*.shadow.json")))
        self.assertFalse(
            (fixture.shadow_start_path.parent / "enrollment.jsonl").exists()
        )

    def test_shadow_artifact_hash_is_reproducible_across_output_roots(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()
        second_output = fixture.root / "outputs-copy"
        second_report = fixture.root / "reports-copy"

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(
            **fixture.arguments(
                output_root=second_output,
                report_root=second_report,
            )
        )

        first_shadow = first["games"]["20260721-AWAY-HOME-01"]["shadow"]
        second_shadow = second["games"]["20260721-AWAY-HOME-01"]["shadow"]
        self.assertEqual(first_shadow["artifact_hash"], second_shadow["artifact_hash"])
        self.assertNotEqual(
            first_shadow["v2_artifact_path"], second_shadow["v2_artifact_path"]
        )
        for result, status in ((first, first_shadow), (second, second_shadow)):
            artifact = json.loads(
                Path(status["v2_artifact_path"]).read_text(encoding="utf-8")
            )
            self.assertNotIn("projection_artifact_path", artifact)
            self.assertEqual(
                artifact["projection_artifact_id"],
                "2026-07-21/20260721-AWAY-HOME-01.json",
            )
            projection_path = Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            )
            self.assertEqual(
                artifact["projection_artifact_hash"],
                _sha256(projection_path.read_bytes()),
            )
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_shadow_uses_canonical_compiled_threshold_hash(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        shadow = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["shadow"][
                    "v2_artifact_path"
                ]
            ).read_text()
        )
        self.assertEqual(
            shadow["threshold_snapshot_hash"], threshold_hash(fixture.thresholds)
        )

    def test_shadow_rejects_v1_threshold_hash_that_does_not_match_compiled(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(snapshot_hash="sha256:" + "9" * 64)

        with self.assertRaisesRegex(ShadowValidationError, "threshold snapshot"):
            project_live_slate(**fixture.arguments())

        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertFalse(ledger.exists())

    def test_shadow_hashes_empty_compiled_thresholds(self):
        fixture = _SlateFixture(with_shadow_start=True, with_thresholds=False)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        shadow = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["shadow"][
                    "v2_artifact_path"
                ]
            ).read_text()
        )
        self.assertEqual(shadow["threshold_snapshot_hash"], threshold_hash(None))
        self.assertTrue(result["shadow"]["enrolled"])

    def test_replay_blocks_post_pitch_v1_before_comparison(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(
            generated_at="2026-07-21T18:30:00+09:00",
            stored_at="2026-07-21T18:30:01+09:00",
        )

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(
            result["games"]["20260721-AWAY-HOME-01"]["error"]["type"],
            "LiveInputError",
        )

    def test_all_v1_freshness_timestamps_are_strictly_pregame_kst(self):
        cases = (
            ("replay", False, "captured_at", "2026-07-21T18:30:00+09:00"),
            ("prospective", False, "generated_at", "2026-07-21T09:00:00Z"),
            ("prospective", True, "stored_at", "2026-07-21T18:30:00+09:00"),
        )
        for mode, with_epoch, field, value in cases:
            with self.subTest(mode=mode, with_epoch=with_epoch, field=field):
                fixture = _SlateFixture(
                    mode=mode,
                    with_shadow_start=with_epoch,
                    with_v1_root=True,
                )
                self.addCleanup(fixture.cleanup)
                path = fixture.write_v1_input()
                payload = json.loads(path.read_text(encoding="utf-8"))
                if field == "stored_at":
                    payload["artifact_store"][field] = value
                else:
                    payload.setdefault("freshness", {})[field] = value
                path.write_bytes(_json_bytes(payload))

                result = project_live_slate(**fixture.arguments())

                self.assertEqual(
                    (result["projected"], result["blocked"]),
                    (0, 1),
                )
                self.assertEqual(
                    result["games"]["20260721-AWAY-HOME-01"]["error"]["type"],
                    "LiveInputError",
                )

    def test_replay_strictly_rejects_nonfinite_and_duplicate_v1_json(self):
        for corruption in ("nonfinite", "duplicate"):
            with self.subTest(corruption=corruption):
                fixture = _SlateFixture(mode="replay", with_v1_root=True)
                self.addCleanup(fixture.cleanup)
                path = fixture.write_v1_input(
                    numeric={"win_probability": float("nan")}
                    if corruption == "nonfinite"
                    else None
                )
                if corruption == "duplicate":
                    marker = '"game_id":"20260721-AWAY-HOME-01"'
                    body = path.read_text(encoding="utf-8")
                    path.write_text(
                        body.replace(marker, marker + "," + marker, 1),
                        encoding="utf-8",
                    )

                result = project_live_slate(**fixture.arguments())

                self.assertEqual((result["projected"], result["blocked"]), (0, 1))

    def test_v1_team_identity_mismatch_is_a_game_local_block(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(side="OTHER")

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(
            result["games"]["20260721-AWAY-HOME-01"]["error"]["type"],
            "IdentityError",
        )

    def test_bad_v1_capture_blocks_one_game_while_good_game_enrolls(self):
        fixture = _SlateFixture(second_game=True, with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(game_id="20260721-AWAY-HOME-01")
        fixture.write_v1_input(
            game_id="20260721-AWAY-HOME-02",
            freeze_hash="sha256:" + "9" * 64,
        )

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (1, 1))
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_corrupt_enrollment_ledger_remains_slate_fatal(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        ledger.write_text("not-json\n", encoding="utf-8")

        with self.assertRaisesRegex(ShadowValidationError, "ledger"):
            project_live_slate(**fixture.arguments())

    def test_fitted_file_is_read_once_as_one_immutable_snapshot(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        original_read_bytes = Path.read_bytes
        first = fixture.fitted_path.read_bytes()
        replacement = _json_bytes(fitted_artifact(starter_outs=16.0))
        reads = 0

        def replace_after_first(path):
            nonlocal reads
            if path == fixture.fitted_path:
                reads += 1
                return first if reads == 1 else replacement
            return original_read_bytes(path)

        with patch.object(Path, "read_bytes", replace_after_first):
            result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text()
        )
        self.assertEqual(reads, 1)
        self.assertEqual(
            artifact["provenance"]["fitted_artifact_revision"], _sha256(first)
        )

    def test_manifest_and_config_each_use_one_bytes_snapshot_for_parse_and_hash(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        original_read_bytes = Path.read_bytes
        original_read_text = Path.read_text
        snapshots = {
            fixture.manifest_path: fixture.manifest_path.read_bytes(),
            fixture.config_path: fixture.config_path.read_bytes(),
        }
        reads = {path: 0 for path in snapshots}

        def snapshot_once(path):
            if path in snapshots:
                reads[path] += 1
                if reads[path] > 1:
                    return b"not valid after replacement"
                return snapshots[path]
            return original_read_bytes(path)

        def forbid_text_reread(path, *args, **kwargs):
            if path == fixture.config_path:
                raise AssertionError("config must load from its bytes snapshot")
            return original_read_text(path, *args, **kwargs)

        with patch.object(Path, "read_bytes", snapshot_once), patch.object(
            Path, "read_text", forbid_text_reread
        ):
            result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text()
        )
        self.assertEqual(reads, {path: 1 for path in snapshots})
        self.assertEqual(
            artifact["provenance"]["manifest_hash"],
            _sha256(snapshots[fixture.manifest_path]),
        )
        self.assertEqual(
            artifact["provenance"]["config_hash"],
            _sha256(snapshots[fixture.config_path]),
        )

    def test_output_and_report_roots_must_not_overlap(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)

        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(
                **fixture.arguments(report_root=fixture.output_root / "reports")
            )
        self.assertEqual(list(fixture.output_root.iterdir()), [])

    def test_output_shadow_and_v1_roots_are_pairwise_separate_before_writes(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        shadow_root = fixture.shadow_start_path.parent

        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(
                **fixture.arguments(output_root=shadow_root)
            )
        self.assertFalse((shadow_root / "2026-07-21").exists())

        nested_v1 = fixture.output_root / "v1"
        nested_v1.mkdir()
        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(**fixture.arguments(v1_root=nested_v1))
        self.assertFalse((fixture.output_root / "2026-07-21").exists())

    def test_symlink_alias_between_input_and_output_roots_is_rejected(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        alias = fixture.root / "v1-output-alias"
        alias.symlink_to(fixture.output_root, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(**fixture.arguments(v1_root=alias))

        self.assertEqual(list(fixture.output_root.iterdir()), [])

    def test_writable_lexical_roots_reject_symlinks(self):
        for root_name in ("output", "report", "shadow"):
            with self.subTest(root=root_name):
                fixture = _SlateFixture(with_shadow_start=root_name == "shadow")
                self.addCleanup(fixture.cleanup)
                arguments = fixture.arguments()
                if root_name == "shadow":
                    real_root = fixture.shadow_start_path.parent
                    alias = fixture.root / "shadow-alias"
                    alias.symlink_to(real_root, target_is_directory=True)
                    arguments["shadow_start_path"] = alias / "shadow-start.json"
                else:
                    real_root = (
                        fixture.output_root
                        if root_name == "output"
                        else fixture.report_root
                    )
                    alias = fixture.root / f"{root_name}-alias"
                    alias.symlink_to(real_root, target_is_directory=True)
                    arguments[f"{root_name}_root"] = alias

                with self.assertRaisesRegex(ValueError, "symlink"):
                    project_live_slate(**arguments)

    def test_output_root_replacement_after_pin_cannot_redirect_artifacts(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        pinned_output = fixture.root / "pinned-output"
        outside = fixture.root / "outside-output"
        real_write = live_pipeline._write_immutable
        swapped = False

        def swap_then_write(root, directory, filename, value):
            nonlocal swapped
            if not swapped:
                swapped = True
                fixture.output_root.rename(pinned_output)
                outside.mkdir()
                fixture.output_root.symlink_to(outside, target_is_directory=True)
            return real_write(root, directory, filename, value)

        with patch(
            "analysis_tools.model_v2.live_pipeline._write_immutable",
            swap_then_write,
        ):
            with self.assertRaisesRegex(OSError, "root.*replaced"):
                project_live_slate(**fixture.arguments())

        self.assertTrue(swapped)
        self.assertFalse((outside / "2026-07-21").exists())

    def test_shadow_root_replacement_after_pin_cannot_redirect_epoch_or_ledger(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()
        shadow_root = fixture.shadow_start_path.parent
        pinned_shadow = fixture.root / "pinned-shadow"
        outside = fixture.root / "outside-shadow"
        epoch_bytes = fixture.shadow_start_path.read_bytes()
        real_load = live_pipeline.load_shadow_start
        swapped = False

        def swap_then_load(path, **kwargs):
            nonlocal swapped
            if not swapped:
                swapped = True
                shadow_root.rename(pinned_shadow)
                outside.mkdir()
                (outside / "shadow-start.json").write_bytes(epoch_bytes)
                shadow_root.symlink_to(outside, target_is_directory=True)
            return real_load(path, **kwargs)

        with patch(
            "analysis_tools.model_v2.live_pipeline.load_shadow_start",
            swap_then_load,
        ):
            with self.assertRaisesRegex(OSError, "root.*replaced"):
                project_live_slate(**fixture.arguments())

        self.assertFalse((outside / "enrollment.jsonl").exists())
        self.assertFalse(list(outside.glob("*.shadow.json")))

    def test_symlinked_output_descendant_is_rejected_without_outside_write(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        outside = fixture.root / "outside-descendant"
        outside.mkdir()
        (fixture.output_root / "2026-07-21").symlink_to(
            outside, target_is_directory=True
        )

        with self.assertRaises(OSError):
            project_live_slate(**fixture.arguments())

        self.assertEqual(list(outside.iterdir()), [])

    def test_pinned_root_descriptors_close_on_success_and_error(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                fixture = _SlateFixture(with_shadow_start=True)
                self.addCleanup(fixture.cleanup)
                fixture.write_v1_input()
                roots = {
                    fixture.output_root.resolve(): "output",
                    fixture.report_root.resolve(): "report",
                    fixture.shadow_start_path.parent.resolve(): "shadow",
                }
                opened = {}
                real_open = os.open

                if fail:
                    outside = fixture.root / "fd-error-outside"
                    outside.mkdir()
                    (fixture.output_root / "2026-07-21").symlink_to(
                        outside, target_is_directory=True
                    )

                def record_root_open(path, flags, *args, dir_fd=None, **kwargs):
                    descriptor = real_open(
                        path, flags, *args, dir_fd=dir_fd, **kwargs
                    )
                    if dir_fd is None and flags & os.O_DIRECTORY:
                        candidate = Path(path)
                        if candidate in roots:
                            opened[roots[candidate]] = descriptor
                    return descriptor

                with patch(
                    "analysis_tools.model_v2.live_pipeline.os.open",
                    record_root_open,
                ):
                    if fail:
                        with self.assertRaises(OSError):
                            project_live_slate(**fixture.arguments())
                    else:
                        project_live_slate(**fixture.arguments())

                self.assertEqual(set(opened), {"output", "report", "shadow"})
                for descriptor in opened.values():
                    with self.assertRaises(OSError):
                        os.fstat(descriptor)

    def test_shadow_identity_failure_blocks_before_projection_publication(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(
            scheduled_first_pitch="2026-07-21T19:30:00+09:00"
        )

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(artifact["status"], "blocked")
        self.assertFalse((fixture.shadow_start_path.parent / "enrollment.jsonl").exists())

    def test_missing_thresholds_preserves_baseball_as_market_partial(self):
        fixture = _SlateFixture(with_thresholds=False)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(
            (result["projected"], result["blocked"], result["market_partial"]),
            (1, 0, 1),
        )
        self.assertEqual(
            result["games"]["20260721-AWAY-HOME-01"]["market_status"],
            "unavailable",
        )
        self.assertTrue(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).is_file()
        )


if __name__ == "__main__":
    unittest.main()
