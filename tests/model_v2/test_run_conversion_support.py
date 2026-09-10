from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import unittest

from analysis_tools.model_v2.calibration_data import ConversionSupportTrainingRow
from analysis_tools.model_v2.run_conversion_support import (
    RUN_CONVERSION_COMPONENTS,
    build_run_conversion_gate,
    calibration_builder_revision,
    fit_run_conversion_support,
    load_run_conversion_support,
    normalize_run_conversion_gate,
)
from analysis_tools.model_v2.training_data import (
    EvidenceReference,
    ResponseEvidenceReference,
    ResponseFeature,
    TeamGameFeatures,
    TeamGameLabels,
    TeamGameSegmentRow,
)


KST = timezone(timedelta(hours=9))
SOURCE_A = "sha256:" + "1" * 64
SOURCE_B = "sha256:" + "2" * 64


def _seal(payload):
    value = deepcopy(payload)
    value.pop("sha256", None)
    encoded = json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    payload["sha256"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return payload


def artifact(**updates):
    value = {
        "schema_version": "run-conversion-support.v1",
        "created_at": "2026-09-09T12:00:00+09:00",
        "training_start": "2024-03-01",
        "training_end": "2025-12-31",
        "source_sha256": ["sha256:" + "1" * 64],
        "eligible_rows": 90,
        "forward_fold_count": 3,
        "target_definition": "realized_run_conversion_above_pregame_baseline",
        "feature_names": list(RUN_CONVERSION_COMPONENTS),
        "component_weights": {
            "traffic_lift": 0.16,
            "damage_lift": 0.18,
            "conversion_lift": 0.20,
            "top_six_extra_base_hit_density": 0.14,
            "top_six_adjacency": 0.10,
            "ground_ball_double_play_exposure": -0.10,
            "runner_advancement": 0.12,
        },
        "confidence_weights": {
            **{name: 0.10 for name in RUN_CONVERSION_COMPONENTS},
            "visual_coverage": 0.15,
            "effective_plate_appearances": 0.15,
        },
        "opportunity_scales": {
            **{name: 100.0 for name in RUN_CONVERSION_COMPONENTS},
            "top_six_adjacency": 5.0,
            "visual_coverage": 7.0,
            "effective_plate_appearances": 100.0,
        },
        "activation_threshold": 0.01,
        "support_threshold": -0.25,
        "minimum_confidence": 0.45,
        "implementation_revision": calibration_builder_revision(
            require_clean=False
        ),
        "seed": 20260714,
    }
    value.update(updates)
    return _seal(value)


def component(value, *, opportunities=100, prior=0.0, observed=True, eligible=True):
    return {
        "value": value,
        "opportunities": opportunities,
        "prior": prior,
        "observed": observed,
        "eligible": eligible,
    }


def side_evidence(**component_updates):
    components = {
        "traffic_lift": component(0.04),
        "damage_lift": component(0.03),
        "conversion_lift": component(0.02),
        "top_six_extra_base_hit_density": component(0.13, prior=0.08),
        "top_six_adjacency": {
            "connected_pairs": 4,
            "lineup_break_count": 1,
            "opportunities": 5,
            "prior": 0.5,
            "observed": True,
            "eligible": True,
        },
        "ground_ball_double_play_exposure": component(0.06, prior=0.08),
        "runner_advancement": component(0.55, prior=0.45),
    }
    components.update(component_updates)
    return {
        "components": components,
        "coverage": {
            "visual_players": 7,
            "lineup_size": 9,
            "effective_plate_appearances": 300,
        },
    }


class RunConversionGateContractTest(unittest.TestCase):
    def test_available_gate_has_exact_v2_shape(self):
        result = build_run_conversion_gate(
            side_evidence(), side_evidence(), artifact()
        )

        self.assertEqual(
            set(result),
            {
                "schema_version",
                "status",
                "reason",
                "home",
                "away",
                "aggregation_policy",
            },
        )
        self.assertEqual(result["schema_version"], "run-conversion-gate.v2")
        self.assertEqual(result["status"], "available")
        self.assertIsNone(result["reason"])
        self.assertEqual(
            result["aggregation_policy"],
            {
                "full_game_side": "selected_team",
                "full_game_handicap": "displayed_selected_team",
                "first_five_handicap": "displayed_selected_team",
                "full_game_total_over": "any_active_team_supported",
                "first_five_total_over": "any_active_team_supported",
                "total_under": "not_applicable",
            },
        )
        for side in ("home", "away"):
            self.assertEqual(
                set(result[side]),
                {
                    "response_active",
                    "supported",
                    "conversion_support_score",
                    "confidence",
                    "activation_threshold",
                    "support_threshold",
                    "components",
                    "coverage",
                },
            )
            self.assertEqual(set(result[side]["components"]), set(RUN_CONVERSION_COMPONENTS))
            self.assertEqual(
                set(result[side]["coverage"]),
                {"visual_players", "lineup_size", "effective_plate_appearances"},
            )

    def test_missing_artifact_preserves_raw_evidence_and_fails_closed(self):
        evidence = side_evidence(
            runner_advancement=component(
                None,
                opportunities=0,
                prior=0.45,
                observed=False,
                eligible=False,
            )
        )

        result = build_run_conversion_gate(evidence, evidence, None)

        self.assertEqual(result["status"], "artifact_unavailable")
        self.assertEqual(
            result["reason"], "run_conversion_support_artifact_unavailable"
        )
        for side in ("home", "away"):
            self.assertTrue(result[side]["response_active"])
            self.assertFalse(result[side]["supported"])
            self.assertEqual(result[side]["confidence"], 0.0)
            self.assertIsNone(result[side]["conversion_support_score"])
            self.assertIsNone(result[side]["activation_threshold"])
            self.assertIsNone(result[side]["support_threshold"])
            self.assertEqual(result[side]["components"], evidence["components"])
            self.assertEqual(result[side]["coverage"], evidence["coverage"])

    def test_only_eligible_visual_lifts_can_activate_available_gate(self):
        inactive = side_evidence(
            traffic_lift=component(0.50, eligible=False),
            damage_lift=component(0.50, eligible=False),
            conversion_lift=component(0.50, eligible=False),
            top_six_extra_base_hit_density=component(0.90, prior=0.01),
            ground_ball_double_play_exposure=component(0.0, prior=0.90),
            runner_advancement=component(0.99, prior=0.01),
        )
        inactive["components"]["top_six_adjacency"].update(
            connected_pairs=5, lineup_break_count=0
        )
        result = build_run_conversion_gate(inactive, inactive, artifact())
        self.assertFalse(result["home"]["response_active"])

        low_coverage = side_evidence()
        low_coverage["coverage"]["visual_players"] = 6
        result = build_run_conversion_gate(low_coverage, low_coverage, artifact())
        self.assertFalse(result["home"]["response_active"])

        active = side_evidence(
            traffic_lift=component(0.01),
            damage_lift=component(0.0),
            conversion_lift=component(-0.01),
        )
        result = build_run_conversion_gate(active, active, artifact())
        self.assertTrue(result["home"]["response_active"])

    def test_missing_component_lowers_confidence_and_is_not_favorable_zero(self):
        complete = build_run_conversion_gate(
            side_evidence(), side_evidence(), artifact()
        )["home"]
        missing_evidence = side_evidence(
            runner_advancement=component(
                None,
                opportunities=0,
                prior=0.45,
                observed=False,
                eligible=False,
            )
        )
        missing = build_run_conversion_gate(
            missing_evidence, missing_evidence, artifact()
        )["home"]
        self.assertLess(missing["confidence"], complete["confidence"])
        self.assertIsNone(missing["components"]["runner_advancement"]["value"])

    def test_evidence_rejects_unknown_missing_nonfinite_bool_and_incoherent_counts(self):
        cases = []
        unknown = side_evidence()
        unknown["unexpected"] = 1
        cases.append(unknown)
        missing = side_evidence()
        del missing["coverage"]
        cases.append(missing)
        nonfinite = side_evidence()
        nonfinite["components"]["traffic_lift"]["value"] = math.nan
        cases.append(nonfinite)
        boolean = side_evidence()
        boolean["components"]["traffic_lift"]["opportunities"] = True
        cases.append(boolean)
        huge = side_evidence()
        huge["coverage"]["effective_plate_appearances"] = 10**10000
        cases.append(huge)
        incoherent = side_evidence()
        incoherent["components"]["top_six_adjacency"]["connected_pairs"] = 3
        cases.append(incoherent)
        zero_sample_value = side_evidence()
        zero_sample_value["components"]["traffic_lift"].update(
            opportunities=0,
            observed=False,
            eligible=False,
        )
        cases.append(zero_sample_value)
        negative_rate = side_evidence()
        negative_rate["components"]["runner_advancement"]["value"] = -0.01
        cases.append(negative_rate)

        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                build_run_conversion_gate(value, side_evidence(), artifact())

    def test_direct_artifact_requires_current_builder_revision(self):
        stale = artifact(implementation_revision="a" * 40)

        with self.assertRaisesRegex(ValueError, "current builder"):
            build_run_conversion_gate(
                side_evidence(), side_evidence(), stale
            )

    def test_historical_boolean_gate_is_read_only_v1_compatibility(self):
        normalized = normalize_run_conversion_gate(
            {"home": True, "away": False}
        )

        self.assertEqual(normalized["schema_version"], "run-conversion-gate.v1")
        self.assertTrue(normalized["home"]["supported"])
        self.assertFalse(normalized["away"]["supported"])


def training_pair(index, *, game_date=None, validation=False, run_delta=0):
    if game_date is None:
        game_date = date(2024, 3, 1) + timedelta(days=index * 14)
    first_pitch = datetime.combine(game_date, datetime.min.time(), KST) + timedelta(hours=18)
    game_id = f"{game_date:%Y%m%d}-LG-HH"
    response = 0.245 + (index % 9) * 0.008
    prior_traffic = 420 + index
    prior_runs = 88 + index // 3
    actual_traffic = 8 + index % 5
    actual_runs = max(0, 1 + (index % 4) + run_delta)
    conversion = ConversionSupportTrainingRow(
        schema_version="conversion-support-training-row.v1",
        game_id=game_id,
        game_date=game_date,
        scheduled_first_pitch=first_pitch,
        source_sha256=(SOURCE_A,),
        feature_as_of=first_pitch - timedelta(hours=1),
        label_as_of=first_pitch + timedelta(hours=5),
        exclusion_reasons=(),
        batting_team_id="LG",
        lineup_player_ids=tuple(f"LG-H{slot}" for slot in range(1, 10)),
        top_six_extra_base_hit_density=0.07 + (index % 6) * 0.015,
        top_six_extra_base_hit_opportunities=120 + index,
        top_six_connected_pairs=index % 6,
        top_six_lineup_break_count=5 - index % 6,
        top_six_adjacency_opportunities=5,
        ground_ball_double_play_rate=0.04 + (index % 5) * 0.012,
        ground_ball_double_play_opportunities=90 + index,
        runner_advancement_rate=0.38 + (index % 7) * 0.055,
        runner_advancement_opportunities=80 + index,
        visual_players=7 + index % 3,
        lineup_size=9,
        effective_plate_appearances=180 + index,
    )
    base = TeamGameSegmentRow(
        schema_version="team-game-segment.v3",
        row_family="team-game-segment",
        natural_key=f"{game_id}:LG:full_game",
        game_id=game_id,
        team_id="LG",
        player_id=None,
        source_player_id=None,
        segment_id="full_game",
        id_mapping_contract="canonical-kbo-player-id-v1",
        game_date=game_date,
        scheduled_first_pitch=first_pitch,
        feature_as_of=first_pitch - timedelta(hours=2),
        label_available_at=first_pitch + timedelta(hours=5),
        source_hashes=(SOURCE_B,),
        feature_schema_hash=SOURCE_B,
        regular_season=True,
        completion_status="final",
        features=TeamGameFeatures(
            prior_games=50,
            prior_traffic=prior_traffic,
            prior_runs=prior_runs,
            prior_evidence=EvidenceReference(None, 50),
            pitch_responses=(ResponseFeature("fastball", 100 + index, response),),
            velocity_responses=(ResponseFeature("140-149", 90 + index, response - 0.005),),
            pitch_response_quality="source_backed",
            pitch_response_unavailable_reason=None,
            pitch_response_evidence=ResponseEvidenceReference(None, 190 + index * 2),
            pitch_response_event_count=190 + index * 2,
        ),
        labels=TeamGameLabels(
            traffic=actual_traffic,
            hits=max(1, actual_traffic - 3),
            walks=2,
            hit_by_pitch=1,
            extra_base_hits=index % 4,
            home_runs=index % 2,
            gdp=index % 3,
            lob=5,
            runs=actual_runs,
            re_observations=(),
        ),
    )
    return conversion, base


class RunConversionFitTest(unittest.TestCase):
    def training_rows(self):
        rows = []
        for index in range(48):
            rows.extend(training_pair(index))
        return tuple(rows)

    def test_fit_is_exact_deterministic_and_training_only(self):
        revision = calibration_builder_revision(require_clean=False)
        rows = self.training_rows()
        artifact_one = fit_run_conversion_support(
            rows, revision=revision, seed=20260714
        )
        artifact_two = fit_run_conversion_support(
            tuple(reversed(rows)), revision=revision, seed=20260714
        )
        self.assertEqual(artifact_one, artifact_two)
        self.assertEqual(set(artifact_one), {
            "schema_version", "created_at", "training_start", "training_end",
            "source_sha256", "eligible_rows", "forward_fold_count",
            "target_definition", "feature_names", "component_weights",
            "confidence_weights", "opportunity_scales", "activation_threshold", "support_threshold",
            "minimum_confidence", "implementation_revision", "seed", "sha256",
        })
        self.assertEqual(artifact_one["schema_version"], "run-conversion-support.v1")
        self.assertEqual(artifact_one["forward_fold_count"], 3)
        self.assertEqual(artifact_one["source_sha256"], [SOURCE_A, SOURCE_B])
        self.assertEqual(_seal(deepcopy(artifact_one))["sha256"], artifact_one["sha256"])

        validation_rows = []
        for index in range(4):
            pair = training_pair(
                100 + index,
                game_date=date(2026, 3, 1) + timedelta(days=index),
                run_delta=20,
            )
            validation_rows.extend(pair)
        with_validation = fit_run_conversion_support(
            (*rows, *validation_rows), revision=revision, seed=20260714
        )
        self.assertEqual(artifact_one, with_validation)

    def test_fit_rejects_insufficient_or_unpaired_training_rows(self):
        revision = calibration_builder_revision(require_clean=False)
        rows = self.training_rows()
        with self.assertRaises(ValueError):
            fit_run_conversion_support(rows[:20], revision=revision, seed=1)
        with self.assertRaises(ValueError):
            fit_run_conversion_support(rows[:-1], revision=revision, seed=1)

    def test_strict_loader_rejects_unknown_checksum_future_stale_and_wrong_revision(self):
        revision = calibration_builder_revision(require_clean=False)
        fitted = fit_run_conversion_support(
            self.training_rows(), revision=revision, seed=20260714
        )
        first_pitch = datetime(2027, 1, 1, 18, 30, tzinfo=KST)
        loaded = load_run_conversion_support(
            fitted, scheduled_first_pitch=first_pitch, max_age_days=3650
        )
        self.assertEqual(loaded.sha256, fitted["sha256"])

        invalid = deepcopy(fitted)
        invalid["unknown"] = 1
        with self.assertRaises(ValueError):
            load_run_conversion_support(
                invalid, scheduled_first_pitch=first_pitch, max_age_days=3650
            )
        invalid = deepcopy(fitted)
        invalid["support_threshold"] += 0.1
        with self.assertRaises(ValueError):
            load_run_conversion_support(
                invalid, scheduled_first_pitch=first_pitch, max_age_days=3650
            )
        with self.assertRaisesRegex(ValueError, "future"):
            load_run_conversion_support(
                fitted,
                scheduled_first_pitch=datetime(2024, 1, 1, tzinfo=KST),
                max_age_days=3650,
            )
        with self.assertRaisesRegex(ValueError, "stale"):
            load_run_conversion_support(
                fitted,
                scheduled_first_pitch=datetime(2036, 1, 1, tzinfo=KST),
                max_age_days=1,
            )
        invalid = deepcopy(fitted)
        invalid["implementation_revision"] = "f" * 40
        _seal(invalid)
        with self.assertRaisesRegex(ValueError, "builder"):
            load_run_conversion_support(
                invalid, scheduled_first_pitch=first_pitch, max_age_days=3650
            )


if __name__ == "__main__":
    unittest.main()
