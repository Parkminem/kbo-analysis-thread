from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from unittest.mock import patch

from analysis_tools.model_v2 import run_conversion_support as support_module
from analysis_tools.model_v2 import training_data as training_data_module
from analysis_tools.model_v2.calibration_data import ConversionSupportTrainingRow
from analysis_tools.model_v2.run_conversion_support import (
    RUN_CONVERSION_COMPONENTS,
    RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS,
    RUN_CONVERSION_MODEL_NEUTRAL_PRIORS,
    build_run_conversion_gate,
    calibration_builder_revision,
    fit_run_conversion_support,
    load_run_conversion_support,
    normalize_run_conversion_gate,
)
from analysis_tools.model_v2.live_input import compile_offense
from analysis_tools.model_v2.training_data import (
    EvidenceReference,
    ResponseEvidenceReference,
    ResponseFeature,
    TeamGameFeatures,
    TeamGameLabels,
    TeamGameSegmentRow,
)
from tests.model_v2.live_test_support import (
    batting_cycle,
    final_lineup,
    fitted_priors,
    hitter_profiles,
    live_config,
    visual_players,
)


KST = timezone(timedelta(hours=9))
SOURCE_A = "sha256:" + "1" * 64
SOURCE_B = "sha256:" + "2" * 64
GDP_NEUTRAL_PRIOR = 0.0445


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
            "traffic_lift": 0.28,
            "damage_lift": 0.18,
            "conversion_lift": 0.20,
            "top_six_extra_base_hit_density": 0.14,
            "top_six_adjacency": 0.10,
            "ground_ball_double_play_exposure": -0.10,
            "runner_advancement": 0.0,
        },
        "confidence_weights": {
            **{name: 0.10 for name in RUN_CONVERSION_COMPONENTS},
            "runner_advancement": 0.0,
            "visual_coverage": 0.20,
            "effective_plate_appearances": 0.20,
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
            "prior": RUN_CONVERSION_MODEL_NEUTRAL_PRIORS["top_six_adjacency"],
            "observed": True,
            "eligible": True,
        },
        "ground_ball_double_play_exposure": component(
            0.06,
            prior=GDP_NEUTRAL_PRIOR,
        ),
        "runner_advancement": component(
            None,
            opportunities=0,
            prior=RUN_CONVERSION_MODEL_NEUTRAL_PRIORS["runner_advancement"],
            observed=False,
            eligible=False,
        ),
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
                    "minimum_confidence",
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
        evidence = side_evidence()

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
            self.assertIsNone(result[side]["minimum_confidence"])
            self.assertEqual(result[side]["components"], evidence["components"])
            self.assertEqual(result[side]["coverage"], evidence["coverage"])

    def test_gate_confidence_rejects_boolean_for_both_statuses(self):
        gates = (
            build_run_conversion_gate(
                side_evidence(), side_evidence(), artifact()
            ),
            build_run_conversion_gate(
                side_evidence(), side_evidence(), None
            ),
        )

        for gate in gates:
            for boolean in (False, True):
                hostile = deepcopy(gate)
                hostile["home"]["confidence"] = boolean
                with self.subTest(
                    status=gate["status"], boolean=boolean
                ), self.assertRaises(ValueError):
                    normalize_run_conversion_gate(hostile)

    def test_adjacent_gate_numeric_fields_reject_boolean_values(self):
        gates = (
            build_run_conversion_gate(
                side_evidence(), side_evidence(), artifact()
            ),
            build_run_conversion_gate(
                side_evidence(), side_evidence(), None
            ),
        )

        for gate in gates:
            for field in (
                "conversion_support_score",
                "activation_threshold",
                "support_threshold",
                "minimum_confidence",
            ):
                for boolean in (False, True):
                    hostile = deepcopy(gate)
                    hostile["home"][field] = boolean
                    with self.subTest(
                        status=gate["status"],
                        field=field,
                        boolean=boolean,
                    ), self.assertRaises(ValueError):
                        normalize_run_conversion_gate(hostile)

    def test_available_gate_reader_enforces_fitted_minimum_confidence(self):
        gate = build_run_conversion_gate(
            side_evidence(), side_evidence(), artifact()
        )
        self.assertEqual(gate["home"]["minimum_confidence"], 0.45)

        hostile = deepcopy(gate)
        hostile["home"]["supported"] = True
        hostile["home"]["confidence"] = 0.44
        with self.assertRaisesRegex(ValueError, "support claim"):
            normalize_run_conversion_gate(hostile)

        for invalid in (False, True, -0.01, 1.01, None):
            malformed = deepcopy(gate)
            malformed["home"]["minimum_confidence"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_run_conversion_gate(malformed)

    def test_unavailable_gate_reader_requires_null_minimum_confidence(self):
        gate = build_run_conversion_gate(
            side_evidence(), side_evidence(), None
        )
        self.assertIsNone(gate["home"]["minimum_confidence"])

        for invalid in (False, True, 0.0, 0.5):
            malformed = deepcopy(gate)
            malformed["home"]["minimum_confidence"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_run_conversion_gate(malformed)

    def test_only_eligible_visual_lifts_can_activate_available_gate(self):
        inactive = side_evidence(
            traffic_lift=component(0.50, eligible=False),
            damage_lift=component(0.50, eligible=False),
            conversion_lift=component(0.50, eligible=False),
            top_six_extra_base_hit_density=component(0.90, prior=0.01),
            ground_ball_double_play_exposure=component(0.0, prior=0.90),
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

    def test_missing_observable_component_lowers_confidence_and_is_not_favorable_zero(self):
        complete = build_run_conversion_gate(
            side_evidence(), side_evidence(), artifact()
        )["home"]
        missing_evidence = side_evidence(
            top_six_extra_base_hit_density=component(
                None,
                opportunities=0,
                prior=0.08,
                observed=False,
                eligible=False,
            )
        )
        missing = build_run_conversion_gate(
            missing_evidence, missing_evidence, artifact()
        )["home"]
        self.assertLess(missing["confidence"], complete["confidence"])
        self.assertIsNone(
            missing["components"]["top_six_extra_base_hit_density"]["value"]
        )

    def test_current_v2_rejects_forged_runner_evidence(self):
        gate = build_run_conversion_gate(
            side_evidence(), side_evidence(), artifact()
        )
        forged_components = (
            component(0.55, prior=0.0, observed=True, eligible=False),
            component(0.55, prior=0.0, observed=True, eligible=True),
        )

        for forged_component in forged_components:
            hostile = deepcopy(gate)
            hostile["home"]["components"]["runner_advancement"] = (
                forged_component
            )
            with self.subTest(
                eligible=forged_component["eligible"]
            ), self.assertRaisesRegex(ValueError, "runner_advancement"):
                normalize_run_conversion_gate(hostile)

    def test_live_ground_ball_exposure_uses_frozen_prior_and_negative_direction(self):
        profiles = {}
        for label, rate in (("low", 0.0), ("high", 0.20)):
            profile = hitter_profiles(count=7)
            for player in profile["players"]:
                player["gdp_rate"] = rate
            profiles[label] = profile

        evidence = {
            label: compile_offense(
                final_lineup(),
                profile,
                visual_players(high_response=True),
                batting_cycle(),
                fitted_priors(),
                live_config(),
            ).detail["run_conversion_evidence"]
            for label, profile in profiles.items()
        }
        self.assertEqual(
            RUN_CONVERSION_MODEL_NEUTRAL_PRIORS.get(
                "ground_ball_double_play_exposure"
            ),
            GDP_NEUTRAL_PRIOR,
        )
        prior = GDP_NEUTRAL_PRIOR
        for side in evidence.values():
            self.assertEqual(
                side["components"]["ground_ball_double_play_exposure"]["prior"],
                prior,
            )
        low_value = evidence["low"]["components"][
            "ground_ball_double_play_exposure"
        ]["value"]
        high_value = evidence["high"]["components"][
            "ground_ball_double_play_exposure"
        ]["value"]
        self.assertAlmostEqual(low_value, 0.013)
        self.assertAlmostEqual(high_value, 0.153)
        self.assertLess(low_value, prior)
        self.assertGreater(high_value, prior)

        weights = {name: 0.0 for name in RUN_CONVERSION_COMPONENTS}
        weights["ground_ball_double_play_exposure"] = -1.0
        gdp_artifact = artifact(component_weights=weights)
        low_score = build_run_conversion_gate(
            evidence["low"], evidence["low"], gdp_artifact
        )["home"]["conversion_support_score"]
        high_score = build_run_conversion_gate(
            evidence["high"], evidence["high"], gdp_artifact
        )["home"]["conversion_support_score"]

        self.assertGreater(low_score, 0.0)
        self.assertLess(high_score, 0.0)
        self.assertGreater(low_score, high_score)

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

    def test_checksum_valid_artifacts_require_normalized_directed_weights(self):
        cases = {}
        all_zero = artifact()
        all_zero["component_weights"] = {
            name: 0.0 for name in RUN_CONVERSION_COMPONENTS
        }
        cases["all-zero"] = _seal(all_zero)

        under_normalized = artifact()
        under_normalized["component_weights"]["traffic_lift"] -= 0.01
        cases["under-normalized"] = _seal(under_normalized)

        expected_directions = {
            name: 1.0 for name in RUN_CONVERSION_COMPONENTS
        }
        expected_directions["ground_ball_double_play_exposure"] = -1.0
        for name, direction in expected_directions.items():
            if name == "runner_advancement":
                continue
            wrong = artifact()
            wrong["component_weights"][name] = (
                -abs(wrong["component_weights"][name])
                if direction > 0
                else abs(wrong["component_weights"][name])
            )
            cases[f"wrong-direction:{name}"] = _seal(wrong)

        for label, hostile in cases.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                build_run_conversion_gate(
                    side_evidence(), side_evidence(), hostile
                )

    def test_checksum_valid_artifacts_require_zero_runner_weights(self):
        component_weight = artifact()
        component_weight["component_weights"]["runner_advancement"] = 0.01
        component_weight["component_weights"]["traffic_lift"] -= 0.01
        confidence_weight = artifact()
        confidence_weight["confidence_weights"]["runner_advancement"] = 0.01
        confidence_weight["confidence_weights"]["visual_coverage"] -= 0.01

        for field, hostile in (
            ("component_weights", component_weight),
            ("confidence_weights", confidence_weight),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(
                ValueError, "runner_advancement"
            ):
                build_run_conversion_gate(
                    side_evidence(), side_evidence(), _seal(hostile)
                )

    def test_checksum_valid_artifacts_require_positive_activation_threshold(self):
        for threshold in (0.0, -0.01):
            hostile = artifact(activation_threshold=threshold)
            with self.subTest(threshold=threshold), self.assertRaises(ValueError):
                build_run_conversion_gate(
                    side_evidence(), side_evidence(), hostile
                )

    def test_available_gate_reader_requires_positive_activation_threshold(self):
        gate = build_run_conversion_gate(
            side_evidence(), side_evidence(), artifact()
        )

        for threshold in (0.0, -0.01):
            hostile = deepcopy(gate)
            hostile["home"]["activation_threshold"] = threshold
            with self.subTest(threshold=threshold), self.assertRaisesRegex(
                ValueError, "activation_threshold"
            ):
                normalize_run_conversion_gate(hostile)

    def test_gate_adjacency_is_all_or_none_for_the_top_six(self):
        gate = build_run_conversion_gate(
            side_evidence(), side_evidence(), artifact()
        )
        partial = deepcopy(gate)
        partial["home"]["components"]["top_six_adjacency"].update(
            connected_pairs=1,
            lineup_break_count=0,
            opportunities=1,
            observed=True,
            eligible=True,
        )
        observed_but_ineligible = deepcopy(gate)
        observed_but_ineligible["home"]["components"][
            "top_six_adjacency"
        ]["eligible"] = False

        for label, hostile in (
            ("partial", partial),
            ("observed-but-ineligible", observed_but_ineligible),
        ):
            with self.subTest(label=label), self.assertRaisesRegex(
                ValueError, "top_six_adjacency"
            ):
                normalize_run_conversion_gate(hostile)

    def test_artifact_forward_fold_count_requires_exact_integer_three(self):
        for count in (3.0, True, False):
            with self.subTest(count=count), self.assertRaisesRegex(
                ValueError, "forward_fold_count"
            ):
                build_run_conversion_gate(
                    side_evidence(),
                    side_evidence(),
                    artifact(forward_fold_count=count),
                )

    def test_gate_normalization_materializes_hostile_mapping_once(self):
        class SingleReadMapping(Mapping):
            def __init__(self, values):
                self._values = values
                self._reads = set()

            def __getitem__(self, key):
                if key in self._reads:
                    raise RuntimeError(f"second read: {key}")
                self._reads.add(key)
                return self._values[key]

            def __iter__(self):
                return iter(self._values)

            def __len__(self):
                return len(self._values)

        gate = build_run_conversion_gate(
            side_evidence(), side_evidence(), artifact()
        )

        normalized = normalize_run_conversion_gate(SingleReadMapping(gate))

        self.assertEqual(normalized, gate)

    def test_gate_normalization_wraps_hostile_mapping_errors(self):
        class ExplodingMapping(Mapping):
            def __getitem__(self, _key):
                raise RuntimeError("hostile lookup")

            def __iter__(self):
                raise RuntimeError("hostile iteration")

            def __len__(self):
                return 1

        with self.assertRaisesRegex(ValueError, "materialize"):
            normalize_run_conversion_gate(ExplodingMapping())

    def test_gate_builder_materializes_each_mapping_input_once(self):
        class SingleReadMapping(Mapping):
            def __init__(self, values):
                self._values = values
                self._reads = set()

            def __getitem__(self, key):
                if key in self._reads:
                    raise RuntimeError(f"second read: {key}")
                self._reads.add(key)
                return self._values[key]

            def __iter__(self):
                return iter(self._values)

            def __len__(self):
                return len(self._values)

        for path in ("home", "away", "artifact"):
            inputs = {
                "home": side_evidence(),
                "away": side_evidence(),
                "artifact": artifact(),
            }
            inputs[path] = SingleReadMapping(inputs[path])

            with self.subTest(path=path):
                gate = build_run_conversion_gate(
                    inputs["home"], inputs["away"], inputs["artifact"]
                )
                self.assertEqual(gate["status"], "available")

    def test_gate_builder_wraps_hostile_mapping_errors_for_each_input(self):
        class ExplodingMapping(Mapping):
            def __getitem__(self, _key):
                raise RuntimeError("hostile lookup")

            def __iter__(self):
                raise RuntimeError("hostile iteration")

            def __len__(self):
                return 1

        for path in ("home", "away", "artifact"):
            inputs = {
                "home": side_evidence(),
                "away": side_evidence(),
                "artifact": artifact(),
            }
            inputs[path] = ExplodingMapping()

            with self.subTest(path=path), self.assertRaisesRegex(
                support_module.RunConversionSupportError,
                f"materialize.*{path}",
            ):
                build_run_conversion_gate(
                    inputs["home"], inputs["away"], inputs["artifact"]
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
    traffic_lift = -0.025 + (index % 9) * 0.009
    damage_lift = -0.035 + (index % 7) * 0.014
    conversion_lift = -0.020 + (index % 5) * 0.018
    conversion = ConversionSupportTrainingRow(
        schema_version="conversion-support-training-row.v2",
        game_id=game_id,
        game_date=game_date,
        scheduled_first_pitch=first_pitch,
        source_sha256=(SOURCE_A,),
        feature_as_of=first_pitch - timedelta(hours=1),
        label_as_of=first_pitch + timedelta(hours=5),
        exclusion_reasons=(),
        batting_team_id="LG",
        lineup_player_ids=tuple(f"LG-H{slot}" for slot in range(1, 10)),
        traffic_lift=traffic_lift,
        traffic_lift_opportunities=190 + index * 2,
        damage_lift=damage_lift,
        damage_lift_opportunities=190 + index * 2,
        conversion_lift=conversion_lift,
        conversion_lift_opportunities=190 + index * 2,
        top_six_extra_base_hit_prior=0.055 + (index % 4) * 0.005,
        top_six_adjacency_prior=RUN_CONVERSION_MODEL_NEUTRAL_PRIORS[
            "top_six_adjacency"
        ],
        ground_ball_double_play_prior=GDP_NEUTRAL_PRIOR,
        runner_advancement_prior=None,
        top_six_extra_base_hit_density=0.07 + (index % 6) * 0.015,
        top_six_extra_base_hit_opportunities=24 + index % 6,
        top_six_connected_pairs=index % 6,
        top_six_lineup_break_count=5 - index % 6,
        top_six_adjacency_opportunities=5,
        ground_ball_double_play_rate=0.04 + (index % 5) * 0.012,
        ground_ball_double_play_opportunities=32 + index % 7,
        runner_advancement_rate=None,
        runner_advancement_opportunities=None,
        visual_players=7 + index % 3,
        lineup_size=9,
        effective_plate_appearances=32 + index % 7,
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

    def test_fit_uses_explicit_lifts_not_visual_average_proxies(self):
        revision = calibration_builder_revision(require_clean=False)
        rows = self.training_rows()
        changed = []
        for row in rows:
            if isinstance(row, TeamGameSegmentRow):
                features = replace(
                    row.features,
                    pitch_responses=(ResponseFeature("fastball", 999, 0.990),),
                    velocity_responses=(ResponseFeature("140-149", 999, 0.010),),
                    pitch_response_evidence=ResponseEvidenceReference(None, 1998),
                    pitch_response_event_count=1998,
                )
                row = replace(row, features=features)
            changed.append(row)

        baseline = fit_run_conversion_support(
            rows, revision=revision, seed=20260714
        )
        altered = fit_run_conversion_support(
            tuple(changed), revision=revision, seed=20260714
        )

        self.assertEqual(baseline, altered)

    def test_training_uses_exact_runtime_component_priors(self):
        conversion, base = training_pair(7)

        record = support_module._training_record(conversion, base)

        self.assertEqual(
            record["priors"],
            {
                "traffic_lift": 0.0,
                "damage_lift": 0.0,
                "conversion_lift": 0.0,
                "top_six_extra_base_hit_density": (
                    conversion.top_six_extra_base_hit_prior
                ),
                "top_six_adjacency": conversion.top_six_adjacency_prior,
                "ground_ball_double_play_exposure": GDP_NEUTRAL_PRIOR,
                "runner_advancement": RUN_CONVERSION_MODEL_NEUTRAL_PRIORS[
                    "runner_advancement"
                ],
            },
        )

    def test_offense_only_revision_invalidates_prior_fitted_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module_path = root / "analysis_tools/model_v2/run_conversion_support.py"
            offense_path = root / "analysis_tools/model_v2/offense.py"
            module_path.parent.mkdir(parents=True)
            module_path.write_text("# calibration builder\n", encoding="utf-8")
            offense_path.write_text("# offense v1\n", encoding="utf-8")

            def git(*arguments):
                return subprocess.run(
                    ("git", *arguments),
                    cwd=root,
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout.strip()

            git("init", "-q")
            git("add", ".")
            git(
                "-c", "user.name=Task7 Test",
                "-c", "user.email=task7@example.invalid",
                "commit", "-q", "-m", "baseline builder",
            )
            prior_revision = git("rev-parse", "HEAD")

            with patch.object(support_module, "__file__", str(module_path)):
                fitted = fit_run_conversion_support(
                    self.training_rows(),
                    revision=prior_revision,
                    seed=20260714,
                )
                offense_path.write_text("# offense v2\n", encoding="utf-8")
                git("add", "analysis_tools/model_v2/offense.py")
                git(
                    "-c", "user.name=Task7 Test",
                    "-c", "user.email=task7@example.invalid",
                    "commit", "-q", "-m", "change offense only",
                )

                current_revision = calibration_builder_revision(
                    require_clean=False
                )
                self.assertNotEqual(current_revision, prior_revision)
                with self.assertRaisesRegex(ValueError, "current builder"):
                    build_run_conversion_gate(
                        side_evidence(), side_evidence(), fitted
                    )

    def test_training_rejects_gdp_prior_outside_frozen_live_contract(self):
        conversion, base = training_pair(7)
        hostile = replace(
            conversion,
            ground_ball_double_play_prior=(
                conversion.ground_ball_double_play_prior + 0.01
            ),
        )

        with self.assertRaisesRegex(ValueError, "ground-ball.*prior"):
            support_module._training_record(hostile, base)

    def test_fitted_semantics_change_when_exact_runtime_priors_change(self):
        revision = calibration_builder_revision(require_clean=False)
        rows = self.training_rows()
        changed = []
        conversion_index = 0
        for row in rows:
            if isinstance(row, ConversionSupportTrainingRow):
                row = replace(
                    row,
                    top_six_extra_base_hit_prior=min(
                        1.0,
                        row.top_six_extra_base_hit_prior
                        + 0.02 * (conversion_index % 5),
                    ),
                )
                conversion_index += 1
            changed.append(row)

        baseline = fit_run_conversion_support(
            rows, revision=revision, seed=20260714
        )
        altered = fit_run_conversion_support(
            tuple(changed), revision=revision, seed=20260714
        )

        fitted_fields = (
            "component_weights",
            "activation_threshold",
            "support_threshold",
            "minimum_confidence",
        )
        self.assertNotEqual(
            tuple(baseline[field] for field in fitted_fields),
            tuple(altered[field] for field in fitted_fields),
        )

    def test_forward_validation_labels_participate_without_external_validation_leakage(self):
        revision = calibration_builder_revision(require_clean=False)
        rows = list(self.training_rows())
        changed = list(rows)
        for pair_index in range(36, 48):
            row_index = pair_index * 2 + 1
            base = changed[row_index]
            changed[row_index] = replace(
                base,
                labels=replace(
                    base.labels,
                    runs=min(base.labels.traffic, base.labels.runs + 3),
                ),
            )

        baseline = fit_run_conversion_support(
            tuple(rows), revision=revision, seed=20260714
        )
        altered = fit_run_conversion_support(
            tuple(changed), revision=revision, seed=20260714
        )

        self.assertNotEqual(
            (
                baseline["component_weights"],
                baseline["activation_threshold"],
                baseline["support_threshold"],
                baseline["minimum_confidence"],
            ),
            (
                altered["component_weights"],
                altered["activation_threshold"],
                altered["support_threshold"],
                altered["minimum_confidence"],
            ),
        )

    def test_forward_fold_training_excludes_labels_unavailable_at_its_cutoff(self):
        rows = list(self.training_rows())
        records = support_module._training_records(rows)
        first_validation_pitch = records[12]["scheduled_first_pitch"]
        rows[0] = replace(rows[0], label_as_of=first_validation_pitch)

        delayed_records = support_module._training_records(rows)
        folds = support_module._temporal_folds(delayed_records)

        delayed_identity = delayed_records[0]["identity"]
        self.assertNotIn(
            delayed_identity,
            {row["identity"] for row in folds[0][0]},
        )
        self.assertIn(
            delayed_identity,
            {row["identity"] for row in folds[1][0]},
        )

    def test_seed_deterministically_participates_in_forward_resampling(self):
        revision = calibration_builder_revision(require_clean=False)
        rows = self.training_rows()

        first = fit_run_conversion_support(rows, revision=revision, seed=11)
        repeated = fit_run_conversion_support(rows, revision=revision, seed=11)
        second = fit_run_conversion_support(rows, revision=revision, seed=29)

        self.assertEqual(first, repeated)
        fitted_fields = (
            "component_weights",
            "confidence_weights",
            "opportunity_scales",
            "activation_threshold",
            "support_threshold",
            "minimum_confidence",
        )
        self.assertNotEqual(
            tuple(first[field] for field in fitted_fields),
            tuple(second[field] for field in fitted_fields),
        )

    def test_fit_skips_missing_exact_evidence_but_accepts_runtime_missing_runner(self):
        revision = calibration_builder_revision(require_clean=False)
        rows = list(self.training_rows())
        rows[0] = replace(
            rows[0],
            traffic_lift=None,
            traffic_lift_opportunities=None,
            exclusion_reasons=("missing_traffic_lift",),
        )
        rows[2] = replace(
            rows[2],
            runner_advancement_rate=None,
            runner_advancement_opportunities=None,
            runner_advancement_prior=None,
            exclusion_reasons=(),
        )

        fitted = fit_run_conversion_support(
            tuple(rows), revision=revision, seed=20260714
        )

        self.assertEqual(fitted["eligible_rows"], 47)

    def test_fit_masks_runner_evidence_that_live_cannot_compile(self):
        revision = calibration_builder_revision(require_clean=False)
        rows = self.training_rows()
        with_runner = tuple(
            replace(
                row,
                runner_advancement_rate=0.99,
                runner_advancement_opportunities=999,
                runner_advancement_prior=0.01,
            )
            if isinstance(row, ConversionSupportTrainingRow)
            else row
            for row in rows
        )

        baseline = fit_run_conversion_support(
            rows, revision=revision, seed=20260714
        )
        altered = fit_run_conversion_support(
            with_runner, revision=revision, seed=20260714
        )

        self.assertEqual(baseline, altered)
        self.assertEqual(baseline["component_weights"]["runner_advancement"], 0.0)
        self.assertEqual(baseline["confidence_weights"]["runner_advancement"], 0.0)

    def test_fitting_requires_the_runtime_visual_player_minimum(self):
        conversion, base = training_pair(7)

        self.assertEqual(
            support_module.RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS,
            training_data_module.RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS,
        )
        with self.assertRaisesRegex(ValueError, "Visual coverage"):
            support_module._training_record(
                replace(
                    conversion,
                    visual_players=6,
                    exclusion_reasons=("insufficient_visual_coverage",),
                ),
                base,
            )

        record = support_module._training_record(
            replace(
                conversion,
                visual_players=(
                    support_module.RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS
                ),
            ),
            base,
        )
        self.assertEqual(
            record["visual_players"],
            support_module.RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS,
        )

    def test_fitter_count_bound_is_the_shared_training_row_bound(self):
        conversion, base = training_pair(7)

        bounded = replace(
            conversion,
            traffic_lift_opportunities=(
                training_data_module.RUN_CONVERSION_MAX_COUNT
            ),
        )
        record = support_module._training_record(bounded, base)
        self.assertEqual(
            record["opportunities"]["traffic_lift"],
            training_data_module.RUN_CONVERSION_MAX_COUNT,
        )

    def test_fit_then_live_active_team_can_meet_fitted_confidence_gate(self):
        revision = calibration_builder_revision(require_clean=False)
        fitted = fit_run_conversion_support(
            self.training_rows(), revision=revision, seed=20260714
        )
        compiled = compile_offense(
            final_lineup(),
            hitter_profiles(),
            visual_players(
                count=RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS,
                high_response=True,
            ),
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        side = build_run_conversion_gate(
            compiled.detail["run_conversion_evidence"],
            compiled.detail["run_conversion_evidence"],
            fitted,
        )["home"]

        self.assertTrue(side["response_active"])
        self.assertEqual(
            side["coverage"]["visual_players"],
            RUN_CONVERSION_MINIMUM_VISUAL_PLAYERS,
        )
        self.assertEqual(
            side["minimum_confidence"], fitted["minimum_confidence"]
        )
        self.assertGreaterEqual(side["confidence"], fitted["minimum_confidence"])

    def test_fit_defers_when_exact_lift_exclusions_leave_insufficient_rows(self):
        revision = calibration_builder_revision(require_clean=False)
        rows = []
        for index, row in enumerate(self.training_rows()):
            if isinstance(row, ConversionSupportTrainingRow) and index >= 46:
                row = replace(
                    row,
                    traffic_lift=None,
                    traffic_lift_opportunities=None,
                    exclusion_reasons=("missing_traffic_lift",),
                )
            rows.append(row)

        with self.assertRaisesRegex(ValueError, "requires 24"):
            fit_run_conversion_support(
                tuple(rows), revision=revision, seed=20260714
            )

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
