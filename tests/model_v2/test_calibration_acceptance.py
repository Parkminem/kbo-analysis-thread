from copy import deepcopy
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import json
import math
import unittest


KST = timezone(timedelta(hours=9))
SHA_A = "sha256:" + "a" * 64
SHA_B = "sha256:" + "b" * 64
SHA_C = "sha256:" + "c" * 64
SHA_D = "sha256:" + "d" * 64
SHA_E = "sha256:" + "e" * 64
SHA_F = "sha256:" + "f" * 64
COMMIT_A = "1" * 40
COMMIT_B = "2" * 40


def _module(test_case):
    try:
        return importlib.import_module(
            "analysis_tools.model_v2.calibration_acceptance"
        )
    except ModuleNotFoundError:
        test_case.fail("calibration_acceptance module is not implemented")


def _seal(value):
    payload = deepcopy(value)
    payload.pop("sha256", None)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    value["sha256"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return value


def _live_hash(value):
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _handoff_candidate(player_id):
    return {
        "player_id": player_id,
        "role": "closer",
        "tier": "A",
        "component_quality": 0.90,
        "availability_probability": 0.85,
        "average_entry_inning": 8.0,
        "workload_pitches_previous_3_days": 20,
        "inherited_runner_appearances_previous_30_days": 4,
        "recent_entered_with_runners": 5,
        "recent_inherited_runners_scored": 1,
        "season_inherited_runners": 12,
        "season_inherited_runners_scored": 3,
        "inherited_runner_fields_observed": True,
        "inherited_runner_prior_source": "season_to_date",
        "shrunk_inherited_runner_rate": 0.25,
        "window_as_of": "2026-07-21T18:30:00+09:00",
        "prior_only": False,
    }


def _handoff_evidence(team_id="HOME"):
    return {
        "status": "calibrated",
        "residual_mean_delta_runs": 0.10,
        "residual_sigma_delta": 0.05,
        "residual_upper_tail_probability": 0.10,
        "residual_cluster_increment_runs": 0.20,
        "confidence": 0.80,
        "evidence": {
            "completed_innings": 4,
            "projected_handoff_inning": 5,
            "expected_outs_remaining": 1.5,
            "tier_mixture_inning": 5,
            "early_entry": False,
            "team_id": team_id,
            "window_as_of": "2026-07-21T18:30:00+09:00",
            "source_as_of": "2026-07-21T17:00:00+09:00",
            "season_role_quality_as_of": "2026-07-21T17:00:00+09:00",
            "workload_window": {
                "start": "2026-07-18",
                "end": "2026-07-20",
                "as_of": "2026-07-21T18:30:00+09:00",
            },
            "inherited_runner_window": {
                "start": "2026-06-21",
                "end": "2026-07-20",
                "as_of": "2026-07-21T18:30:00+09:00",
            },
            "eligible_bridge_relief_count": 2,
            "eligible_player_ids": ["rp-a", "rp-b"],
            "candidate_pair": [
                _handoff_candidate("rp-a"),
                _handoff_candidate("rp-b"),
            ],
            "replacement_quality_drop": 0.0,
            "inherited_runner_sample": 10,
            "inherited_runner_fields_observed": True,
            "inherited_runner_rate": 0.25,
            "inherited_runner_prior_source": "candidate_pair_shrunk",
            "base_bridge_mean_runs": 0.40,
            "base_bridge_uncertainty": 0.20,
        },
        "artifact_sha256": SHA_B,
    }


def _decision(status, artifact_sha256, metrics_sha256):
    return {
        "status": status,
        "artifact_sha256": artifact_sha256,
        "metrics_sha256": metrics_sha256,
    }


def expected_lineage():
    return {
        "artifact_sha256": {
            "first_five": SHA_A,
            "handoff": SHA_B,
            "run_conversion": SHA_C,
        },
        "source_sha256": [SHA_A, SHA_B],
        "config_sha256": SHA_D,
        "baseline_sha256": SHA_E,
        "cohort_sha256": SHA_F,
        "compiler_commit": COMMIT_A,
        "simulator_commit": COMMIT_B,
        "model_revision": "2.0",
        "evaluator_schema_version": "repeated-error-calibration-evaluator.v1",
    }


def acceptance_manifest(
    *, first_five="passed", handoff="deferred", run_conversion="deferred"
):
    artifacts = expected_lineage()["artifact_sha256"]
    value = {
        "schema_version": "repeated-error-calibration-acceptance.v1",
        "created_at": "2026-07-21T17:00:00+09:00",
        "config_sha256": SHA_D,
        "baseline_sha256": SHA_E,
        "cohort_sha256": SHA_F,
        "compiler_commit": COMMIT_A,
        "simulator_commit": COMMIT_B,
        "model_revision": "2.0",
        "evaluator_schema_version": (
            "repeated-error-calibration-evaluator.v1"
        ),
        "decisions": {
            "first_five": _decision(
                first_five,
                artifacts["first_five"],
                SHA_A if first_five == "passed" else None,
            ),
            "handoff": _decision(
                handoff,
                artifacts["handoff"],
                SHA_B if handoff == "passed" else None,
            ),
            "run_conversion": _decision(
                run_conversion,
                artifacts["run_conversion"],
                SHA_C if run_conversion == "passed" else None,
            ),
            "combined": _decision("deferred", None, None),
        },
    }
    return _seal(value)


def approval_manifest(acceptance_sha256):
    return _seal(
        {
            "schema_version": "repeated-error-calibration-approval.v1",
            "created_at": "2026-07-21T17:10:00+09:00",
            "acceptance_sha256": acceptance_sha256,
            "approved_components": ["first_five"],
            "approved_by": "explicit-user-approval",
        }
    )


def _normalize_v2(module, artifact):
    return module.normalize_live_game_artifact(
        artifact,
        expected_lineage=expected_lineage(),
        max_age_days=30,
    )


def v2_game_artifact():
    acceptance = acceptance_manifest(
        first_five="deferred",
        handoff="passed",
        run_conversion="deferred",
    )
    proof = {
        "schema_version": "v2-calibration-lifecycle-proof.v1",
        "states": {
            "first_five": "legacy_uncalibrated",
            "handoff": "replay_accepted",
            "run_conversion": "legacy_uncalibrated",
        },
        "combined_replay_decision": "deferred",
        "acceptance_sha256": acceptance["sha256"],
        "approval_sha256": None,
        "acceptance_manifest": acceptance,
        "approval_manifest": None,
        "expected_lineage": expected_lineage(),
        "promotion_eligible": {
            "first_five": False,
            "handoff": False,
            "run_conversion": False,
        },
    }
    lineage = {
        "schema_version": "v2-calibration-lineage.v1",
        "config_sha256": SHA_D,
        "source_sha256": [SHA_A, SHA_B],
        "artifact_sha256": {
            "first_five": None,
            "handoff": SHA_B,
            "run_conversion": None,
        },
        "acceptance_sha256": acceptance["sha256"],
        "approval_sha256": None,
    }
    lifecycle = {
        "schema_version": "v2-calibration-lifecycle.v1",
        "states": {
            "first_five": "legacy_uncalibrated",
            "handoff": "replay_accepted",
            "run_conversion": "legacy_uncalibrated",
        },
        "combined_replay_decision": "deferred",
    }
    def component(value=None):
        return {
            "value": value,
            "opportunities": 0,
            "prior": 0.0,
            "observed": False,
            "eligible": False,
        }

    def unavailable_side():
        return {
            "response_active": False,
            "supported": False,
            "conversion_support_score": None,
            "confidence": 0.0,
            "activation_threshold": None,
            "support_threshold": None,
            "minimum_confidence": None,
            "components": {
                "traffic_lift": component(),
                "damage_lift": component(),
                "conversion_lift": component(),
                "top_six_extra_base_hit_density": component(),
                "top_six_adjacency": {
                    "connected_pairs": 0,
                    "lineup_break_count": 0,
                    "opportunities": 0,
                    "prior": 0.0,
                    "observed": False,
                    "eligible": False,
                },
                "ground_ball_double_play_exposure": component(),
                "runner_advancement": component(),
            },
            "coverage": {
                "visual_players": 0,
                "lineup_size": 9,
                "effective_plate_appearances": 0,
            },
        }

    return {
        "schema_version": "v2-live-game.v2",
        "game_id": "20260721-AWAY-HOME-01",
        "game_date": "2026-07-21",
        "scheduled_first_pitch": "2026-07-21T18:30:00+09:00",
        "mode": "replay",
        "status": "projected",
        "market_status": "partial",
        "provenance": {
            "manifest_hash": SHA_A,
            "config_hash": SHA_D,
            "feature_schema_hash": SHA_B,
            "parameter_hash": SHA_C,
            "fitted_artifact_hash": SHA_E,
            "fitted_artifact_revision": SHA_F,
            "source_hashes": [SHA_A, SHA_B],
            "source_timestamps": {
                "manifest": {"generated_at": "2026-07-21T17:30:00+09:00"},
                "sources": {
                    SHA_A: {"captured_at": "2026-07-21T17:20:00+09:00"},
                    SHA_B: {"captured_at": "2026-07-21T17:25:00+09:00"},
                },
                "snapshot": {},
                "components": {},
            },
            "fitted": {},
        },
        "calibration_lineage": lineage,
        "calibration_lifecycle": lifecycle,
        "calibration_evidence": {
            "first_five": {
                "schema_version": "first-five-calibration-runtime.v1",
                "status": "legacy_uncalibrated",
                "artifact_sha256": None,
                "effective_share": 5.0 / 9.0,
                "source_quality_reason": (
                    "first_five_calibration_artifact_unavailable"
                ),
            },
            "handoff": {
                "home": _handoff_evidence("HOME"),
                "away": _handoff_evidence("AWAY"),
            },
            "run_conversion": {
                "schema_version": "run-conversion-gate.v2",
                "status": "artifact_unavailable",
                "reason": "run_conversion_support_artifact_unavailable",
                "home": unavailable_side(),
                "away": unavailable_side(),
                "aggregation_policy": {
                    "full_game_side": "selected_team",
                    "full_game_handicap": "displayed_selected_team",
                    "first_five_handicap": "displayed_selected_team",
                    "full_game_total_over": "any_active_team_supported",
                    "first_five_total_over": "any_active_team_supported",
                    "total_under": "not_applicable",
                },
            },
        },
        "diagnostics": {},
        "baseball_hash": _live_hash({}),
        "baseball_input_hash": SHA_B,
        "draw_hash": SHA_C,
        "simulation_hash": _live_hash({}),
        "baseball_projection": {},
        "market_evaluation": {},
        "comparison": {},
        "priority_context": {"calibration_lifecycle": proof},
        "quality": {},
        "data_quality": {},
        "response_detail": {},
    }


class CalibrationAcceptanceTest(unittest.TestCase):
    def test_v2_reader_requires_authoritative_current_lineage(self):
        module = _module(self)
        with self.assertRaisesRegex(ValueError, "authoritative current"):
            module.normalize_live_game_artifact(v2_game_artifact())

        forged = v2_game_artifact()
        proof = forged["priority_context"]["calibration_lifecycle"]
        manifest = proof["acceptance_manifest"]
        forged_commit = "0" * 40
        manifest["compiler_commit"] = forged_commit
        _seal(manifest)
        proof["acceptance_sha256"] = manifest["sha256"]
        proof["expected_lineage"]["compiler_commit"] = forged_commit
        forged["calibration_lineage"]["acceptance_sha256"] = manifest[
            "sha256"
        ]

        if "expected_lineage" not in __import__("inspect").signature(
            module.normalize_live_game_artifact
        ).parameters:
            self.fail("v2 reader has no authoritative expected-lineage boundary")
        with self.assertRaisesRegex(ValueError, "compiler_commit"):
            module.normalize_live_game_artifact(
                forged,
                expected_lineage=expected_lineage(),
                max_age_days=30,
            )

    def test_approval_rejects_stale_and_preacceptance_timestamps(self):
        module = _module(self)
        accepted = acceptance_manifest()
        stale = approval_manifest(accepted["sha256"])
        stale["created_at"] = "2020-01-01T00:00:00+09:00"
        _seal(stale)
        preacceptance = approval_manifest(accepted["sha256"])
        preacceptance["created_at"] = "2026-07-21T16:59:59+09:00"
        _seal(preacceptance)

        for approval, reason in (
            (stale, "stale"),
            (preacceptance, "predate"),
        ):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    module.resolve_calibration_lifecycle(
                        acceptance=accepted,
                        approval=approval,
                        expected=expected_lineage(),
                        scheduled_first_pitch=(
                            "2026-07-21T18:30:00+09:00"
                        ),
                        max_age_days=30,
                    )

    def test_v2_reader_rejects_unknown_handoff_nested_evidence(self):
        module = _module(self)
        cases = []
        unexpected = v2_game_artifact()
        unexpected["calibration_evidence"]["handoff"]["home"][
            "evidence"
        ] = {"unexpected": True}
        cases.append(unexpected)
        missing = v2_game_artifact()
        missing["calibration_evidence"]["handoff"]["home"][
            "evidence"
        ].pop("candidate_pair")
        cases.append(missing)
        boolean = v2_game_artifact()
        boolean["calibration_evidence"]["handoff"]["home"][
            "evidence"
        ]["completed_innings"] = True
        cases.append(boolean)
        out_of_range = v2_game_artifact()
        out_of_range["calibration_evidence"]["handoff"]["home"][
            "evidence"
        ]["base_bridge_mean_runs"] = 31.0
        cases.append(out_of_range)

        for artifact in cases:
            with self.subTest(artifact=artifact):
                with self.assertRaisesRegex(ValueError, "handoff.*evidence|handoff"):
                    module.normalize_live_game_artifact(
                        artifact,
                        expected_lineage=expected_lineage(),
                        max_age_days=30,
                    )

    def test_v2_reader_wraps_enormous_handoff_numeric_as_value_error(self):
        module = _module(self)
        artifact = v2_game_artifact()
        artifact["calibration_evidence"]["handoff"]["home"]["evidence"][
            "base_bridge_mean_runs"
        ] = 10**10000

        with self.assertRaisesRegex(ValueError, "base_bridge_mean_runs"):
            _normalize_v2(module, artifact)

    def test_v2_reader_rejects_enormous_max_age_as_value_error(self):
        module = _module(self)

        with self.assertRaisesRegex(ValueError, "max_age_days"):
            module.normalize_live_game_artifact(
                v2_game_artifact(),
                expected_lineage=expected_lineage(),
                max_age_days=10**20,
            )

    def test_component_decisions_advance_independently(self):
        module = _module(self)
        manifest = acceptance_manifest()

        lifecycle = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=None,
            expected=expected_lineage(),
        )

        self.assertEqual(lifecycle["states"], {
            "first_five": "replay_accepted",
            "handoff": "legacy_uncalibrated",
            "run_conversion": "legacy_uncalibrated",
        })
        self.assertEqual(lifecycle["combined_replay_decision"], "deferred")
        self.assertEqual(lifecycle["acceptance_sha256"], manifest["sha256"])

    def test_shadow_monitoring_requires_separate_explicit_approval(self):
        module = _module(self)
        manifest = acceptance_manifest()

        replay_only = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=None,
            expected=expected_lineage(),
        )
        approved = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=approval_manifest(manifest["sha256"]),
            expected=expected_lineage(),
        )

        self.assertEqual(replay_only["states"]["first_five"], "replay_accepted")
        self.assertEqual(approved["states"]["first_five"], "shadow_monitoring")

    def test_approval_can_clear_only_first_five_with_exact_user_marker(self):
        module = _module(self)
        manifest = acceptance_manifest(
            first_five="passed", handoff="passed", run_conversion="passed"
        )
        wrong_component = approval_manifest(manifest["sha256"])
        wrong_component["approved_components"] = ["handoff"]
        _seal(wrong_component)
        forged_actor = approval_manifest(manifest["sha256"])
        forged_actor["approved_by"] = "attacker"
        _seal(forged_actor)

        for approval in (wrong_component, forged_actor):
            with self.subTest(approval=approval):
                with self.assertRaises(ValueError):
                    module.resolve_calibration_lifecycle(
                        acceptance=manifest,
                        approval=approval,
                        expected=expected_lineage(),
                    )

    def test_every_acceptance_lineage_binding_and_checksum_is_forgery_safe(self):
        module = _module(self)
        fields = (
            "config_sha256",
            "baseline_sha256",
            "cohort_sha256",
            "compiler_commit",
            "simulator_commit",
            "model_revision",
            "evaluator_schema_version",
        )
        for field in fields:
            with self.subTest(field=field):
                forged = acceptance_manifest()
                forged[field] = "forged"
                _seal(forged)
                with self.assertRaisesRegex(ValueError, field):
                    module.validate_acceptance_manifest(
                        forged, expected=expected_lineage()
                    )

        forged = acceptance_manifest()
        forged["decisions"]["first_five"]["artifact_sha256"] = SHA_F
        _seal(forged)
        with self.assertRaisesRegex(ValueError, "first_five"):
            module.validate_acceptance_manifest(
                forged, expected=expected_lineage()
            )

        forged = acceptance_manifest()
        forged["sha256"] = SHA_F
        with self.assertRaisesRegex(ValueError, "checksum"):
            module.validate_acceptance_manifest(
                forged, expected=expected_lineage()
            )

    def test_acceptance_and_approval_are_closed_strict_finite_contracts(self):
        module = _module(self)
        cases = []
        unknown = acceptance_manifest()
        unknown["unknown"] = 1
        cases.append(unknown)
        boolean = acceptance_manifest()
        boolean["decisions"]["first_five"]["metrics_sha256"] = True
        _seal(boolean)
        cases.append(boolean)
        nonfinite = acceptance_manifest()
        nonfinite["decisions"]["first_five"]["metrics_sha256"] = math.inf
        cases.append(nonfinite)
        for manifest in cases:
            with self.subTest(manifest=manifest):
                with self.assertRaises(ValueError):
                    module.validate_acceptance_manifest(
                        manifest, expected=expected_lineage()
                    )

        accepted = acceptance_manifest()
        approval = approval_manifest(SHA_F)
        with self.assertRaisesRegex(ValueError, "acceptance_sha256"):
            module.validate_approval_manifest(
                approval,
                acceptance_sha256=accepted["sha256"],
                acceptance_created_at=accepted["created_at"],
            )

    def test_promotion_is_only_a_delegated_explicit_policy_result(self):
        module = _module(self)
        manifest = acceptance_manifest(
            handoff="passed", run_conversion="passed"
        )

        lifecycle = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=approval_manifest(manifest["sha256"]),
            expected=expected_lineage(),
            promotion_eligible={"first_five": True},
        )

        self.assertEqual(lifecycle["states"]["first_five"], "promotion_eligible")
        self.assertEqual(lifecycle["states"]["handoff"], "replay_accepted")
        self.assertEqual(lifecycle["states"]["run_conversion"], "replay_accepted")

        with self.assertRaisesRegex(ValueError, "shadow monitoring"):
            module.resolve_calibration_lifecycle(
                acceptance=manifest,
                approval=None,
                expected=expected_lineage(),
                promotion_eligible={"first_five": True},
            )

    def test_v1_reader_preserves_schema_without_silent_upgrade(self):
        module = _module(self)
        original = {
            "schema_version": "v2-live-game.v1",
            "game_id": "20260721-AWAY-HOME-01",
            "game_date": "2026-07-21",
            "status": "projected",
            "market_status": "available",
        }

        normalized = module.normalize_live_game_artifact(original)

        self.assertEqual(normalized["schema_version"], "v2-live-game.v1")
        self.assertEqual(normalized["source_schema_version"], "v2-live-game.v1")
        self.assertEqual(
            {key: normalized[key] for key in original}, original
        )

    def test_v2_reader_rejects_missing_lineage_unknown_keys_and_bool_numbers(self):
        module = _module(self)
        missing = v2_game_artifact()
        missing.pop("calibration_lineage")
        unknown = v2_game_artifact()
        unknown["unknown"] = True
        boolean = v2_game_artifact()
        boolean["calibration_evidence"]["first_five"]["effective_share"] = True

        for value in (missing, unknown, boolean):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _normalize_v2(module, value)

    def test_v2_reader_rederives_persisted_lifecycle_before_trusting_it(self):
        module = _module(self)
        forged_projection = v2_game_artifact()
        forged_projection["calibration_lifecycle"]["states"][
            "first_five"
        ] = "shadow_monitoring"
        forged_proof = v2_game_artifact()
        forged_proof["priority_context"]["calibration_lifecycle"]["states"][
            "first_five"
        ] = "shadow_monitoring"

        for value in (forged_projection, forged_proof):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _normalize_v2(module, value)

    def test_v2_reader_rejects_incomplete_unavailable_conversion_gate(self):
        module = _module(self)
        incomplete = v2_game_artifact()
        incomplete["calibration_evidence"]["run_conversion"].pop("away")

        with self.assertRaisesRegex(ValueError, "run-conversion"):
            _normalize_v2(module, incomplete)

    def test_v2_reader_rejects_incomplete_sources_and_post_pitch_evidence(self):
        module = _module(self)
        incomplete = v2_game_artifact()
        incomplete["calibration_lineage"]["source_sha256"] = [SHA_A]
        late = v2_game_artifact()
        late["provenance"]["source_timestamps"]["sources"][SHA_A][
            "captured_at"
        ] = "2026-07-21T18:30:00+09:00"

        for value, message in ((incomplete, "source"), (late, "first pitch")):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    _normalize_v2(module, value)

    def test_v2_reader_rejects_synchronized_source_deletion(self):
        module = _module(self)
        artifact = v2_game_artifact()
        artifact["provenance"]["source_hashes"] = [SHA_A]
        artifact["calibration_lineage"]["source_sha256"] = [SHA_A]

        with self.assertRaisesRegex(ValueError, "source"):
            _normalize_v2(module, artifact)

    def test_v2_reader_rejects_empty_source_timestamps(self):
        module = _module(self)
        artifact = v2_game_artifact()
        artifact["provenance"]["source_timestamps"] = {}

        with self.assertRaisesRegex(ValueError, "source.*timestamp"):
            _normalize_v2(module, artifact)

    def test_v2_reader_rejects_unbound_handoff_and_projection_checksum(self):
        module = _module(self)
        missing_handoff = v2_game_artifact()
        missing_handoff["calibration_evidence"]["handoff"]["home"] = {}
        wrong_handoff_hash = v2_game_artifact()
        wrong_handoff_hash["calibration_evidence"]["handoff"]["away"][
            "artifact_sha256"
        ] = SHA_C
        forged_projection = v2_game_artifact()
        forged_projection["baseball_projection"] = {"forged": True}

        for value, message in (
            (missing_handoff, "handoff"),
            (wrong_handoff_hash, "handoff"),
            (forged_projection, "checksum"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    _normalize_v2(module, value)

    def test_v2_reader_rejects_unavailable_gate_for_accepted_conversion(self):
        module = _module(self)
        artifact = v2_game_artifact()
        manifest = acceptance_manifest(
            first_five="deferred", handoff="passed", run_conversion="passed"
        )
        proof = module.resolve_calibration_lifecycle(
            acceptance=manifest,
            approval=None,
            expected=expected_lineage(),
        )
        artifact["priority_context"]["calibration_lifecycle"] = proof
        artifact["calibration_lifecycle"] = module.compact_lifecycle(
            proof,
            expected=expected_lineage(),
            scheduled_first_pitch=artifact["scheduled_first_pitch"],
            max_age_days=30,
        )
        artifact["calibration_lineage"]["acceptance_sha256"] = manifest["sha256"]
        artifact["calibration_lineage"]["artifact_sha256"][
            "run_conversion"
        ] = SHA_C

        with self.assertRaisesRegex(ValueError, "run-conversion"):
            _normalize_v2(module, artifact)

    def test_v2_slate_requires_exact_hash_and_schema_bound_game_rows(self):
        module = _module(self)
        base = {
            "schema_version": "v2-live-slate.v2",
            "game_date": "2026-07-21",
            "mode": "replay",
            "artifact_root": "/tmp/live",
            "projected": 1,
            "blocked": 0,
            "market_partial": 0,
            "counts": {"projected": 1, "blocked": 0, "market_partial": 0},
            "games": {
                "20260721-AWAY-HOME-01": {
                    "game_id": "20260721-AWAY-HOME-01",
                    "status": "projected",
                    "market_status": "available",
                    "prospective_eligible": True,
                    "artifact_path": (
                        "/tmp/live/2026-07-21/"
                        "20260721-AWAY-HOME-01.json"
                    ),
                    "artifact_hash": SHA_A,
                    "artifact_schema_version": "v2-live-game.v2",
                    "baseball_hash": SHA_B,
                    "draw_hash": SHA_C,
                    "data_quality": {},
                    "shadow": {},
                }
            },
            "shadow": {},
        }
        base["slate_hash"] = _live_hash(base)
        module.normalize_live_slate_artifact(base)

        embedded = deepcopy(base)
        row = embedded["games"]["20260721-AWAY-HOME-01"]
        row.clear()
        row["artifact"] = {"schema_version": "evil"}
        embedded["slate_hash"] = _live_hash(
            {key: value for key, value in embedded.items() if key != "slate_hash"}
        )
        with self.assertRaisesRegex(ValueError, "slate game"):
            module.normalize_live_slate_artifact(embedded)

    def test_v2_slate_rejects_unbound_rows_and_malformed_top_level_values(self):
        module = _module(self)
        base = {
            "schema_version": "v2-live-slate.v2",
            "game_date": "2026-07-21",
            "mode": "replay",
            "artifact_root": "/tmp/live",
            "projected": 0,
            "blocked": 1,
            "market_partial": 0,
            "counts": {"projected": 0, "blocked": 1, "market_partial": 0},
            "games": {
                "20260721-AWAY-HOME-01": {
                    "game_id": "20260721-AWAY-HOME-01",
                    "status": "blocked",
                    "market_status": "not_evaluated",
                    "prospective_eligible": False,
                    "artifact_path": None,
                    "error": {"type": "ValueError", "message": "blocked"},
                    "shadow": {},
                }
            },
            "shadow": {},
        }
        base["slate_hash"] = _live_hash(base)
        with self.assertRaisesRegex(ValueError, "artifact"):
            module.normalize_live_slate_artifact(base)

        projected = deepcopy(base)
        projected.update(
            {
                "projected": 1,
                "blocked": 0,
                "market_partial": 0,
                "counts": {
                    "projected": 1,
                    "blocked": 0,
                    "market_partial": 0,
                },
            }
        )
        row = projected["games"]["20260721-AWAY-HOME-01"]
        row.update(
            {
                "status": "projected",
                "market_status": "available",
                "prospective_eligible": True,
                "artifact_path": (
                    "/tmp/live/2026-07-21/"
                    "20260721-AWAY-HOME-01.json"
                ),
                "artifact_hash": SHA_A,
                "artifact_schema_version": "v2-live-game.v2",
                "baseball_hash": SHA_B,
                "draw_hash": SHA_C,
                "data_quality": {},
            }
        )
        row.pop("error")
        cases = (
            ("game_date", True),
            ("game_date", "2026-7-21"),
            ("mode", True),
            ("mode", "invalid"),
            ("artifact_root", True),
            ("artifact_root", "relative/path"),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                invalid = deepcopy(projected)
                invalid[field] = value
                invalid["slate_hash"] = _live_hash(
                    {
                        key: item
                        for key, item in invalid.items()
                        if key != "slate_hash"
                    }
                )
                with self.assertRaises(ValueError):
                    module.normalize_live_slate_artifact(invalid)

        invalid_market = deepcopy(projected)
        invalid_market["games"]["20260721-AWAY-HOME-01"][
            "market_status"
        ] = True
        invalid_market["market_partial"] = 1
        invalid_market["counts"]["market_partial"] = 1
        invalid_market["slate_hash"] = _live_hash(
            {
                key: item
                for key, item in invalid_market.items()
                if key != "slate_hash"
            }
        )
        with self.assertRaisesRegex(ValueError, "market status"):
            module.normalize_live_slate_artifact(invalid_market)

    def test_hostile_mapping_iteration_is_a_domain_error(self):
        module = _module(self)

        class HostileItems(Mapping):
            def __getitem__(self, key):
                raise RuntimeError("hostile")

            def __iter__(self):
                raise RuntimeError("hostile")

            def __len__(self):
                return 1

            def items(self):
                def rows():
                    yield "safe", 1
                    raise RuntimeError("hostile")

                return rows()

        with self.assertRaisesRegex(ValueError, "materialized"):
            module.canonical_json_bytes(HostileItems())


if __name__ == "__main__":
    unittest.main()
