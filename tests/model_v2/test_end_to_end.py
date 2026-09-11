import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from analysis_tools.model_v2 import live_pipeline
from analysis_tools.model_v2 import simulation as simulation_module
from analysis_tools.model_v2.calibration_acceptance import canonical_json_hash
from analysis_tools.model_v2.cli import _grading_market_contract, build_parser, main
from analysis_tools.model_v2.evaluate import _evaluator_revision
from analysis_tools.model_v2.live_report import write_live_reports
from tests.model_v2.test_calibration_acceptance import acceptance_manifest
from tests.model_v2.test_live_pipeline import (
    _SlateFixture,
    _generated_handoff_acceptance,
    _handoff_artifact,
    _json_bytes,
    _seal_payload,
    _sha256,
    _write_component_artifacts,
)


ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "model_v2" / "e2e_game"
REFERENCE = ROOT / "data" / "fitted" / "reference-stats-v1.json"
CONFIG = ROOT / "config" / "model_v2.yaml"
COMPONENT_FILES = {
    "first_five": "first-five-calibration-v1.json",
    "handoff": "bullpen-handoff-residual-v1.json",
    "run_conversion": "run-conversion-support-v1.json",
}


def _configure_calibration_game(fixture):
    market_path = fixture.repository_root / "sources" / "market-01.json"
    market = json.loads(market_path.read_text(encoding="utf-8"))
    market["thresholds"]["first_five_total"] = 4.5
    market_bytes = _json_bytes(market)
    market_path.write_bytes(market_bytes)
    fixture.thresholds["first_five_total"] = 4.5
    next(
        row
        for row in fixture.manifest["sources"]
        if row["source_id"] == "market-01"
    )["sha256"] = _sha256(market_bytes)

    evidence_path = fixture.repository_root / "sources" / "evidence-01.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    evidence["home"]["starter"]["profile"]["outs"] = 90
    evidence["home"]["starter"]["prior_means"]["outs"] = 9.0
    evidence_bytes = _json_bytes(evidence)
    evidence_path.write_bytes(evidence_bytes)
    next(
        row
        for row in fixture.manifest["sources"]
        if row["source_id"] == "evidence-01"
    )["sha256"] = _sha256(evidence_bytes)
    fixture.write_manifest()


def _install_component_artifacts(fixture, artifacts):
    fitted_root = fixture.repository_root / "data" / "fitted"
    fitted_root.mkdir(parents=True, exist_ok=True)
    for component, filename in COMPONENT_FILES.items():
        if component in artifacts:
            (fitted_root / filename).write_bytes(_json_bytes(artifacts[component]))


def _matching_acceptance(fixture, artifacts, statuses):
    manifest = acceptance_manifest(
        first_five=statuses["first_five"],
        handoff=statuses["handoff"],
        run_conversion=statuses["run_conversion"],
    )
    evaluation = manifest["evaluation"]
    compiler_commit = live_pipeline._source_revision(
        Path(live_pipeline.__file__)
    )
    simulator_commit = live_pipeline._source_revision(
        Path(live_pipeline.__file__).with_name("simulation.py")
    )
    implementation_revision = _evaluator_revision()
    config_sha256 = _sha256(fixture.config_path.read_bytes())
    model_revision = json.loads(
        fixture.fitted_path.read_text(encoding="utf-8")
    )["model_version"]

    for root in evaluation["replay_roots"].values():
        if root is None:
            continue
        root.update(
            {
                "config_sha256": config_sha256,
                "compiler_commit": compiler_commit,
                "simulator_commit": simulator_commit,
                "model_revision": model_revision,
            }
        )
        for component, lineage in root["artifact_lineage"].items():
            if lineage is None:
                continue
            artifact = artifacts[component]
            lineage.update(
                {
                    "sha256": artifact["sha256"],
                    "implementation_revision": artifact[
                        "implementation_revision"
                    ],
                    "source_sha256": artifact["source_sha256"],
                }
            )

    for component in COMPONENT_FILES:
        manifest["decisions"][component]["artifact_sha256"] = artifacts[
            component
        ]["sha256"]
    manifest.update(
        {
            "config_sha256": config_sha256,
            "compiler_commit": compiler_commit,
            "simulator_commit": simulator_commit,
            "model_revision": model_revision,
            "implementation_revision": implementation_revision,
        }
    )
    evaluation["implementation_revision"] = implementation_revision
    manifest["cohort_sha256"] = canonical_json_hash(evaluation["cohorts"])
    _seal_payload(manifest)

    expected = {
        "artifact_sha256": {
            component: artifacts[component]["sha256"]
            for component in COMPONENT_FILES
        },
        "source_sha256": sorted(
            {row["sha256"] for row in fixture.manifest["sources"]}
        ),
        "official_result_sha256": manifest["official_result_sha256"],
        "config_sha256": config_sha256,
        "baseline_sha256": manifest["baseline_sha256"],
        "cohort_sha256": manifest["cohort_sha256"],
        "compiler_commit": compiler_commit,
        "simulator_commit": simulator_commit,
        "model_revision": model_revision,
        "evaluator_schema_version": manifest["evaluator_schema_version"],
        "implementation_revision": implementation_revision,
    }
    path = fixture.root / "task11-acceptance.json"
    path.write_bytes(_json_bytes(manifest))
    return path, expected, manifest


class ModelV2EndToEndTest(unittest.TestCase):
    def run_command(self, *arguments):
        stdout = StringIO()
        stderr = StringIO()
        with redirect_stdout(stdout):
            code = main(list(arguments))
        payload = None
        if stdout.getvalue().strip():
            payload = json.loads(stdout.getvalue())
        return code, payload, stderr.getvalue()

    def load_fixture(self, name):
        return json.loads((FIXTURES / name).read_text(encoding="utf-8"))

    def test_operations_document_explicit_v2_and_legacy_only_v1_routes(self):
        documentation = (ROOT / "docs" / "model-v2.md").read_text(
            encoding="utf-8"
        )

        self.assertIn("--live-artifact-version v2", documentation)
        self.assertIn("--acceptance-manifest", documentation)
        self.assertIn("--approval-manifest", documentation)
        self.assertIn("--acceptance-expected-lineage", documentation)
        self.assertIn("legacy-only", documentation)

    def run_calibration_scenario(self, state):
        fixture = _SlateFixture(mode="replay")
        self.addCleanup(fixture.cleanup)
        _configure_calibration_game(fixture)

        if state == "unavailable":
            handoff = _handoff_artifact()
            _install_component_artifacts(fixture, {"handoff": handoff})
            acceptance_path, expected, acceptance = (
                _generated_handoff_acceptance(fixture, handoff)
            )
            artifacts = {"handoff": handoff}
        else:
            artifacts, _paths = _write_component_artifacts(fixture)
            _install_component_artifacts(fixture, artifacts)
            statuses = {
                "first_five": "passed" if state == "accepted" else "deferred",
                "handoff": "passed",
                "run_conversion": "passed",
            }
            acceptance_path, expected, acceptance = _matching_acceptance(
                fixture, artifacts, statuses
            )

        captured = []
        real_run_projection = live_pipeline.run_projection

        def capture_pregame(pregame, *args, **kwargs):
            captured.append(copy.deepcopy(pregame))
            return real_run_projection(pregame, *args, **kwargs)

        with patch.object(
            live_pipeline,
            "run_projection",
            side_effect=capture_pregame,
        ):
            slate = live_pipeline.project_live_slate(
                **fixture.arguments(
                    live_artifact_version="v2",
                    acceptance_manifest_path=acceptance_path,
                    acceptance_expected_lineage=expected,
                )
            )
        self.assertEqual(len(captured), 1)
        row = slate["games"]["20260721-AWAY-HOME-01"]
        artifact = json.loads(
            Path(row["artifact_path"]).read_text(encoding="utf-8")
        )
        reports = write_live_reports(
            slate,
            fixture.report_root,
            expected_calibration_lineage=expected,
            calibration_max_age_days=365,
        )
        report_path = Path(
            reports["game_report_paths"]["20260721-AWAY-HOME-01"]
        )
        return {
            "acceptance": acceptance,
            "artifact": artifact,
            "artifacts": artifacts,
            "pregame": captured[0],
            "report": report_path.read_text(encoding="utf-8"),
            "report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest(),
            "slate": slate,
        }

    def test_grading_market_contract_uses_v1_selection_and_exact_snapshot_line(self):
        thresholds, selections = _grading_market_contract(
            {
                "categorical": {
                    "totals": {"first_five": "under"},
                }
            },
            {
                "market_evaluation": {
                "threshold_snapshot": {"first_five_total": 4.5},
                },
            },
        )

        self.assertEqual(thresholds, {"first_five_total": 4.5})
        self.assertEqual(
            selections,
            [{
                "kind": "first_five_total",
                "value": 4.5,
                "direction": "under",
            }],
        )

    def test_v2_unavailable_calibrations_fail_closed_without_probability_drift(self):
        unavailable = self.run_calibration_scenario("unavailable")
        gate_control = self.run_calibration_scenario("gate_control")
        artifact = unavailable["artifact"]

        self.assertEqual(
            artifact["calibration_lifecycle"]["states"],
            {
                "first_five": "legacy_uncalibrated",
                "handoff": "replay_accepted",
                "run_conversion": "legacy_uncalibrated",
            },
        )
        first_five = artifact["market_evaluation"]["products"][
            "first_five_total"
        ]
        self.assertEqual(first_five["status"], "diagnostic_only")
        self.assertEqual(
            first_five["probabilities"],
            {"over": None, "push": None, "under": None},
        )
        self.assertEqual(
            artifact["diagnostics"]["legacy_first_five_total"],
            gate_control["artifact"]["diagnostics"][
                "legacy_first_five_total"
            ],
        )

        gate = artifact["priority_context"]["run_conversion_gate"]
        self.assertEqual(
            set(gate),
            {
                "schema_version",
                "status",
                "reason",
                "home",
                "away",
                "aggregation_policy",
            },
        )
        self.assertEqual(
            (gate["schema_version"], gate["status"], gate["reason"]),
            (
                "run-conversion-gate.v2",
                "artifact_unavailable",
                "run_conversion_support_artifact_unavailable",
            ),
        )
        for side in ("home", "away"):
            self.assertEqual(
                {
                    name: gate[side][name]
                    for name in (
                        "conversion_support_score",
                        "confidence",
                        "activation_threshold",
                        "support_threshold",
                        "minimum_confidence",
                        "response_active",
                        "supported",
                    )
                },
                {
                    "conversion_support_score": None,
                    "confidence": 0.0,
                    "activation_threshold": None,
                    "support_threshold": None,
                    "minimum_confidence": None,
                    "response_active": True,
                    "supported": False,
                },
            )
        conversion_blocks = [
            row
            for row in artifact["market_evaluation"]["priority_blocks"]
            if row["reason"] == "run_conversion_support_artifact_unavailable"
        ]
        self.assertEqual(
            [(row["kind"], row["segment"]) for row in conversion_blocks],
            [("side", "full_game"), ("total", "full_game"), ("total", "first_five")],
        )

        control_artifact = gate_control["artifact"]
        self.assertEqual(
            artifact["baseball_projection"],
            control_artifact["baseball_projection"],
        )
        self.assertEqual(artifact["draw_hash"], control_artifact["draw_hash"])
        for product in ("full_game_side", "full_game_total"):
            self.assertEqual(
                artifact["market_evaluation"]["products"][product][
                    "probabilities"
                ],
                control_artifact["market_evaluation"]["products"][product][
                    "probabilities"
                ],
            )
        self.assertIn(
            "득점 전환 교정 근거가 없어 우선순위 제외",
            unavailable["report"],
        )
        self.assertIsNone(artifact["calibration_lineage"]["approval_sha256"])

    def test_v2_accepted_calibrations_apply_once_with_isolated_rng_streams(self):
        gate_control = self.run_calibration_scenario("gate_control")
        accepted = self.run_calibration_scenario("accepted")
        artifact = accepted["artifact"]

        self.assertEqual(
            artifact["calibration_lifecycle"]["states"],
            {
                "first_five": "replay_accepted",
                "handoff": "replay_accepted",
                "run_conversion": "replay_accepted",
            },
        )
        runtime = artifact["baseball_projection"]["first_five_calibration"]
        self.assertEqual(runtime["status"], "calibrated")
        self.assertEqual(runtime["effective_share"], {"away": 0.52, "home": 0.52})
        self.assertEqual(
            runtime["artifact_sha256"],
            accepted["artifacts"]["first_five"]["sha256"],
        )
        self.assertLess(
            artifact["baseball_projection"]["score_summary"][
                "first_five_total"
            ]["mean"],
            gate_control["artifact"]["baseball_projection"]["score_summary"][
                "first_five_total"
            ]["mean"],
        )
        first_five_probabilities = artifact["market_evaluation"]["products"][
            "first_five_total"
        ]["probabilities"]
        self.assertAlmostEqual(
            sum(first_five_probabilities.values()),
            1.0,
            places=6,
        )
        self.assertGreater(
            first_five_probabilities["over"],
            first_five_probabilities["under"],
        )
        self.assertEqual(first_five_probabilities["push"], 0.0)
        self.assertIn(
            {
                "kind": "total",
                "reason": "first_five_total_calibration_pending",
                "segment": "first_five",
            },
            artifact["market_evaluation"]["priority_blocks"],
        )
        self.assertNotIn(
            "first_five_total",
            {
                row["product"]
                for row in artifact["market_evaluation"]["priorities"]
            },
        )

        gate = artifact["priority_context"]["run_conversion_gate"]
        self.assertEqual(
            canonical_json_hash(gate),
            "sha256:a8f6e46e5acafff8795f5a75c9593cb914b7e85125e8c2a8f93dbb7735a93f59",
        )
        self.assertEqual(
            {
                "schema_version": gate["schema_version"],
                "status": gate["status"],
                "reason": gate["reason"],
                "aggregation_policy": gate["aggregation_policy"],
            },
            {
                "schema_version": "run-conversion-gate.v2",
                "status": "available",
                "reason": None,
                "aggregation_policy": {
                    "full_game_side": "selected_team",
                    "full_game_handicap": "displayed_selected_team",
                    "first_five_handicap": "displayed_selected_team",
                    "full_game_total_over": "any_active_team_supported",
                    "first_five_total_over": "any_active_team_supported",
                    "total_under": "not_applicable",
                },
            },
        )
        expected_components = {
            "traffic_lift",
            "damage_lift",
            "conversion_lift",
            "top_six_extra_base_hit_density",
            "top_six_adjacency",
            "ground_ball_double_play_exposure",
            "runner_advancement",
        }
        for side in ("home", "away"):
            self.assertEqual(
                set(gate[side]),
                {
                    "conversion_support_score",
                    "confidence",
                    "activation_threshold",
                    "support_threshold",
                    "minimum_confidence",
                    "components",
                    "coverage",
                    "response_active",
                    "supported",
                },
            )
            self.assertEqual(set(gate[side]["components"]), expected_components)
            self.assertEqual(
                {
                    name: gate[side][name]
                    for name in (
                        "conversion_support_score",
                        "confidence",
                        "activation_threshold",
                        "support_threshold",
                        "minimum_confidence",
                        "response_active",
                        "supported",
                    )
                },
                {
                    "conversion_support_score": 0.102966531738,
                    "confidence": 0.734,
                    "activation_threshold": 0.01,
                    "support_threshold": -0.25,
                    "minimum_confidence": 0.45,
                    "response_active": False,
                    "supported": False,
                },
            )

        baseball = accepted["pregame"]["baseball_input"]
        self.assertLess(baseball["home_starter"]["expected_outs"], 15.0)
        self.assertGreaterEqual(baseball["away_starter"]["expected_outs"], 15.0)
        control_trace = simulation_module.simulate_game_evaluation_trace(
            gate_control["pregame"]
        )
        active_starter_outs = []
        handoff_runtime_calls = []
        real_first_five_score = simulation_module._first_five_score_with_trace
        real_handoff_terms = simulation_module._handoff_runtime_terms

        def capture_first_five_score(*args, **kwargs):
            active_starter_outs.append(args[2])
            try:
                return real_first_five_score(*args, **kwargs)
            finally:
                active_starter_outs.pop()

        def capture_handoff_terms(bullpen, exposure, existing_sigma):
            terms = real_handoff_terms(bullpen, exposure, existing_sigma)
            if active_starter_outs:
                handoff_runtime_calls.append(
                    (active_starter_outs[-1], exposure, terms)
                )
            return terms

        with patch.object(
            simulation_module,
            "_first_five_score_with_trace",
            side_effect=capture_first_five_score,
        ), patch.object(
            simulation_module,
            "_handoff_runtime_terms",
            side_effect=capture_handoff_terms,
        ):
            accepted_trace = simulation_module.simulate_game_evaluation_trace(
                accepted["pregame"]
            )
        self.assertEqual(
            len(handoff_runtime_calls),
            2 * accepted_trace["draw_count"],
        )
        self.assertTrue(any(outs < 15.0 for outs, _exposure, _terms in handoff_runtime_calls))
        self.assertTrue(any(outs >= 15.0 for outs, _exposure, _terms in handoff_runtime_calls))
        for starter_outs, exposure, terms in handoff_runtime_calls:
            expected_exposure = max(
                0.0,
                min(1.5, (15.0 - starter_outs) / 6.0),
            )
            self.assertAlmostEqual(exposure, expected_exposure, places=12)
            active = starter_outs < 15.0
            self.assertEqual(terms["cluster_probability"] > 0.0, active)
            self.assertEqual(terms["cluster_increment"] > 0.0, active)
        self.assertEqual(
            control_trace["evaluation_trace"]["late_draws_sha256"],
            accepted_trace["evaluation_trace"]["late_draws_sha256"],
        )
        self.assertNotEqual(
            gate_control["artifact"]["draw_hash"], artifact["draw_hash"]
        )

        segments = []
        late_scores = []
        real_segment_summary = simulation_module._segment_summary
        real_late_score = simulation_module._late_score

        def capture_segment(home, away, sides):
            segments.append((tuple(home), tuple(away)))
            return real_segment_summary(home, away, sides)

        def capture_late(*args, **kwargs):
            value = real_late_score(*args, **kwargs)
            late_scores.append(value)
            return value

        with patch.object(
            simulation_module,
            "_segment_summary",
            side_effect=capture_segment,
        ), patch.object(
            simulation_module,
            "_late_score",
            side_effect=capture_late,
        ):
            simulation_module.simulate_game_evaluation_trace(accepted["pregame"])
        first, full = segments
        late_home = tuple(late_scores[0::2])
        late_away = tuple(late_scores[1::2])
        self.assertEqual(
            full[0],
            tuple(value + late for value, late in zip(first[0], late_home)),
        )
        self.assertEqual(
            full[1],
            tuple(value + late for value, late in zip(first[1], late_away)),
        )

        self.assertIn(
            "5이닝 득점 교정 검증 중이라 통합 우선순위 제외",
            accepted["report"],
        )
        proof = artifact["priority_context"]["calibration_lifecycle"]
        self.assertIsNone(proof["approval_manifest"])
        self.assertTrue(all(value is False for value in proof["promotion_eligible"].values()))

    def test_local_snapshot_workflow_is_deterministic_and_auditable(self):
        required = {
            "build-manifest", "cache-sources", "preflight-sources",
            "build-training-data", "build-reference-stats", "validate-reference-stats",
            "backfill", "validate-audit", "fit", "build-thresholds", "project",
            "project-slate",
            "start-shadow", "capture-v1", "enroll-shadow", "attach-postgame", "grade",
            "report-audit", "evaluate", "promotion",
        }
        parser = build_parser()
        commands = next(action for action in parser._actions if action.dest == "command")
        self.assertTrue(required <= set(commands.choices))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pregame_path = root / "pregame.json"
            pregame = self.load_fixture("pregame.json")
            pregame["visual_snapshot"] = self.load_fixture("visual.json")
            pregame_path.write_text(
                json.dumps(pregame, ensure_ascii=False),
                encoding="utf-8",
            )
            context_path = root / "context.json"
            context_path.write_text(
                json.dumps(self.load_fixture("context.json"), ensure_ascii=False),
                encoding="utf-8",
            )
            thresholds_path = root / "thresholds.json"
            thresholds_path.write_text(
                json.dumps(self.load_fixture("thresholds.json"), ensure_ascii=False),
                encoding="utf-8",
            )

            with_context = root / "with-context.json"
            code, _, error = self.run_command(
                "project", "--pregame", str(pregame_path),
                "--fitted", str(FIXTURES / "fitted.json"),
                "--thresholds", str(thresholds_path),
                "--identity-registry", str(FIXTURES / "identity_registry.json"),
                "--context", str(context_path),
                "--markdown-output", str(root / "analysis.md"),
                "--output", str(with_context),
            )
            self.assertEqual((code, error), (0, ""))
            contextual = json.loads(with_context.read_text(encoding="utf-8"))
            self.assertEqual(contextual["market_evaluation"]["status"], "available")
            self.assertGreater(contextual["baseball_projection"]["draw_count"], 9999)
            self.assertEqual(contextual["context_projection"]["traffic_multiplier"], 1.12)
            self.assertEqual(contextual["context_projection"]["strong_pick_cap"], 0.85)

            changed_odds = copy.deepcopy(self.load_fixture("thresholds.json"))
            changed_odds["moneyline"] = {"home_odds": 9.99, "away_odds": 1.01}
            odds_path = root / "changed-odds.json"
            odds_path.write_text(json.dumps(changed_odds), encoding="utf-8")
            odds_output = root / "changed-odds-projection.json"
            self.assertEqual(
                self.run_command(
                    "project", "--pregame", str(pregame_path),
                    "--fitted", str(FIXTURES / "fitted.json"),
                    "--thresholds", str(odds_path),
                    "--identity-registry", str(FIXTURES / "identity_registry.json"),
                    "--context", str(context_path), "--output", str(odds_output),
                )[0],
                0,
            )
            odds_projection = json.loads(odds_output.read_text(encoding="utf-8"))
            self.assertEqual(
                contextual["baseball_projection"],
                odds_projection["baseball_projection"],
            )

            changed_threshold = copy.deepcopy(self.load_fixture("thresholds.json"))
            changed_threshold["thresholds"]["full_game_total"] = 10.5
            threshold_path = root / "changed-threshold.json"
            threshold_path.write_text(json.dumps(changed_threshold), encoding="utf-8")
            threshold_output = root / "changed-threshold-projection.json"
            self.assertEqual(
                self.run_command(
                    "project", "--pregame", str(pregame_path),
                    "--fitted", str(FIXTURES / "fitted.json"),
                    "--thresholds", str(threshold_path),
                    "--identity-registry", str(FIXTURES / "identity_registry.json"),
                    "--context", str(context_path), "--output", str(threshold_output),
                )[0],
                0,
            )
            threshold_projection = json.loads(threshold_output.read_text(encoding="utf-8"))
            self.assertEqual(
                contextual["baseball_projection"],
                threshold_projection["baseball_projection"],
            )
            self.assertNotEqual(
                contextual["market_evaluation"],
                threshold_projection["market_evaluation"],
            )

            missing_threshold_output = root / "missing-threshold.json"
            self.assertEqual(
                self.run_command(
                    "project", "--pregame", str(pregame_path),
                    "--fitted", str(FIXTURES / "fitted.json"),
                    "--identity-registry", str(FIXTURES / "identity_registry.json"),
                    "--context", str(context_path), "--output", str(missing_threshold_output),
                )[0],
                0,
            )
            missing_threshold = json.loads(missing_threshold_output.read_text(encoding="utf-8"))
            self.assertEqual(missing_threshold["market_evaluation"]["status"], "unavailable")
            self.assertIn("thresholds_unavailable", missing_threshold["market_evaluation"]["data_quality"])
            self.assertEqual(missing_threshold["market_evaluation"]["priorities"], [])

            without_context_output = root / "without-context.json"
            self.assertEqual(
                self.run_command(
                    "project", "--pregame", str(pregame_path),
                    "--fitted", str(FIXTURES / "fitted.json"),
                    "--thresholds", str(thresholds_path),
                    "--identity-registry", str(FIXTURES / "identity_registry.json"),
                    "--output", str(without_context_output),
                )[0],
                0,
            )
            without_context = json.loads(without_context_output.read_text(encoding="utf-8"))
            self.assertNotEqual(
                contextual["baseball_projection"]["draw_hash"],
                without_context["baseball_projection"]["draw_hash"],
            )
            self.assertEqual(without_context["context_projection"]["traffic_multiplier"], 1.0)
            self.assertIn("missing_context", without_context["context_projection"]["uncertainty_flags"])
            self.assertGreater(
                without_context["context_projection"]["uncertainty"],
                contextual["context_projection"]["uncertainty"],
            )

            attached = root / "postgame-attached.json"
            code, _, error = self.run_command(
                "attach-postgame", "--pregame", str(pregame_path),
                "--postgame", str(FIXTURES / "postgame.json"), "--output", str(attached),
            )
            self.assertEqual((code, error), (0, ""))
            graded = root / "grade.json"
            self.assertEqual(
                self.run_command(
                    "grade", "--pregame", str(pregame_path), "--postgame", str(attached),
                    "--reference-stats", str(REFERENCE), "--config", str(CONFIG),
                    "--output", str(graded),
                )[0],
                0,
            )
            self.assertIn("script_grade", json.loads(graded.read_text(encoding="utf-8")))

            v1_path = root / "v1-capture.json"
            v1_path.write_text(
                json.dumps({
                    "game_id": pregame["game_id"],
                    "categorical": {
                        "totals": {"first_five": "under"},
                    },
                }),
                encoding="utf-8",
            )
            v2_path = root / "v2-projection.json"
            v2_path.write_text(
                json.dumps({
                    "game_id": pregame["game_id"],
                    "market_evaluation": {
                        "threshold_snapshot": {"first_five_total": 4.5},
                    },
                }),
                encoding="utf-8",
            )
            graded_market = root / "grade-market.json"
            self.assertEqual(
                self.run_command(
                    "grade",
                    "--pregame",
                    str(pregame_path),
                    "--v1-capture",
                    str(v1_path),
                    "--v2-projection",
                    str(v2_path),
                    "--postgame",
                    str(attached),
                    "--reference-stats",
                    str(REFERENCE),
                    "--config",
                    str(CONFIG),
                    "--output",
                    str(graded_market),
                )[0],
                0,
            )
            market_results = json.loads(
                graded_market.read_text(encoding="utf-8")
            )["market_results"]
            first_five = next(
                row
                for row in market_results
                if row["market_id"] == "first-five-total-under"
            )
            self.assertEqual(first_five["evidence"]["source_model"], "V1")

            markdown = (root / "analysis.md").read_text(encoding="utf-8")
            for heading in (
                "매치업", "선발 투수", "구종 구성", "구종별 수치", "타구 반응",
                "타격 사이클", "불펜", "수비와 포수", "구장과 날씨", "상품 표",
                "점수 분포", "우선순위",
            ):
                self.assertIn(heading, markdown)
            for forbidden in ("hit-heavy", "collapse watch", "HR/SLG under veto"):
                self.assertNotIn(forbidden, markdown)


if __name__ == "__main__":
    unittest.main()
