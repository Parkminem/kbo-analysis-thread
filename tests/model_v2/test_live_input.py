import copy
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime
import hashlib
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import analysis_tools.model_v2.live_input as live_input_module
from analysis_tools.model_v2.live_input import (
    LiveInputError,
    compile_bullpen,
    compile_context,
    compile_live_game,
    compile_offense,
)
from analysis_tools.model_v2.live_sources import (
    FittedArtifactContract,
    LiveSourceBundle,
    LiveSourceManifest,
    LiveSourceReference,
)
from analysis_tools.model_v2.starter import project_live_starter
from analysis_tools.model_v2.simulation import baseball_input_hash, simulate_game
from analysis_tools.model_v2.features import build_recency_features
from analysis_tools.model_v2.first_five_calibration import (
    calibration_builder_revision as first_five_calibration_builder_revision,
)
from tests.model_v2.live_test_support import (
    SHA_A,
    SHA_B,
    SHA_C,
    SHA_D,
    batting_cycle,
    bullpen_profile,
    bundle as baseball_evidence,
    final_lineup,
    fitted_priors,
    game,
    hitter_profiles,
    live_config as _base_live_config,
    repository_config,
    starter_prior_means,
    starter_profile,
    visual_players,
)


FIRST_PITCH = "2026-07-21T18:30:00+09:00"
FIRST_FIVE_REVISION = first_five_calibration_builder_revision(require_clean=False)


def _first_five_artifact(**updates):
    artifact = {
        "schema_version": "first-five-calibration.v1",
        "created_at": "2026-07-20T12:00:00+09:00",
        "training_start": "2024-03-01",
        "training_end": "2025-12-31",
        "source_sha256": [SHA_A],
        "eligible_games": 100,
        "global_first_five_share": 0.50,
        "bootstrap_standard_error": 0.018,
        "calibration_confidence": 0.80,
        "minimum_calibration_confidence": 0.55,
        "park_adjustments": {"SEOUL-01": 0.02},
        "starter_entry_band_adjustments": {
            "early": 0.04,
            **{str(inning): 0.04 for inning in range(1, 10)},
        },
        "shrinkage_strength": 30.0,
        "share_min": 0.45,
        "share_max": 0.55,
        "implementation_revision": FIRST_FIVE_REVISION,
    }
    artifact.update(updates)
    payload = dict(artifact)
    payload.pop("sha256", None)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    artifact["sha256"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return artifact


def _bundle_with_first_five_artifact(root, artifact):
    bundle = _compiled_game_bundle()
    if artifact is not None:
        target = root / "data" / "fitted" / "first-five-calibration-v1.json"
        target.parent.mkdir(parents=True)
        if isinstance(artifact, bytes):
            target.write_bytes(artifact)
        else:
            target.write_text(
                json.dumps(artifact, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
    return replace(bundle, repository_root=root)


def live_config():
    config = _base_live_config()
    config["bullpen_late_tail_variance_weight"] = 0.45
    return config


def _starter_projection(team_id="HOME"):
    return project_live_starter(
        starter_profile(team_id),
        starter_prior_means(),
        40.0,
        {"traffic_rate": 0.34, "damage_rate": 0.39},
    )


def _compiled_game_bundle(
    requested_game=None,
    *,
    generated_at="2026-07-21T17:30:00+09:00",
    evidence_captured_at="2026-07-21T17:15:00+09:00",
    crosswire_home_hitters=False,
    evidence_reference_game_id=None,
    evidence_source_id="evidence",
    evidence_kind="baseball_evidence",
    batting_cycle_as_of=None,
    bullpen_as_of=None,
    hitter_generated_at=None,
    hitter_row_updated_at=None,
    visual_row_captured_at=None,
    reliever_row_as_of=None,
    bullpen_effective_date=None,
    evidence_generated_at=None,
    context_generated_at=None,
    market_generated_at=None,
    context=None,
    context_game_id=None,
    market_thresholds=None,
    market_has_teams=False,
    extra_evidence=False,
    extra_market=False,
    unknown_source=False,
    ignored_source=False,
    evidence_mutator=None,
):
    snapshot = copy.deepcopy(requested_game or game())
    evidence = baseball_evidence()
    snapshot.setdefault(
        "away_starter", copy.deepcopy(evidence["away"]["starter"]["identity"])
    )
    snapshot.setdefault(
        "home_starter", copy.deepcopy(evidence["home"]["starter"]["identity"])
    )
    snapshot["referenced_source_ids"] = [evidence_source_id, "market"]
    final_payload = {
        "schema_version": "kbo-pregame-snapshot.v1",
        "games": [snapshot],
    }
    evidence_payload = {
        "schema_version": "baseball-evidence.v1",
        "game_id": snapshot["game_id"],
        "away_team_id": snapshot["away_team_id"],
        "home_team_id": snapshot["home_team_id"],
        "away": copy.deepcopy(evidence["away"]),
        "home": copy.deepcopy(evidence["home"]),
    }
    if crosswire_home_hitters:
        evidence_payload["home"]["hitters"]["team_id"] = "AWAY"
    if batting_cycle_as_of is not None:
        evidence_payload["away"]["batting_cycle"]["as_of"] = batting_cycle_as_of
    if bullpen_as_of is not None:
        evidence_payload["home"]["bullpen"]["as_of"] = bullpen_as_of
    if hitter_generated_at is not None:
        evidence_payload["away"]["hitters"]["generated_at"] = hitter_generated_at
    if hitter_row_updated_at is not None:
        evidence_payload["away"]["hitters"]["players"][0]["updated_at"] = (
            hitter_row_updated_at
        )
    if visual_row_captured_at is not None:
        evidence_payload["home"]["visual"]["players"][0]["captured_at"] = (
            visual_row_captured_at
        )
    if reliever_row_as_of is not None:
        evidence_payload["away"]["bullpen"]["relievers"][0]["as_of"] = (
            reliever_row_as_of
        )
    if bullpen_effective_date is not None:
        evidence_payload["home"]["bullpen"]["effective_date"] = (
            bullpen_effective_date
        )
    if evidence_generated_at is not None:
        evidence_payload["generated_at"] = evidence_generated_at
    if evidence_mutator is not None:
        evidence_mutator(evidence_payload)

    market_payload = {
        "schema_version": "market-thresholds.v1",
        "game_id": snapshot["game_id"],
        "thresholds": copy.deepcopy(
            snapshot["market"] if market_thresholds is None else market_thresholds
        ),
    }
    if market_has_teams:
        market_payload.update(
            {
                "away": {"team_id": snapshot["away_team_id"]},
                "home": {"team_id": snapshot["home_team_id"]},
            }
        )
    if market_generated_at is not None:
        market_payload["generated_at"] = market_generated_at
    priors = fitted_priors()
    references = {
        "final": LiveSourceReference.model_validate(
            {
                "source_id": "final",
                "kind": "final_snapshot",
                "path": "final.json",
                "sha256": SHA_B,
                "captured_at": datetime.fromisoformat(generated_at),
                "game_id": snapshot["game_id"],
            }
        ),
        evidence_source_id: LiveSourceReference.model_validate(
            {
                "source_id": evidence_source_id,
                "kind": evidence_kind,
                "path": "evidence.json",
                "sha256": SHA_D,
                "captured_at": datetime.fromisoformat(evidence_captured_at),
                "game_id": evidence_reference_game_id or snapshot["game_id"],
            }
        ),
        "market": LiveSourceReference.model_validate(
            {
                "source_id": "market",
                "kind": "market_thresholds",
                "path": "market.json",
                "sha256": SHA_A,
                "captured_at": datetime.fromisoformat(evidence_captured_at),
                "game_id": snapshot["game_id"],
            }
        ),
    }
    payloads = {
        "final": final_payload,
        evidence_source_id: evidence_payload,
        "market": market_payload,
    }
    if context is not None or context_game_id is not None:
        snapshot["referenced_source_ids"].append("context")
        references["context"] = LiveSourceReference.model_validate(
            {
                "source_id": "context",
                "kind": "game_context",
                "path": "context.json",
                "sha256": SHA_C,
                "captured_at": datetime.fromisoformat(evidence_captured_at),
                "game_id": snapshot["game_id"],
            }
        )
        payloads["context"] = {
            "schema_version": "game-context.v1",
            "game_id": context_game_id or snapshot["game_id"],
            "away_team_id": snapshot["away_team_id"],
            "home_team_id": snapshot["home_team_id"],
            "context": copy.deepcopy(context or {"venue_id": "SEOUL-01"}),
        }
        if context_generated_at is not None:
            payloads["context"]["generated_at"] = context_generated_at
    if extra_evidence:
        snapshot["referenced_source_ids"].append("evidence-copy")
        references["evidence-copy"] = LiveSourceReference.model_validate(
            {
                "source_id": "evidence-copy",
                "kind": "baseball_evidence",
                "path": "evidence-copy.json",
                "sha256": SHA_D,
                "captured_at": datetime.fromisoformat(evidence_captured_at),
                "game_id": snapshot["game_id"],
            }
        )
        payloads["evidence-copy"] = copy.deepcopy(evidence_payload)
    if extra_market:
        snapshot["referenced_source_ids"].append("market-copy")
        references["market-copy"] = LiveSourceReference.model_validate(
            {
                "source_id": "market-copy",
                "kind": "market_thresholds",
                "path": "market-copy.json",
                "sha256": SHA_A,
                "captured_at": datetime.fromisoformat(evidence_captured_at),
                "game_id": snapshot["game_id"],
            }
        )
        payloads["market-copy"] = copy.deepcopy(market_payload)
    if unknown_source:
        snapshot["referenced_source_ids"].append("unknown")
        references["unknown"] = LiveSourceReference.model_validate(
            {
                "source_id": "unknown",
                "kind": "unknown_lane",
                "path": "unknown.json",
                "sha256": SHA_C,
                "captured_at": datetime.fromisoformat(evidence_captured_at),
                "game_id": snapshot["game_id"],
            }
        )
        payloads["unknown"] = {"game_id": snapshot["game_id"]}
    if ignored_source:
        references["ignored"] = LiveSourceReference.model_validate(
            {
                "source_id": "ignored",
                "kind": "ignored_source",
                "path": "ignored.json",
                "sha256": SHA_C,
                "captured_at": datetime.fromisoformat(evidence_captured_at),
                "game_id": snapshot["game_id"],
            }
        )
        payloads["ignored"] = {
            "game_id": snapshot["game_id"],
            "updated_at": "2026-07-21T20:00:00+09:00",
        }
    manifest = LiveSourceManifest.model_validate(
        {
            "schema_version": "live-source-manifest.v1",
            "game_date": date.fromisoformat(snapshot["game_date"]),
            "generated_at": datetime.fromisoformat(generated_at),
            "phase": "FINAL",
            "final_snapshot_source_id": "final",
            "fitted_contract": FittedArtifactContract(
                feature_schema_hash=SHA_A,
                parameter_hash=priors.parameter_hash,
                fitted_artifact_hash=SHA_C,
            ),
            "sources": tuple(references.values()),
        }
    )
    return LiveSourceBundle(
        manifest=manifest,
        repository_root=Path(".").resolve(),
        references=references,
        payloads=payloads,
    )


def _multigame_compiled_bundle(
    *,
    duplicate_evidence=False,
    evidence_bundle_schema="baseball-evidence-bundle.v1",
    missing_market=False,
    nested_synthetic_decoy=False,
    visual_home_team_id="HOME",
):
    base = _compiled_game_bundle()
    payloads = {
        source_id: base.payload(source_id) for source_id in base.references
    }
    snapshot = payloads["final"]["games"][0]
    snapshot["referenced_source_ids"].append("visual")
    decoy_snapshot = copy.deepcopy(snapshot)
    decoy_snapshot["game_id"] = "20260721-DECOY-GAME-01"
    payloads["final"]["games"].insert(0, decoy_snapshot)

    evidence = payloads["evidence"]
    visual = {
        "schema_version": "visual-response.v1",
        "game_id": evidence["game_id"],
        "away_team_id": evidence["away_team_id"],
        "home_team_id": evidence["home_team_id"],
        "away": evidence["away"].pop("visual"),
        "home": evidence["home"].pop("visual"),
    }
    visual["away"]["players"][0]["captured_at"] = (
        "2026-07-21T17:10:00+09:00"
    )
    visual["home"]["team_id"] = visual_home_team_id

    def bundled(schema_version, row, *, duplicate=False, missing=False):
        decoy = copy.deepcopy(row)
        decoy["game_id"] = "20260721-DECOY-GAME-01"
        rows = [decoy]
        if not missing:
            rows.append(copy.deepcopy(row))
        if duplicate:
            rows.append(copy.deepcopy(row))
        return {"schema_version": schema_version, "games": rows}

    payloads["evidence"] = bundled(
        evidence_bundle_schema,
        evidence,
        duplicate=duplicate_evidence,
    )
    if nested_synthetic_decoy:
        payloads["evidence"]["games"][0]["away"]["hitters"]["players"][0][
            "fixture_profile"
        ] = "synthetic-minimum-v1"
    payloads["market"] = bundled(
        "market-thresholds-bundle.v1",
        payloads["market"],
        missing=missing_market,
    )
    payloads["visual"] = bundled("visual-response-bundle.v1", visual)

    references = dict(base.references)
    for source_id in ("evidence", "market"):
        references[source_id] = references[source_id].model_copy(
            update={"game_id": None}
        )
    references["visual"] = LiveSourceReference.model_validate(
        {
            "source_id": "visual",
            "kind": "visual_response",
            "path": "visual.json",
            "sha256": SHA_C,
            "captured_at": datetime.fromisoformat(
                "2026-07-21T17:15:00+09:00"
            ),
            "game_id": None,
        }
    )
    manifest = base.manifest.model_copy(
        update={"sources": tuple(references.values())}
    )
    return LiveSourceBundle(
        manifest=manifest,
        repository_root=base.repository_root,
        references=references,
        payloads=payloads,
    )


def _with_synthetic_source(bundle, source_id):
    payloads = {
        retained_source_id: bundle.payload(retained_source_id)
        for retained_source_id in bundle.references
    }
    payloads[source_id].update(
        {
            "data_classification": "synthetic-minimum-v1",
            "fixture_profile_contract": {
                "historical_player_rates": False,
                "name": "synthetic-minimum-v1",
            },
            "provenance": {
                "data_classification": "synthetic-minimum-v1",
                "original_source_hashes": {
                    "final_snapshot": "sha256:" + "a" * 64,
                    "visual_response": "sha256:" + "b" * 64,
                },
            },
        }
    )
    return LiveSourceBundle(
        manifest=bundle.manifest,
        repository_root=bundle.repository_root,
        references=bundle.references,
        payloads=payloads,
    )


class _HostileGetMapping(Mapping):
    def __init__(self, values):
        self._values = values

    def __getitem__(self, key):
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def get(self, *_args, **_kwargs):
        raise RuntimeError("hostile get")


class _BrokenMapping(Mapping):
    def __getitem__(self, key):
        raise RuntimeError(f"broken item: {key}")

    def __iter__(self):
        raise RuntimeError("broken iteration")

    def __len__(self):
        return 1


class _TrustedRuntimeProbe:
    pass


def _exception_type_chain(error):
    names = []
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        names.append(type(current).__name__)
        current = current.__cause__
    return names


class LiveOffenseInputTest(unittest.TestCase):
    def test_fitted_runs_per_traffic_sets_live_run_conversion_prior(self):
        priors = fitted_priors()
        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            batting_cycle(),
            priors,
            live_config(),
        )

        labels = priors.label_means["team-game-segment"]
        expected = labels["runs"] / labels["traffic"]
        self.assertAlmostEqual(result.detail["run_conversion_prior"], expected)
        self.assertAlmostEqual(
            result.simulation["conversion_mean"],
            result.detail["lineup_projection"]["full_lineup"][
                "conversion_rate"
            ],
        )
        self.assertGreater(result.simulation["first_five_runs"], 2.0)

    def test_matchup_response_is_owned_once_by_offense(self):
        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            visual_players(high_response=True),
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertGreater(
            result.simulation["damage_mean"],
            result.detail["baseline_damage_mean"],
        )
        self.assertEqual(result.detail["response_owner"], "offense")
        self.assertNotIn(
            "pitch_response_adjustment",
            result.detail["starter_opponent_baseline"],
        )

    def test_seven_profiles_pass_with_neutral_missing_rows_but_six_block(self):
        seven = compile_offense(
            final_lineup(),
            hitter_profiles(count=7),
            {},
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertIn("partial_hitter_profiles:7/9", seven.quality_flags)
        with self.assertRaisesRegex(LiveInputError, "hitter profile coverage"):
            compile_offense(
                final_lineup(),
                hitter_profiles(count=6),
                {},
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )

    def test_id_only_rows_do_not_satisfy_hitter_profile_coverage(self):
        profiles = {
            "players": [
                {"player_id": f"AWAY-H{slot}", "slot": slot}
                for slot in range(1, 10)
            ]
        }

        with self.assertRaisesRegex(LiveInputError, "hitter profile coverage"):
            compile_offense(
                final_lineup(),
                profiles,
                visual_players(high_response=True),
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )

    def test_two_incomplete_profiles_are_neutral_and_not_good_hitters(self):
        profiles = hitter_profiles()
        del profiles["players"][7]["obp"]
        del profiles["players"][8]["expected_pa"]

        result = compile_offense(
            final_lineup(),
            profiles,
            visual_players(high_response=True),
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertIn("partial_hitter_profiles:7/9", result.quality_flags)
        good_ids = {
            row["player_id"]
            for row in result.detail["response_summary"]["good_hitters"]
        }
        self.assertNotIn("AWAY-H8", good_ids)
        self.assertNotIn("AWAY-H9", good_ids)

    def test_two_nonfinite_or_out_of_range_profiles_are_neutral(self):
        profiles = hitter_profiles()
        profiles["players"][7]["obp"] = math.nan
        profiles["players"][7]["slg"] = 1.1
        profiles["players"][8]["expected_pa"] = 10**1000
        profiles["players"][8]["obp"] = math.inf

        result = compile_offense(
            final_lineup(),
            profiles,
            {},
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertIn("partial_hitter_profiles:7/9", result.quality_flags)
        self.assertTrue(
            all(math.isfinite(value) for value in result.simulation.values())
        )

    def test_cycle_uses_one_residual_not_sum_of_nested_windows(self):
        rising = {
            "team_id": "AWAY",
            "overall": {
                "season": {
                    "plate_appearances": 320,
                    "traffic_rate": 0.330,
                    "damage_rate": 0.390,
                },
                "month": {
                    "plate_appearances": 120,
                    "traffic_rate": 0.390,
                    "damage_rate": 0.470,
                },
                "week": {
                    "plate_appearances": 45,
                    "traffic_rate": 0.420,
                    "damage_rate": 0.520,
                },
                "3_day": {
                    "plate_appearances": 12,
                    "traffic_rate": 0.460,
                    "damage_rate": 0.580,
                },
            },
            "opposing_hand": {
                "season": {
                    "plate_appearances": 90,
                    "traffic_rate": 0.350,
                    "damage_rate": 0.410,
                },
                "month": {
                    "plate_appearances": 38,
                    "traffic_rate": 0.430,
                    "damage_rate": 0.540,
                },
                "week": {
                    "plate_appearances": 22,
                    "traffic_rate": 0.470,
                    "damage_rate": 0.610,
                },
            },
        }
        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            rising,
            fitted_priors(),
            live_config(),
        )

        self.assertLessEqual(
            abs(result.detail["cycle"]["traffic_adjustment"]), 0.035
        )
        self.assertLessEqual(
            abs(result.detail["cycle"]["damage_adjustment"]), 0.055
        )
        self.assertEqual(
            result.detail["cycle"]["method"], "single_ewma_residual"
        )
        self.assertFalse(
            result.detail["cycle"]["overall"]["traffic"][
                "three_day_model_eligible"
            ]
        )

    def test_three_day_cold_suppression_is_independent_by_metric_and_scope(self):
        cycle = {
            "overall": {
                "season": {
                    "traffic": {"rate": 0.300, "opportunities": 200},
                    "damage": {"rate": 0.400, "opportunities": 200},
                },
                "older": {
                    "days_ago": 14,
                    "traffic": {"rate": 0.360, "opportunities": 40},
                    "damage": {"rate": 0.340, "opportunities": 40},
                },
                "3_day": {
                    "traffic": {"rate": 0.200, "opportunities": 20},
                    "damage": {"rate": 0.300, "opportunities": 20},
                },
            },
            "opposing_hand": {
                "season": {
                    "traffic": {"rate": 0.320, "opportunities": 100},
                    "damage": {"rate": 0.420, "opportunities": 100},
                },
                "older": {
                    "days_ago": 14,
                    "traffic": {"rate": 0.240, "opportunities": 40},
                    "damage": {"rate": 0.500, "opportunities": 40},
                },
                "3_day": {
                    "traffic": {"rate": 0.220, "opportunities": 20},
                    "damage": {"rate": 0.320, "opportunities": 20},
                },
            },
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            cycle,
            fitted_priors(),
            live_config(),
        )

        detail = result.detail["cycle"]
        overall_traffic = detail["overall"]["traffic"]
        overall_damage = detail["overall"]["damage"]
        split_traffic = detail["opposing_hand"]["traffic"]
        split_damage = detail["opposing_hand"]["damage"]
        self.assertTrue(overall_traffic["three_day_cold_suppressed"])
        self.assertFalse(overall_traffic["three_day_model_eligible"])
        self.assertFalse(overall_damage["three_day_cold_suppressed"])
        self.assertTrue(overall_damage["three_day_model_eligible"])
        self.assertFalse(split_traffic["three_day_cold_suppressed"])
        self.assertTrue(split_traffic["three_day_model_eligible"])
        self.assertTrue(split_damage["three_day_cold_suppressed"])
        self.assertFalse(split_damage["three_day_model_eligible"])
        self.assertTrue(
            all(
                recency["three_day_sample_eligible"]
                for recency in (
                    overall_traffic,
                    overall_damage,
                    split_traffic,
                    split_damage,
                )
            )
        )

    def test_missing_cycle_uses_neutral_three_day_guardrail_defaults(self):
        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            {},
            fitted_priors(),
            live_config(),
        )

        for metric in ("traffic", "damage"):
            recency = result.detail["cycle"]["overall"][metric]
            self.assertFalse(recency["three_day_sample_eligible"])
            self.assertFalse(recency["three_day_model_eligible"])
            self.assertFalse(recency["three_day_cold_suppressed"])

    def test_cumulative_cycle_windows_use_each_plate_appearance_once(self):
        cycle = {
            "overall": {
                "season": {
                    "plate_appearances": 400,
                    "traffic_rate": 0.300,
                    "damage_rate": 0.400,
                },
                "30_day": {
                    "plate_appearances": 120,
                    "traffic_rate": 0.360,
                    "damage_rate": 0.460,
                },
                "14_day": {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                "7_day": {
                    "plate_appearances": 30,
                    "traffic_rate": 0.440,
                    "damage_rate": 0.540,
                },
                "3_day": {
                    "plate_appearances": 12,
                    "traffic_rate": 0.500,
                    "damage_rate": 0.620,
                },
            }
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            cycle,
            fitted_priors(),
            live_config(),
        )

        expected = build_recency_features(
            season={"rate": 0.300, "opportunities": 400},
            windows={
                "30day": {"rate": 0.320, "opportunities": 60},
                "14day": {"rate": 0.360, "opportunities": 30},
                "7day": {"rate": 0.440, "opportunities": 30},
                "3day": {"rate": 0.500, "opportunities": 12},
            },
            half_life_days=14.0,
            minimum_opportunities=20,
        )
        expected_damage = build_recency_features(
            season={"rate": 0.400, "opportunities": 400},
            windows={
                "30day": {"rate": 0.420, "opportunities": 60},
                "14day": {"rate": 0.460, "opportunities": 30},
                "7day": {"rate": 0.540, "opportunities": 30},
                "3day": {"rate": 0.620, "opportunities": 12},
            },
            half_life_days=14.0,
            minimum_opportunities=20,
        )
        traffic = result.detail["cycle"]["overall"]["traffic"]
        damage = result.detail["cycle"]["overall"]["damage"]
        self.assertEqual(traffic["opportunities"], 120)
        self.assertEqual(damage["opportunities"], 120)
        self.assertAlmostEqual(
            traffic["ewma_residual"], expected["ewma_residual"]
        )
        self.assertAlmostEqual(
            damage["ewma_residual"], expected_damage["ewma_residual"]
        )
        self.assertEqual(
            traffic["three_day_descriptive"]["opportunities"], 12
        )
        self.assertFalse(traffic["three_day_model_eligible"])

    def test_compact_cycle_aliases_are_deoverlapped_once(self):
        cycle = {
            "overall": {
                "season": {
                    "plate_appearances": 400,
                    "traffic_rate": 0.300,
                    "damage_rate": 0.400,
                },
                "30d": {
                    "plate_appearances": 120,
                    "traffic_rate": 0.360,
                    "damage_rate": 0.460,
                },
                "14d": {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                "7d": {
                    "plate_appearances": 30,
                    "traffic_rate": 0.440,
                    "damage_rate": 0.540,
                },
            }
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            cycle,
            fitted_priors(),
            live_config(),
        )

        overall = result.detail["cycle"]["overall"]
        self.assertEqual(overall["traffic"]["opportunities"], 120)
        self.assertEqual(overall["damage"]["opportunities"], 120)

    def test_duplicate_cycle_aliases_are_rejected(self):
        duplicate_rows = (
            (
                {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
            ),
            (
                {"plate_appearances": 60, "traffic_rate": 0.400},
                {"plate_appearances": 60, "damage_rate": 0.500},
            ),
        )
        for first, second in duplicate_rows:
            with self.subTest(first=first, second=second):
                cycle = {
                    "overall": {
                        "season": {
                            "plate_appearances": 400,
                            "traffic_rate": 0.300,
                            "damage_rate": 0.400,
                        },
                        "14d": first,
                        "14_day": second,
                    }
                }

                with self.assertRaisesRegex(
                    LiveInputError, "window labels must be unique"
                ):
                    compile_offense(
                        final_lineup(),
                        hitter_profiles(),
                        {},
                        cycle,
                        fitted_priors(),
                        live_config(),
                    )

    def test_identical_cumulative_windows_do_not_create_zero_division(self):
        cycle = {
            "overall": {
                "season": {
                    "plate_appearances": 300,
                    "traffic_rate": 0.300,
                    "damage_rate": 0.400,
                },
                "30_day": {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                "14_day": {
                    "plate_appearances": 60,
                    "traffic_rate": 0.400,
                    "damage_rate": 0.500,
                },
                "7_day": {
                    "plate_appearances": 30,
                    "traffic_rate": 0.440,
                    "damage_rate": 0.540,
                },
            }
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            cycle,
            fitted_priors(),
            live_config(),
        )

        traffic = result.detail["cycle"]["overall"]["traffic"]
        self.assertEqual(traffic["opportunities"], 60)
        self.assertTrue(math.isfinite(traffic["ewma_residual"]))

    def test_incoherent_cumulative_cycle_ledgers_are_rejected(self):
        cases = (
            ((60, 0.400), (61, 0.400)),
            ((120, 0.200), (60, 0.600)),
        )
        for wider, narrower in cases:
            with self.subTest(wider=wider, narrower=narrower):
                cycle = {
                    "overall": {
                        "season": {
                            "plate_appearances": 300,
                            "traffic_rate": 0.300,
                            "damage_rate": 0.400,
                        },
                        "30_day": {
                            "plate_appearances": wider[0],
                            "traffic_rate": wider[1],
                            "damage_rate": 0.500,
                        },
                        "14_day": {
                            "plate_appearances": narrower[0],
                            "traffic_rate": narrower[1],
                            "damage_rate": 0.500,
                        },
                    }
                }
                with self.assertRaisesRegex(LiveInputError, "cumulative cycle"):
                    compile_offense(
                        final_lineup(),
                        hitter_profiles(),
                        {},
                        cycle,
                        fitted_priors(),
                        live_config(),
                    )

    def test_cycle_window_weighted_numerator_cannot_exceed_season(self):
        cycle = {
            "overall": {
                "season": {
                    "plate_appearances": 400,
                    "traffic_rate": 0.100,
                    "damage_rate": 0.400,
                },
                "30_day": {
                    "plate_appearances": 120,
                    "traffic_rate": 0.900,
                    "damage_rate": 0.500,
                },
            }
        }

        with self.assertRaisesRegex(LiveInputError, "weighted numerators"):
            compile_offense(
                final_lineup(),
                hitter_profiles(),
                {},
                cycle,
                fitted_priors(),
                live_config(),
            )

    def test_split_cycle_weighted_numerator_cannot_exceed_season(self):
        valid_scope = {
            "season": {
                "plate_appearances": 400,
                "traffic_rate": 0.300,
                "damage_rate": 0.400,
            },
            "30_day": {
                "plate_appearances": 120,
                "traffic_rate": 0.400,
                "damage_rate": 0.500,
            },
        }
        split_scope = copy.deepcopy(valid_scope)
        split_scope["season"]["damage_rate"] = 0.100
        split_scope["30_day"]["damage_rate"] = 0.900

        with self.assertRaisesRegex(LiveInputError, "weighted numerators"):
            compile_offense(
                final_lineup(),
                hitter_profiles(),
                {},
                {"overall": valid_scope, "opposing_hand": split_scope},
                fitted_priors(),
                live_config(),
            )

    def test_high_recent_cycle_rates_pass_within_season_numerators(self):
        scope = {
            "season": {
                "plate_appearances": 400,
                "traffic_rate": 0.300,
                "damage_rate": 0.300,
            },
            "30_day": {
                "plate_appearances": 120,
                "traffic_rate": 0.900,
                "damage_rate": 0.900,
            },
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            {"overall": scope, "opposing_hand": copy.deepcopy(scope)},
            fitted_priors(),
            live_config(),
        )

        cycle = result.detail["cycle"]
        for scope_name in ("overall", "opposing_hand"):
            for metric in ("traffic", "damage"):
                self.assertEqual(cycle[scope_name][metric]["opportunities"], 120)
                self.assertGreater(cycle[scope_name][metric]["ewma_residual"], 0)

    def test_response_summary_reports_weighted_views_and_actual_good_hitters(self):
        visual = visual_players(high_response=True)
        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            visual,
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        summary = result.detail["response_summary"]
        self.assertGreater(
            summary["full_lineup"]["pitch_avg"],
            summary["top_six"]["pitch_avg"],
        )
        self.assertTrue(summary["good_hitters"])
        self.assertEqual(
            summary["good_hitters"],
            sorted(
                summary["good_hitters"],
                key=lambda row: row["adjusted_response"],
                reverse=True,
            ),
        )
        self.assertEqual(
            set(summary["good_hitters"][0]),
            {
                "player_id",
                "slot",
                "pitch_avg",
                "velocity_avg",
                "pitch_opportunities",
                "velocity_opportunities",
                "confidence",
                "adjusted_response",
            },
        )

    def test_one_visual_player_is_weighted_with_neutral_missing_slots(self):
        profiles = hitter_profiles()
        visual = visual_players(count=1, high_response=True)

        result = compile_offense(
            final_lineup(),
            profiles,
            visual,
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        prior = result.detail["response_summary"]["team_response_prior"]
        expected_pa = [row["expected_pa"] for row in profiles["players"]]
        pitch_avg = visual["players"][0]["pitch_responses"][0]["avg"]
        expected = (
            pitch_avg * expected_pa[0] + prior * sum(expected_pa[1:])
        ) / sum(expected_pa)
        self.assertAlmostEqual(
            result.detail["response_summary"]["full_lineup"]["pitch_avg"],
            expected,
        )
        self.assertIn("partial_visual_players:1/9", result.quality_flags)

    def test_top_six_response_view_neutralizes_only_slots_two_through_six(self):
        profiles = hitter_profiles()
        source = visual_players(high_response=True)
        visual = {"players": [source["players"][0], source["players"][6]]}

        result = compile_offense(
            final_lineup(),
            profiles,
            visual,
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        prior = result.detail["response_summary"]["team_response_prior"]
        top_six = profiles["players"][:6]
        first_avg = source["players"][0]["pitch_responses"][0]["avg"]
        expected = (
            first_avg * top_six[0]["expected_pa"]
            + prior * sum(row["expected_pa"] for row in top_six[1:])
        ) / sum(row["expected_pa"] for row in top_six)
        self.assertAlmostEqual(
            result.detail["response_summary"]["top_six"]["pitch_avg"],
            expected,
        )

    def test_zero_opportunity_visual_avgs_are_unobserved_in_response_views(self):
        neutral = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {},
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )
        for unobserved_avg in (0.990, None):
            with self.subTest(unobserved_avg=unobserved_avg):
                visual = {
                    "players": [
                        {
                            "player_id": "AWAY-H1",
                            "pitch_avg": unobserved_avg,
                            "pitch_response_sample_sum": 0,
                            "velocity_avg": unobserved_avg,
                            "velocity_response_sample_sum": 0,
                        }
                    ]
                }
                result = compile_offense(
                    final_lineup(),
                    hitter_profiles(),
                    visual,
                    batting_cycle(),
                    fitted_priors(),
                    live_config(),
                )

                summary = result.detail["response_summary"]
                prior = summary["team_response_prior"]
                self.assertAlmostEqual(summary["full_lineup"]["pitch_avg"], prior)
                self.assertAlmostEqual(
                    summary["full_lineup"]["velocity_avg"], prior
                )
                self.assertAlmostEqual(summary["top_six"]["pitch_avg"], prior)
                self.assertAlmostEqual(summary["top_six"]["velocity_avg"], prior)
                self.assertEqual(summary["good_hitters"], [])
                self.assertIn("partial_visual_players:0/9", result.quality_flags)
                self.assertEqual(result.simulation, neutral.simulation)
                conversion = result.detail["run_conversion_evidence"]
                for component_name in (
                    "traffic_lift",
                    "damage_lift",
                    "conversion_lift",
                ):
                    self.assertIsNone(
                        conversion["components"][component_name]["value"]
                    )

    def test_top_six_conversion_evidence_uses_only_source_backed_hitters(self):
        all_profiles = hitter_profiles()["players"]
        profile_sets = {
            "missing": [row for row in all_profiles if row["slot"] > 6],
            "partial": [
                row for row in all_profiles if row["slot"] in {1, 2, 3, 7, 8, 9}
            ],
            "full": all_profiles,
        }
        expected_opportunities = {
            label: int(round(sum(
                row["expected_pa"] for row in rows if row["slot"] <= 6
            )))
            for label, rows in profile_sets.items()
        }

        evidence = {}
        for label, rows in profile_sets.items():
            config = live_config()
            config["minimum_hitter_profiles"] = len(rows)
            compiled = compile_offense(
                final_lineup(),
                {"players": rows},
                visual_players(),
                batting_cycle(),
                fitted_priors(),
                config,
            )
            evidence[label] = compiled.detail["run_conversion_evidence"]

        missing = evidence["missing"]["components"][
            "top_six_extra_base_hit_density"
        ]
        self.assertEqual(missing["opportunities"], 0)
        self.assertIsNone(missing["value"])
        self.assertFalse(missing["observed"])
        self.assertFalse(missing["eligible"])

        partial = evidence["partial"]["components"][
            "top_six_extra_base_hit_density"
        ]
        self.assertEqual(
            partial["opportunities"], expected_opportunities["partial"]
        )
        self.assertTrue(partial["observed"])
        self.assertFalse(partial["eligible"])
        self.assertFalse(
            evidence["partial"]["components"]["top_six_adjacency"]["eligible"]
        )

        full = evidence["full"]["components"][
            "top_six_extra_base_hit_density"
        ]
        self.assertEqual(full["opportunities"], expected_opportunities["full"])
        self.assertTrue(full["eligible"])

    def test_top_six_adjacency_requires_visual_evidence_for_all_top_six(self):
        visual = visual_players()["players"]
        seven_without_top_two = [row for row in visual if row["player_id"] not in {
            "AWAY-H1", "AWAY-H2",
        }]

        compiled = compile_offense(
            final_lineup(),
            hitter_profiles(),
            {"players": seven_without_top_two},
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        adjacency = compiled.detail["run_conversion_evidence"]["components"][
            "top_six_adjacency"
        ]
        self.assertFalse(adjacency["observed"])
        self.assertFalse(adjacency["eligible"])
        self.assertEqual(adjacency["opportunities"], 0)

    def test_good_hitters_require_secured_pitch_and_velocity_evidence(self):
        visual = {
            "players": [
                {
                    "player_id": "AWAY-H1",
                    "pitch_avg": 0.990,
                    "pitch_response_sample_sum": 100,
                    "velocity_avg": None,
                    "velocity_response_sample_sum": 0,
                }
            ]
        }

        result = compile_offense(
            final_lineup(),
            hitter_profiles(),
            visual,
            batting_cycle(),
            fitted_priors(),
            live_config(),
        )

        self.assertEqual(result.detail["response_summary"]["good_hitters"], [])
        self.assertIn("partial_visual_players:0/9", result.quality_flags)

    def test_result_does_not_retain_mutable_input_structures(self):
        lineup = final_lineup()
        profiles = hitter_profiles()
        visual = visual_players()
        cycle = batting_cycle()
        original = copy.deepcopy((lineup, profiles, visual, cycle))

        result = compile_offense(
            lineup, profiles, visual, cycle, fitted_priors(), live_config()
        )
        result.detail["coverage"]["hitter_profiles"] = 0

        self.assertEqual((lineup, profiles, visual, cycle), original)
        rebuilt = compile_offense(
            lineup, profiles, visual, cycle, fitted_priors(), live_config()
        )
        self.assertEqual(rebuilt.detail["coverage"]["hitter_profiles"], 9)

    def test_public_and_nested_hostile_get_mappings_are_materialized(self):
        lineup = final_lineup()
        lineup["players"][0] = _HostileGetMapping(lineup["players"][0])
        profiles = hitter_profiles()
        profiles["players"][0] = _HostileGetMapping(profiles["players"][0])
        visual = visual_players()
        visual["players"][0] = _HostileGetMapping(visual["players"][0])
        fitted = fitted_priors()
        priors = {
            family: _HostileGetMapping(dict(means))
            for family, means in fitted.label_means.items()
        }
        priors["response_prior_strength"] = fitted.response_prior_strength

        result = compile_offense(
            _HostileGetMapping(lineup),
            _HostileGetMapping(profiles),
            _HostileGetMapping(visual),
            _HostileGetMapping(batting_cycle()),
            _HostileGetMapping(priors),
            _HostileGetMapping(live_config()),
        )

        self.assertEqual(result.detail["coverage"]["hitter_profiles"], 9)

    def test_mapping_materialization_failures_use_live_input_error(self):
        with self.assertRaisesRegex(LiveInputError, "materialize"):
            compile_offense(
                _BrokenMapping(),
                hitter_profiles(),
                visual_players(),
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )

        lineup = final_lineup()
        lineup["players"][0] = _BrokenMapping()
        with self.assertRaisesRegex(LiveInputError, "materialize"):
            compile_offense(
                lineup,
                hitter_profiles(),
                visual_players(),
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )

    def test_huge_numeric_config_input_uses_live_input_error(self):
        config = live_config()
        config["cycle_prior_plate_appearances"] = 10**1000

        with self.assertRaises(LiveInputError):
            compile_offense(
                final_lineup(),
                hitter_profiles(),
                visual_players(),
                batting_cycle(),
                fitted_priors(),
                config,
            )

    def test_rejects_duplicate_lineup_players_with_domain_error(self):
        lineup = final_lineup()
        lineup["players"][1]["player_id"] = lineup["players"][0]["player_id"]

        with self.assertRaisesRegex(LiveInputError, "unique players"):
            compile_offense(
                lineup,
                hitter_profiles(),
                {},
                batting_cycle(),
                fitted_priors(),
                live_config(),
            )


class LiveBullpenInputTest(unittest.TestCase):
    @staticmethod
    def _handoff_profile():
        return {
            "schema_version": "bullpen-handoff-source.v1",
            "team_id": "HOME",
            "as_of": "2026-07-21T08:00:00+09:00",
            "relievers": [
                {
                    "player_id": f"HOME-HANDOFF-{index}",
                    "role": "trusted_bridge" if index == 1 else "middle",
                    "tier": "B" if index == 1 else "C",
                    "component_quality": 0.75 - index * 0.05,
                    "availability_probability": 0.9 - index * 0.1,
                    "average_entry_inning": 5.0 + index * 0.2,
                    "recent_appearances": [
                        {
                            "days_ago": index,
                            "pitches": 10 + index,
                            "entered_with_runners": 2,
                            "inherited_runners_scored": 1,
                        }
                    ],
                    "season_inherited_runners": 20,
                    "season_inherited_runners_scored": 5,
                    "inherited_runner_fields_observed": True,
                }
                for index in (1, 2)
            ],
        }

    def test_handoff_source_is_nested_without_changing_bridge_or_late_outputs(self):
        profile = self._handoff_profile()
        with_handoff = compile_bullpen(
            profile,
            _starter_projection(),
            fitted_priors(),
            live_config(),
            scheduled_first_pitch=FIRST_PITCH,
        )
        historical = copy.deepcopy(profile)
        historical.pop("schema_version")
        historical_result = compile_bullpen(
            historical,
            _starter_projection(),
            fitted_priors(),
            live_config(),
            scheduled_first_pitch=FIRST_PITCH,
        )

        for field in (
            "bridge_runs",
            "late_runs",
            "late_tail_risk",
            "late_tail_sigma",
        ):
            self.assertEqual(with_handoff.simulation[field], historical_result.simulation[field])
        self.assertIn("handoff_cluster", with_handoff.simulation)
        self.assertEqual(
            with_handoff.simulation["handoff_cluster"]["evidence"]["team_id"],
            "HOME",
        )
        self.assertEqual(
            with_handoff.simulation["handoff_cluster"]["evidence"]["base_bridge_mean_runs"],
            with_handoff.simulation["bridge_runs"],
        )
        self.assertEqual(
            with_handoff.simulation["handoff_cluster"]["evidence"]["base_bridge_uncertainty"],
            with_handoff.simulation["uncertainty"],
        )
        self.assertEqual(
            historical_result.simulation["handoff_cluster"]["status"],
            "prior_only",
        )

    def test_handoff_availability_does_not_rewire_legacy_bridge_projection(self):
        parent_input = self._handoff_profile()
        parent_input.pop("schema_version")
        for row in parent_input["relievers"]:
            row.pop("availability_probability")
        task5_input = copy.deepcopy(parent_input)
        task5_input["relievers"][0]["availability_probability"] = 0.0
        task5_input["relievers"][1]["availability_probability"] = 1.0

        parent = compile_bullpen(
            parent_input,
            _starter_projection(),
            fitted_priors(),
            live_config(),
            scheduled_first_pitch=FIRST_PITCH,
        )
        task5 = compile_bullpen(
            task5_input,
            _starter_projection(),
            fitted_priors(),
            live_config(),
            scheduled_first_pitch=FIRST_PITCH,
        )

        for field in (
            "bridge_runs",
            "late_runs",
            "uncertainty",
            "late_tail_risk",
            "late_tail_sigma",
        ):
            self.assertEqual(parent.simulation[field], task5.simulation[field])
        self.assertEqual(parent.detail, task5.detail)
        parent_base = {
            key: value
            for key, value in parent.simulation.items()
            if key != "handoff_cluster"
        }
        task5_base = {
            key: value
            for key, value in task5.simulation.items()
            if key != "handoff_cluster"
        }
        self.assertEqual(
            json.dumps(parent_base, sort_keys=True, separators=(",", ":")),
            json.dumps(task5_base, sort_keys=True, separators=(",", ":")),
        )

    def test_normal_historical_role_tiers_keep_base_bytes_with_metadata(self):
        baseline_profile = bullpen_profile()
        decorated_profile = copy.deepcopy(baseline_profile)
        decorated_profile["historical_metadata"] = {"provider": "legacy"}
        decorated_profile["relievers"][0]["historical_metadata"] = "preserved"

        baseline = compile_bullpen(
            baseline_profile,
            _starter_projection(),
            fitted_priors(),
            live_config(),
            scheduled_first_pitch=FIRST_PITCH,
        )
        decorated = compile_bullpen(
            decorated_profile,
            _starter_projection(),
            fitted_priors(),
            live_config(),
            scheduled_first_pitch=FIRST_PITCH,
        )

        self.assertEqual(baseline.simulation["handoff_cluster"]["status"], "prior_only")
        self.assertEqual(decorated.simulation["handoff_cluster"]["status"], "prior_only")
        for result in (baseline, decorated):
            result.simulation.pop("handoff_cluster")
        self.assertEqual(
            json.dumps(baseline.simulation, sort_keys=True, separators=(",", ":")),
            json.dumps(decorated.simulation, sort_keys=True, separators=(",", ":")),
        )
        self.assertEqual(baseline.detail, decorated.detail)

    def test_live_game_passes_first_pitch_into_source_backed_handoff_evidence(self):
        def add_handoff_source(evidence):
            profile = self._handoff_profile()
            profile["team_id"] = "AWAY"
            evidence["away"]["bullpen"] = profile

        compiled = compile_live_game(
            game(),
            _compiled_game_bundle(evidence_mutator=add_handoff_source),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        cluster = compiled.baseball_input["bullpen"]["away"]["handoff_cluster"]
        self.assertEqual(cluster["status"], "source_backed")
        self.assertEqual(cluster["evidence"]["window_as_of"], FIRST_PITCH)

    def test_compiles_incremental_late_tail_risk_from_low_leverage_exposure(self):
        config = live_config()
        config["bullpen_late_tail_variance_weight"] = 0.45

        result = compile_bullpen(
            bullpen_profile(), _starter_projection(), fitted_priors(), config
        )

        risk = result.simulation["late_tail_risk"]
        self.assertEqual(risk, result.detail["low_leverage_exposure"])
        self.assertGreaterEqual(risk, 0.0)
        self.assertLessEqual(risk, 1.0)
        self.assertEqual(
            result.simulation["late_tail_sigma"],
            config["bullpen_late_tail_variance_weight"] * risk,
        )

    def test_core_unavailability_costs_more_than_noncore_workload(self):
        baseline = compile_bullpen(
            bullpen_profile(), _starter_projection(), fitted_priors(), live_config()
        )
        core_tired = compile_bullpen(
            bullpen_profile(core_consecutive=True),
            _starter_projection(),
            fitted_priors(),
            live_config(),
        )
        noncore_tired = compile_bullpen(
            bullpen_profile(noncore_consecutive=True),
            _starter_projection(),
            fitted_priors(),
            live_config(),
        )

        self.assertGreater(
            core_tired.simulation["late_runs"],
            noncore_tired.simulation["late_runs"],
        )
        self.assertGreater(
            noncore_tired.simulation["late_runs"],
            baseline.simulation["late_runs"],
        )

    def test_bad_last_outing_does_not_demote_core_role_tier(self):
        profile = bullpen_profile(core_last_game_runs=4)
        profile["relievers"][0]["player_id"] = "core-a"

        result = compile_bullpen(
            profile, _starter_projection(), fitted_priors(), live_config()
        )

        self.assertEqual(result.detail["relievers"]["core-a"]["tier"], "A")

    def test_trusted_bullpen_runtime_errors_remain_visible(self):
        targets = (
            "_materialize_live_value",
            "_adapt_bullpen_profile",
            "fit_bullpen_model",
            "project_bullpen",
        )
        for target in targets:
            with self.subTest(target=target):
                message = f"trusted {target} failure"
                with patch(
                    f"analysis_tools.model_v2.live_input.{target}",
                    side_effect=RuntimeError(message),
                ):
                    with self.assertRaisesRegex(RuntimeError, message):
                        compile_bullpen(
                            bullpen_profile(),
                            _starter_projection(),
                            fitted_priors(),
                            live_config(),
                        )

    def test_hostile_nested_bullpen_mapping_uses_domain_error_with_cause(self):
        profile = bullpen_profile()
        profile["relievers"][0]["hostile_nested"] = _BrokenMapping()

        with self.assertRaisesRegex(
            LiveInputError, "could not materialize live bullpen input"
        ) as captured:
            compile_bullpen(
                profile,
                _starter_projection(),
                fitted_priors(),
                live_config(),
            )

        chain = _exception_type_chain(captured.exception)
        self.assertIn("_MaterializationError", chain)
        self.assertEqual(chain[-1], "RuntimeError")

    def test_invalid_priors_and_nonfinite_profiles_use_domain_errors(self):
        bad_priors = fitted_priors()
        object.__setattr__(
            bad_priors,
            "label_means",
            {**bad_priors.label_means, "bullpen-segment": {"innings": 0, "runs": 1}},
        )
        with self.assertRaisesRegex(LiveInputError, "bullpen-segment innings"):
            compile_bullpen(
                bullpen_profile(), _starter_projection(), bad_priors, live_config()
            )

        profile = bullpen_profile()
        profile["relievers"][0]["availability"] = math.nan
        with self.assertRaises(LiveInputError):
            compile_bullpen(
                profile, _starter_projection(), fitted_priors(), live_config()
            )

        native_profile = bullpen_profile()
        native_profile["relievers"][0]["recent_appearances"] = [
            {"days_ago": 1, "pitches": math.nan, "runs": 0}
        ]
        with self.assertRaises(LiveInputError):
            compile_bullpen(
                native_profile,
                _starter_projection(),
                fitted_priors(),
                live_config(),
            )

        incoherent = bullpen_profile()
        incoherent["relievers"][0]["appearances"] = 8
        incoherent["relievers"][0]["save_opportunities"] = 9
        with self.assertRaisesRegex(LiveInputError, "cannot exceed appearances"):
            compile_bullpen(
                incoherent,
                _starter_projection(),
                fitted_priors(),
                live_config(),
            )

    def test_bullpen_count_paths_reject_huge_values_with_domain_errors(self):
        huge = 10**10000

        def native(field):
            profile = bullpen_profile()
            profile["relievers"][0]["recent_appearances"] = [
                {"days_ago": 1, "pitches": 1, "runs": 0}
            ]
            profile["relievers"][0]["recent_appearances"][0][field] = huge
            return profile

        def legacy(field):
            profile = bullpen_profile()
            if field == "recent_pitches":
                profile["relievers"][0]["recent_pitches"] = [huge]
                profile["relievers"][0]["recent_runs"] = [0]
            else:
                profile["relievers"][0]["recent_pitches"] = [1]
                profile["relievers"][0]["recent_runs"] = [huge]
            return profile

        appearances = bullpen_profile()
        appearances["relievers"][0]["appearances"] = huge
        inherited = bullpen_profile()
        inherited["relievers"][0]["inherited_runners"] = huge

        cases = (
            ("native_days_ago", native("days_ago")),
            ("native_pitches", native("pitches")),
            ("native_runs", native("runs")),
            ("legacy_recent_pitches", legacy("recent_pitches")),
            ("legacy_recent_runs", legacy("recent_runs")),
            ("appearances", appearances),
            ("inherited_runners", inherited),
        )
        for label, profile in cases:
            with self.subTest(path=label):
                with self.assertRaises(LiveInputError):
                    compile_bullpen(
                        profile,
                        _starter_projection(),
                        fitted_priors(),
                        live_config(),
                    )

    def test_authoritative_tier_missing_sample_and_availability_stay_distinct(self):
        def profile(availability):
            return {
                "team_id": "HOME",
                "as_of": "2026-07-21T17:00:00+09:00",
                "relievers": [
                    {
                        "player_id": "HOME-RP-A",
                        "role_tier": "A",
                        "availability": availability,
                        "component_quality": 0.83,
                        "recent_appearances": [],
                    }
                ],
            }

        unavailable = compile_bullpen(
            profile(0.0), _starter_projection(), fitted_priors(), live_config()
        )
        available = compile_bullpen(
            profile(1.0), _starter_projection(), fitted_priors(), live_config()
        )
        unavailable_arm = unavailable.detail["relievers"]["HOME-RP-A"]
        available_arm = available.detail["relievers"]["HOME-RP-A"]

        self.assertEqual(unavailable_arm["tier"], "A")
        self.assertIn("insufficient_sample", unavailable_arm["evidence"])
        self.assertEqual(unavailable_arm["availability_probability"], 0.0)
        self.assertEqual(available_arm["availability_probability"], 1.0)
        self.assertEqual(unavailable_arm["component_quality"], 0.83)
        self.assertGreater(unavailable_arm["uncertainty"], 0.0)

    def test_explicit_role_precedes_tier_and_invalid_tier_is_rejected(self):
        explicit_role = {
            "team_id": "HOME",
            "relievers": [
                {
                    "player_id": "HOME-RP-C",
                    "role": "middle",
                    "role_tier": "A",
                    "appearances": 20,
                    "availability": 1.0,
                    "component_quality": 0.70,
                    "recent_appearances": [],
                }
            ],
        }
        result = compile_bullpen(
            explicit_role, _starter_projection(), fitted_priors(), live_config()
        )
        self.assertEqual(result.detail["relievers"]["HOME-RP-C"]["tier"], "C")

        invalid = copy.deepcopy(explicit_role)
        invalid["relievers"][0].pop("role")
        invalid["relievers"][0]["role_tier"] = "E"
        with self.assertRaisesRegex(LiveInputError, "role_tier"):
            compile_bullpen(
                invalid, _starter_projection(), fitted_priors(), live_config()
            )

    def test_explicit_reliever_role_requires_a_known_role_or_alias(self):
        for role in ("A", "ninth_inning_mystery"):
            with self.subTest(role=role):
                profile = bullpen_profile()
                profile["relievers"][0]["role"] = role
                with self.assertRaisesRegex(LiveInputError, "reliever role"):
                    compile_bullpen(
                        profile,
                        _starter_projection(),
                        fitted_priors(),
                        live_config(),
                    )

        known = bullpen_profile()
        known["relievers"][0]["role"] = "closer_setup"
        known["relievers"][0]["role_tier"] = "D"
        result = compile_bullpen(
            known, _starter_projection(), fitted_priors(), live_config()
        )
        self.assertEqual(result.detail["relievers"]["HOME-RP1"]["tier"], "A")


class LiveContextInputTest(unittest.TestCase):
    def test_missing_context_is_neutral_with_visible_uncertainty(self):
        result = compile_context(None, FIRST_PITCH, live_config())

        self.assertEqual(result.simulation["traffic_multiplier"], 1.0)
        self.assertEqual(result.simulation["damage_multiplier"], 1.0)
        self.assertIn("missing_context", result.quality_flags)
        self.assertGreater(result.simulation["uncertainty"], 0.0)
        self.assertLess(result.confidence, live_config()["context_base_confidence"])

    def test_context_requires_timezone_aware_kst_first_pitch(self):
        for first_pitch in (
            "2026-07-21T18:30:00",
            "2026-07-21T09:30:00+00:00",
        ):
            with self.subTest(first_pitch=first_pitch):
                with self.assertRaisesRegex(LiveInputError, "first_pitch.*KST"):
                    compile_context(None, first_pitch, live_config())

    def test_context_materialization_failures_use_stable_domain_error(self):
        contexts = (
            _BrokenMapping(),
            {
                "venue_id": "SEOUL-01",
                "park_factor": _BrokenMapping(),
            },
        )
        for raw_context in contexts:
            with self.subTest(raw_context=type(raw_context).__name__):
                with self.assertRaisesRegex(
                    LiveInputError, "could not materialize live context input"
                ):
                    compile_context(raw_context, FIRST_PITCH, live_config())

    def test_context_materialization_rejects_cycles_and_excessive_depth(self):
        cyclic = {"venue_id": "SEOUL-01"}
        cyclic["self"] = cyclic
        deep = {"leaf": True}
        for _index in range(70):
            deep = {"nested": deep}

        for label, nested, message in (
            ("cycle", cyclic, "cyclic live input structure"),
            ("depth", deep, "live input nesting depth exceeds 64"),
        ):
            with self.subTest(label=label):
                with self.assertRaisesRegex(LiveInputError, message):
                    compile_context(
                        nested,
                        FIRST_PITCH,
                        live_config(),
                    )

    def test_shared_acyclic_mapping_is_materialized_as_independent_copies(self):
        shared = {"value": 1}

        result = live_input_module._materialize_live_value(
            {"first": shared, "second": shared}
        )

        self.assertEqual(result["first"], result["second"])
        self.assertIsNot(result["first"], result["second"])

    def test_trusted_context_projection_errors_remain_visible(self):
        for error_type in (
            TypeError,
            ValueError,
            ArithmeticError,
            KeyError,
            AssertionError,
            RuntimeError,
        ):
            with self.subTest(error_type=error_type.__name__):
                message = f"trusted projection {error_type.__name__}"
                with patch(
                    "analysis_tools.model_v2.live_input.project_game_context",
                    side_effect=error_type(message),
                ):
                    with self.assertRaises(error_type) as captured:
                        compile_context(None, FIRST_PITCH, live_config())
                self.assertIs(type(captured.exception), error_type)
                self.assertEqual(captured.exception.args, (message,))

    def test_trusted_context_serialization_errors_remain_visible(self):
        for error_type in (
            TypeError,
            ValueError,
            ArithmeticError,
            KeyError,
            AssertionError,
            RuntimeError,
        ):
            with self.subTest(error_type=error_type.__name__):
                message = f"trusted serialization {error_type.__name__}"
                with patch(
                    "analysis_tools.model_v2.context.GameContextProjection.to_dict",
                    side_effect=error_type(message),
                ):
                    with self.assertRaises(error_type) as captured:
                        compile_context(None, FIRST_PITCH, live_config())
                self.assertIs(type(captured.exception), error_type)
                self.assertEqual(captured.exception.args, (message,))

    def test_malformed_context_remains_a_domain_error(self):
        with self.assertRaisesRegex(
            LiveInputError, "invalid live context input"
        ):
            compile_context(
                {"venue_id": "SEOUL-01", "roof_state": "open-ish"},
                FIRST_PITCH,
                live_config(),
            )


class CompiledLiveGameTest(unittest.TestCase):
    def test_live_starters_use_ratio_bounds_from_fitted_priors(self):
        priors = replace(
            fitted_priors(),
            pitcher_only_ratio_bounds={
                "traffic": {"lower": 1.0, "upper": 1.0},
                "damage": {"lower": 1.0, "upper": 1.0},
            },
        )

        result = compile_live_game(
            game(),
            _compiled_game_bundle(),
            priors,
            repository_config(),
            "prospective",
        )

        for side in ("home", "away"):
            starter = result.baseball_input[f"{side}_starter"]
            self.assertEqual(starter["pitcher_only_traffic_ratio"], 1.0)
            self.assertEqual(starter["pitcher_only_damage_ratio"], 1.0)
            self.assertEqual(
                starter["pitcher_only_ratio_bounds_status"],
                "fitted",
            )

    def test_legacy_ratio_bounds_are_neutral_and_visible_in_quality(self):
        priors = replace(
            fitted_priors(),
            pitcher_only_ratio_bounds=None,
            pitcher_only_ratio_bounds_status="legacy_neutral",
            pitcher_only_ratio_bounds_sample_size=0,
        )

        result = compile_live_game(
            game(),
            _compiled_game_bundle(),
            priors,
            repository_config(),
            "prospective",
        )

        self.assertIn(
            "starter_pitcher_ratio_bounds_unavailable:legacy_neutral",
            result.quality["flags"],
        )
        for side in ("home", "away"):
            starter = result.baseball_input[f"{side}_starter"]
            self.assertEqual(starter["pitcher_only_traffic_ratio"], 1.0)
            self.assertEqual(starter["pitcher_only_damage_ratio"], 1.0)

    def test_valid_first_five_artifact_compiles_bounded_runtime_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifact = _first_five_artifact()
            result = compile_live_game(
                game(),
                _bundle_with_first_five_artifact(root, artifact),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

        runtime = result.baseball_input["first_five_calibration"]
        self.assertEqual(runtime["schema_version"], "first-five-calibration-runtime.v1")
        self.assertEqual(runtime["status"], "calibrated")
        self.assertEqual(dict(runtime["effective_share"]), {"away": 0.55, "home": 0.55})
        self.assertEqual(runtime["artifact_sha256"], artifact["sha256"])
        self.assertEqual(runtime["calibration_confidence"], 0.80)
        self.assertEqual(runtime["bootstrap_standard_error"], 0.018)
        self.assertIsNone(runtime["source_quality_reason"])
        self.assertIn(
            "full_lineup_expected_runs",
            result.baseball_input["home_offense"],
        )
        self.assertEqual(
            result.baseball_input["home_offense"][
                "full_lineup_expected_runs_lineage"
            ]["team_id"],
            result.baseball_input["home_team"],
        )
        simulated = simulate_game(
            {
                "game_id": "20260720-AWAY-HOME",
                "model_version": "test-v2",
                "config": {"draws": 10_000, "seed": 7},
                "baseball_input": result.baseball_input,
            }
        )
        self.assertEqual(
            simulated["baseball_input_hash"],
            baseball_input_hash(result.baseball_input),
        )

    def test_explicit_v1_writer_intent_does_not_discover_first_five_artifact(self):
        self.assertIn(
            "live_artifact_version",
            __import__("inspect").signature(compile_live_game).parameters,
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifact = _first_five_artifact()
            bundle = _bundle_with_first_five_artifact(root, artifact)

            compatible = compile_live_game(
                game(),
                bundle,
                fitted_priors(),
                repository_config(),
                "prospective",
            )
            legacy = compile_live_game(
                game(),
                bundle,
                fitted_priors(),
                repository_config(),
                "prospective",
                live_artifact_version="v1",
            )

        self.assertEqual(
            compatible.baseball_input["first_five_calibration"]["status"],
            "calibrated",
        )
        self.assertEqual(
            dict(legacy.baseball_input["first_five_calibration"]),
            {
                "schema_version": "first-five-calibration-runtime.v1",
                "status": "legacy_uncalibrated",
                "artifact_sha256": None,
                "effective_share": 5.0 / 9.0,
                "source_quality_reason": (
                    "first_five_calibration_artifact_unavailable"
                ),
            },
        )
        self.assertIn(
            "first_five_calibration_artifact_unavailable",
            legacy.quality["flags"],
        )

    def test_calibrated_compile_rejects_unbacked_full_lineup_runs(self):
        original = compile_offense

        def unbacked(*args, **kwargs):
            component = original(*args, **kwargs)
            simulation = dict(component.simulation)
            simulation.pop("full_lineup_expected_runs", None)
            return replace(component, simulation=simulation)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(
                live_input_module,
                "compile_offense",
                side_effect=unbacked,
            ):
                with self.assertRaisesRegex(
                    LiveInputError,
                    "calibrated first-five away offense input is invalid",
                ):
                    compile_live_game(
                        game(),
                        _bundle_with_first_five_artifact(
                            root,
                            _first_five_artifact(),
                        ),
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )

    def test_unavailable_first_five_artifact_uses_exact_legacy_runtime(self):
        expected = {
            "schema_version": "first-five-calibration-runtime.v1",
            "status": "legacy_uncalibrated",
            "artifact_sha256": None,
            "effective_share": 5.0 / 9.0,
            "source_quality_reason": "first_five_calibration_artifact_unavailable",
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checksum_invalid = _first_five_artifact()
            checksum_invalid["global_first_five_share"] = 0.51
            bundles = (
                _bundle_with_first_five_artifact(root / "missing", None),
                _bundle_with_first_five_artifact(root / "malformed", b"{bad-json"),
                _bundle_with_first_five_artifact(
                    root / "stale",
                    _first_five_artifact(created_at="2025-01-01T12:00:00+09:00"),
                ),
                _bundle_with_first_five_artifact(
                    root / "checksum-invalid",
                    checksum_invalid,
                ),
                _bundle_with_first_five_artifact(
                    root / "low-confidence",
                    _first_five_artifact(
                        calibration_confidence=0.30,
                        minimum_calibration_confidence=0.55,
                    ),
                ),
            )
            for bundle in bundles:
                with self.subTest(root=bundle.repository_root):
                    result = compile_live_game(
                        game(),
                        bundle,
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )
                    self.assertEqual(
                        dict(result.baseball_input["first_five_calibration"]),
                        expected,
                    )
                    self.assertIn(
                        "first_five_calibration_artifact_unavailable",
                        result.quality["flags"],
                    )

    def test_priority_context_preserves_exact_starter_survival_evidence(self):
        def make_away_starter_sparse(evidence):
            evidence["away"]["starter"]["profile"].update(
                {
                    "appearances": 1,
                    "outs": 18,
                    "batters_faced": 25,
                    "hits": 5,
                    "walks_hbp": 2,
                    "home_runs": 1,
                    "strikeouts": 6,
                    "runs": 3,
                    "pitch_mix_opportunities": 0,
                    "pitch_mix": [],
                }
            )

        result = compile_live_game(
            game(),
            _compiled_game_bundle(evidence_mutator=make_away_starter_sparse),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        expected = {
            side: {
                "expected_outs": result.baseball_input[f"{side}_starter"][
                    "expected_outs"
                ],
                "exit_before_5": result.baseball_input[f"{side}_starter"][
                    "exit_before_5"
                ],
                "uncertainty": result.baseball_input[f"{side}_starter"][
                    "uncertainty"
                ],
            }
            for side in ("home", "away")
        }

        self.assertGreater(expected["away"]["uncertainty"], 1.0)
        self.assertIn("starter_survival", result.priority_context)
        self.assertEqual(
            result.priority_context["starter_survival"],
            expected,
        )

    def test_priority_context_preserves_exact_bullpen_tail_risk_evidence(self):
        config = repository_config()

        result = compile_live_game(
            game(),
            _compiled_game_bundle(),
            fitted_priors(),
            config,
            "prospective",
        )

        weight = config.live.bullpen_late_tail_variance_weight
        expected = {}
        for side in ("home", "away"):
            bullpen = result.baseball_input["bullpen"][side]
            expected[side] = {
                "risk": bullpen["late_tail_risk"],
                "variance_weight": weight,
                "effective_sigma": bullpen["late_tail_sigma"],
            }
            self.assertTrue(
                all(math.isfinite(value) for value in expected[side].values())
            )

        self.assertEqual(
            result.priority_context["bullpen_tail_risk"],
            expected,
        )

    def test_priority_context_preserves_exact_unavailable_conversion_gate_and_starter_collapse_evidence(self):
        result = compile_live_game(
            game(),
            _compiled_game_bundle(),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        conversion_gate = result.priority_context["run_conversion_gate"]
        self.assertEqual(
            set(conversion_gate),
            {
                "schema_version", "status", "reason", "home", "away",
                "aggregation_policy",
            },
        )
        self.assertEqual(conversion_gate["schema_version"], "run-conversion-gate.v2")
        self.assertEqual(conversion_gate["status"], "artifact_unavailable")
        self.assertEqual(
            conversion_gate["reason"],
            "run_conversion_support_artifact_unavailable",
        )
        for side in ("home", "away"):
            gate = conversion_gate[side]
            self.assertEqual(
                set(gate),
                {
                    "response_active", "supported", "conversion_support_score",
                    "confidence", "activation_threshold", "support_threshold",
                    "minimum_confidence",
                    "components", "coverage",
                },
            )
            self.assertFalse(gate["supported"])
            self.assertEqual(gate["confidence"], 0.0)
            self.assertIsNone(gate["conversion_support_score"])
            self.assertIsNone(gate["minimum_confidence"])
            self.assertEqual(
                set(gate["components"]),
                {
                    "traffic_lift", "damage_lift", "conversion_lift",
                    "top_six_extra_base_hit_density", "top_six_adjacency",
                    "ground_ball_double_play_exposure", "runner_advancement",
                },
            )
            self.assertEqual(
                gate["components"]["top_six_adjacency"]["prior"], 0.0
            )
            self.assertTrue(
                gate["components"]["top_six_adjacency"]["observed"]
            )
            self.assertEqual(
                gate["components"]["runner_advancement"]["prior"], 0.0
            )
            self.assertFalse(
                gate["components"]["runner_advancement"]["observed"]
            )
            self.assertFalse(
                gate["components"]["runner_advancement"]["eligible"]
            )
            self.assertEqual(
                set(gate["coverage"]),
                {"visual_players", "lineup_size", "effective_plate_appearances"},
            )
            self.assertEqual(
                result.priority_context["starter_collapse"][side],
                result.baseball_input[f"{side}_starter"][
                    "collapse_probability"
                ],
            )
        self.assertEqual(
            dict(result.priority_context["priority_guardrails"]),
            repository_config().market.priority_guardrails.model_dump(),
        )
        self.assertEqual(
            set(result.priority_context["bullpen_confidence"]),
            {"home", "away"},
        )
        for side in ("home", "away"):
            self.assertEqual(
                set(result.priority_context["starter_sample"][side]),
                {
                    "outs",
                    "pitch_mix_opportunities",
                    "exit_opportunities",
                    "exit_history_available",
                },
            )
            self.assertEqual(
                result.priority_context["starter_sample"][side],
                {
                    "outs": 198.0,
                    "pitch_mix_opportunities": 960,
                    "exit_opportunities": 0,
                    "exit_history_available": False,
                },
            )

    def test_source_backed_exit_history_changes_survival_without_uncertainty_drift(self):
        def add_distinct_history(evidence):
            evidence["away"]["starter"]["profile"].update(
                {
                    "exit_opportunities": 3,
                    "exit_before_4": 0,
                    "exit_before_5": 0,
                    "exit_before_6": 1,
                }
            )
            evidence["home"]["starter"]["profile"].update(
                {
                    "exit_opportunities": 3,
                    "exit_before_4": 1,
                    "exit_before_5": 2,
                    "exit_before_6": 3,
                }
            )

        legacy = compile_live_game(
            game(),
            _compiled_game_bundle(),
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        current = compile_live_game(
            game(),
            _compiled_game_bundle(evidence_mutator=add_distinct_history),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertNotEqual(
            current.priority_context["starter_survival"]["away"]["exit_before_5"],
            current.priority_context["starter_survival"]["home"]["exit_before_5"],
        )
        for side in ("away", "home"):
            self.assertEqual(
                current.priority_context["starter_survival"][side]["uncertainty"],
                legacy.priority_context["starter_survival"][side]["uncertainty"],
            )
            self.assertEqual(
                current.priority_context["starter_sample"][side][
                    "exit_opportunities"
                ],
                3,
            )
            self.assertIs(
                current.priority_context["starter_sample"][side][
                    "exit_history_available"
                ],
                True,
            )

    def test_synthetic_evidence_classification_is_preserved(self):
        def mark_synthetic(evidence):
            evidence["data_classification"] = "synthetic-minimum-v1"
            evidence["fixture_profile_contract"] = {
                "historical_player_rates": False,
                "name": "synthetic-minimum-v1",
                "purpose": "pipeline contract verification only",
            }
            evidence["provenance"] = {
                "data_classification": "synthetic-minimum-v1",
                "original_source_hashes": {
                    "final_snapshot": "sha256:" + "a" * 64,
                    "visual_response": "sha256:" + "b" * 64,
                },
            }

        result = compile_live_game(
            game(),
            _compiled_game_bundle(evidence_mutator=mark_synthetic),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertEqual(
            result.data_quality["classification"], "synthetic-minimum-v1"
        )
        self.assertTrue(result.data_quality["synthetic"])
        self.assertEqual(result.data_quality["source_id"], "evidence")
        self.assertEqual(
            result.data_quality["original_source_hashes"],
            {
                "final_snapshot": "sha256:" + "a" * 64,
                "visual_response": "sha256:" + "b" * 64,
            },
        )
        self.assertIn(
            "not_historical_player_statistics",
            result.data_quality["limitations"],
        )
        self.assertFalse(result.prospective_eligible)
        self.assertIn("synthetic_minimum_input", result.quality["flags"])

    def test_source_backed_evidence_does_not_gain_synthetic_marker(self):
        result = compile_live_game(
            game(),
            _compiled_game_bundle(),
            fitted_priors(),
            repository_config(),
            "replay",
        )

        self.assertEqual(result.data_quality["classification"], "source-backed")
        self.assertFalse(result.data_quality["synthetic"])
        self.assertNotIn(
            "synthetic-minimum-v1", repr(result.data_quality)
        )

    def test_consumed_non_evidence_synthetic_lane_marks_whole_input(self):
        cases = (
            (
                "visual_response",
                _multigame_compiled_bundle(),
                "visual",
            ),
            (
                "game_context",
                _compiled_game_bundle(
                    context={"venue_id": "SEOUL-01"}
                ),
                "context",
            ),
            (
                "market_thresholds",
                _compiled_game_bundle(),
                "market",
            ),
        )
        for lane, bundle, source_id in cases:
            with self.subTest(lane=lane):
                result = compile_live_game(
                    game(),
                    _with_synthetic_source(bundle, source_id),
                    fitted_priors(),
                    repository_config(),
                    "prospective",
                )

                self.assertEqual(
                    result.data_quality["classification"],
                    "synthetic-minimum-v1",
                )
                self.assertTrue(result.data_quality["synthetic"])
                self.assertEqual(
                    result.data_quality["source_id"], source_id
                )
                self.assertFalse(result.prospective_eligible)
                self.assertIn(
                    "synthetic_minimum_input", result.quality["flags"]
                )

    def test_nested_synthetic_marker_requires_complete_top_level_contract(self):
        for classification in (None, "source-backed"):
            with self.subTest(classification=classification):
                def leave_nested_marker_only(evidence):
                    evidence["away"]["hitters"]["players"][0][
                        "fixture_profile"
                    ] = "synthetic-minimum-v1"
                    if classification is not None:
                        evidence["data_classification"] = classification

                with self.assertRaisesRegex(
                    LiveInputError,
                    "nested synthetic marker conflicts with top-level "
                    "classification",
                ):
                    compile_live_game(
                        game(),
                        _compiled_game_bundle(
                            evidence_mutator=leave_nested_marker_only
                        ),
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )

    def test_unselected_multigame_synthetic_marker_fails_closed(self):
        with self.assertRaisesRegex(
            LiveInputError,
            "nested synthetic marker conflicts with top-level classification",
        ):
            compile_live_game(
                game(),
                _multigame_compiled_bundle(
                    nested_synthetic_decoy=True
                ),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

    def test_baseball_evidence_error_preserves_source_id_and_lane(self):
        def remove_profiles(evidence):
            for side in ("away", "home"):
                evidence[side]["hitters"]["players"] = [
                    {
                        key: row[key]
                        for key in ("slot", "player_id", "name", "team_id")
                    }
                    for row in evidence[side]["hitters"]["players"]
                ]

        with self.assertRaisesRegex(
            LiveInputError,
            "source_id=actual-baseball-evidence; "
            "lane=baseball_evidence; "
            "hitter profile coverage 0/9 is below 7",
        ):
            compile_live_game(
                game(),
                _compiled_game_bundle(
                    evidence_source_id="actual-baseball-evidence",
                    evidence_mutator=remove_profiles,
                ),
                fitted_priors(),
                repository_config(),
                "replay",
            )

    def test_other_source_lane_errors_preserve_stable_context(self):
        cases = (
            (
                "context",
                _compiled_game_bundle(
                    context={"venue_id": "SEOUL-01"},
                    context_game_id="OTHER-GAME",
                ),
                "source_id=context; lane=game_context; "
                "context payload game identity mismatch",
            ),
            (
                "visual",
                _multigame_compiled_bundle(visual_home_team_id="AWAY"),
                "source_id=visual; lane=visual_response; "
                "visual home team identity mismatch",
            ),
            (
                "unknown",
                _compiled_game_bundle(unknown_source=True),
                "source_id=unknown; lane=unknown_lane; "
                "unknown source kind",
            ),
        )
        for label, source_bundle, message in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(LiveInputError, message):
                    compile_live_game(
                        game(),
                        source_bundle,
                        fitted_priors(),
                        repository_config(),
                        "replay",
                    )

    def test_compile_programmer_errors_remain_visible(self):
        errors = (
            TypeError("internal type failure"),
            KeyError("internal key failure"),
            AssertionError("internal assertion failure"),
        )
        for error in errors:
            with self.subTest(error_type=type(error).__name__):
                with patch(
                    "analysis_tools.model_v2.live_input.compile_offense",
                    side_effect=error,
                ):
                    with self.assertRaises(type(error)):
                        compile_live_game(
                            game(),
                            _compiled_game_bundle(),
                            fitted_priors(),
                            repository_config(),
                            "replay",
                        )

    def test_compile_internal_runtime_errors_remain_visible(self):
        targets = (
            ("compile_offense", {}),
            ("project_live_starter", {}),
            ("compile_context", {"context": {"venue_id": "SEOUL-01"}}),
        )
        for target, bundle_options in targets:
            with self.subTest(target=target):
                message = f"internal {target} failure"
                with patch(
                    f"analysis_tools.model_v2.live_input.{target}",
                    side_effect=RuntimeError(message),
                ):
                    with self.assertRaisesRegex(RuntimeError, message):
                        compile_live_game(
                            game(),
                            _compiled_game_bundle(**bundle_options),
                            fitted_priors(),
                            repository_config(),
                            "replay",
                        )

    def test_trusted_starter_materializer_errors_cross_live_game_boundary(self):
        for error_type in (
            TypeError,
            ValueError,
            ArithmeticError,
            KeyError,
            AssertionError,
            RuntimeError,
        ):
            with self.subTest(error_type=error_type.__name__):
                message = f"trusted starter boundary {error_type.__name__}"
                with patch(
                    "analysis_tools.model_v2.starter._materialize_live_value",
                    side_effect=error_type(message),
                ):
                    with self.assertRaises(error_type) as captured:
                        compile_live_game(
                            game(),
                            _compiled_game_bundle(),
                            fitted_priors(),
                            repository_config(),
                            "replay",
                        )
                self.assertIs(type(captured.exception), error_type)
                self.assertEqual(captured.exception.args, (message,))

    def test_trusted_context_calculation_errors_cross_live_game_boundary(self):
        targets = (
            "analysis_tools.model_v2.live_input.project_game_context",
            "analysis_tools.model_v2.context.GameContextProjection.to_dict",
        )
        for target in targets:
            for error_type in (
                TypeError,
                ValueError,
                ArithmeticError,
                KeyError,
                AssertionError,
                RuntimeError,
            ):
                with self.subTest(
                    target=target.rsplit(".", 1)[-1],
                    error_type=error_type.__name__,
                ):
                    message = f"trusted context {error_type.__name__}"
                    with patch(target, side_effect=error_type(message)):
                        with self.assertRaises(error_type) as captured:
                            compile_live_game(
                                game(),
                                _compiled_game_bundle(
                                    context={"venue_id": "SEOUL-01"}
                                ),
                                fitted_priors(),
                                repository_config(),
                                "replay",
                            )
                    self.assertIs(type(captured.exception), error_type)
                    self.assertEqual(captured.exception.args, (message,))

    def test_malformed_context_preserves_source_id_and_lane(self):
        with self.assertRaisesRegex(
            LiveInputError,
            "source_id=context; lane=game_context; "
            "invalid live context input",
        ):
            compile_live_game(
                game(),
                _compiled_game_bundle(
                    context={
                        "venue_id": "SEOUL-01",
                        "roof_state": "open-ish",
                    }
                ),
                fitted_priors(),
                repository_config(),
                "replay",
            )

    def test_nested_component_runtime_errors_follow_successful_game_materialization(
        self,
    ):
        cases = ("offense", "context")
        for component in cases:
            with self.subTest(component=component):
                requested = game()
                if component == "offense":
                    def add_probe(evidence):
                        evidence["away"]["hitters"]["players"][0][
                            "trusted_runtime_probe"
                        ] = _TrustedRuntimeProbe()

                    source_bundle = _compiled_game_bundle(
                        requested_game=requested,
                        evidence_mutator=add_probe,
                    )
                else:
                    source_bundle = _compiled_game_bundle(
                        requested_game=requested,
                        context={
                            "venue_id": "SEOUL-01",
                            "trusted_runtime_probe": _TrustedRuntimeProbe(),
                        },
                    )

                original = live_input_module._materialize_live_value
                requested_completed = []

                def fail_only_nested_probe(value):
                    if isinstance(value, _TrustedRuntimeProbe):
                        raise RuntimeError(
                            f"trusted {component} nested failure"
                        )
                    result = original(value)
                    if value is requested:
                        requested_completed.append(True)
                    return result

                with patch(
                    "analysis_tools.model_v2.live_input._materialize_live_value",
                    side_effect=fail_only_nested_probe,
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, f"trusted {component} nested failure"
                    ):
                        compile_live_game(
                            requested,
                            source_bundle,
                            fitted_priors(),
                            repository_config(),
                            "replay",
                        )
                self.assertEqual(requested_completed, [True])

    def test_nested_bullpen_runtime_error_follows_game_materialization(self):
        requested = game()

        def add_probe(evidence):
            evidence["away"]["bullpen"]["relievers"][0][
                "trusted_runtime_probe"
            ] = _TrustedRuntimeProbe()

        source_bundle = _compiled_game_bundle(
            requested_game=requested,
            evidence_mutator=add_probe,
        )
        original = live_input_module._materialize_live_value
        requested_completed = []

        def fail_only_nested_probe(value):
            if isinstance(value, _TrustedRuntimeProbe):
                raise RuntimeError("trusted bullpen nested failure")
            result = original(value)
            if value is requested:
                requested_completed.append(True)
            return result

        with patch(
            "analysis_tools.model_v2.live_input._materialize_live_value",
            side_effect=fail_only_nested_probe,
        ):
            with self.assertRaisesRegex(
                RuntimeError, "trusted bullpen nested failure"
            ):
                compile_live_game(
                    requested,
                    source_bundle,
                    fitted_priors(),
                    repository_config(),
                    "replay",
                )
        self.assertEqual(requested_completed, [True])

    def test_trusted_input_boundary_runtime_errors_remain_visible(self):
        targets = (
            "analysis_tools.model_v2.live_input._materialize_live_value",
            "analysis_tools.model_v2.live_input.LiveSourceBundle.reference",
            "analysis_tools.model_v2.live_input.LiveSourceBundle.payload",
        )
        for target in targets:
            with self.subTest(target=target):
                message = f"trusted failure in {target.rsplit('.', 1)[-1]}"
                with patch(target, side_effect=RuntimeError(message)):
                    with self.assertRaisesRegex(RuntimeError, message):
                        compile_live_game(
                            game(),
                            _compiled_game_bundle(),
                            fitted_priors(),
                            repository_config(),
                            "replay",
                        )

    def test_requested_game_cycle_is_a_stable_domain_error(self):
        requested = game()
        requested["cycle"] = requested

        with self.assertRaisesRegex(
            LiveInputError,
            "could not materialize requested game.*cyclic live input structure",
        ):
            compile_live_game(
                requested,
                _compiled_game_bundle(),
                fitted_priors(),
                repository_config(),
                "replay",
            )

    def test_component_timestamp_error_preserves_source_context(self):
        with self.assertRaisesRegex(
            LiveInputError,
            "source_id=evidence; lane=baseball_evidence; "
            "component /baseball_evidence/away/hitters/players/0.updated_at "
            "must be before first pitch",
        ):
            compile_live_game(
                game(),
                _compiled_game_bundle(hitter_row_updated_at=FIRST_PITCH),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

    def test_source_freshness_error_preserves_source_context(self):
        with self.assertRaisesRegex(
            LiveInputError,
            "source_id=evidence; lane=baseball_evidence; "
            "source captured_at must be before first pitch",
        ):
            compile_live_game(
                game(),
                _compiled_game_bundle(evidence_captured_at=FIRST_PITCH),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

    def test_multigame_source_bundles_select_game_and_merge_visual_lane(self):
        result = compile_live_game(
            game(),
            _multigame_compiled_bundle(),
            fitted_priors(),
            repository_config(),
            "replay",
        )

        self.assertEqual(result.thresholds["total"], 8.5)
        self.assertNotIn(
            "away_offense:partial_visual_players:0/9",
            result.quality["flags"],
        )
        self.assertGreater(
            result.response_detail["away"]["pitch_velocity"]["full_lineup"][
                "pitch_avg"
            ],
            result.response_detail["away"]["pitch_velocity"][
                "team_response_prior"
            ],
        )
        component_paths = result.source_timestamps["components"]
        self.assertIn("/visual_response/away/players/0", component_paths)
        self.assertFalse(
            any(
                path.startswith("/baseball_evidence/away/visual")
                for path in component_paths
            )
        )

    def test_multigame_lanes_reject_unknown_duplicate_and_malformed_rows(self):
        cases = (
            ("unknown", "20260721-UNKNOWN-GAME-99", "outside final snapshot"),
            ("duplicate", None, "duplicate game_id"),
            ("malformed", "../bad-game", "invalid game_id"),
        )
        for source_id in ("evidence", "market", "visual"):
            for corruption, replacement, message in cases:
                with self.subTest(source_id=source_id, corruption=corruption):
                    source_bundle = _multigame_compiled_bundle()
                    payloads = {
                        key: source_bundle.payload(key)
                        for key in source_bundle.references
                    }
                    rows = payloads[source_id]["games"]
                    if corruption == "duplicate":
                        rows.append(copy.deepcopy(rows[0]))
                    else:
                        rows[0]["game_id"] = replacement
                    object.__setattr__(source_bundle, "payloads", payloads)

                    with self.assertRaisesRegex(LiveInputError, message):
                        compile_live_game(
                            game(),
                            source_bundle,
                            fitted_priors(),
                            repository_config(),
                            "replay",
                        )

    def test_multigame_bundle_root_schema_is_validated(self):
        with self.assertRaisesRegex(
            LiveInputError, "baseball-evidence bundle schema_version"
        ):
            compile_live_game(
                game(),
                _multigame_compiled_bundle(
                    evidence_bundle_schema="wrong-bundle.v1"
                ),
                fitted_priors(),
                repository_config(),
                "replay",
            )

    def test_multigame_bundle_requires_exactly_one_requested_game_per_lane(self):
        cases = (
            (
                "baseball-evidence",
                {"duplicate_evidence": True},
                "duplicate game_id",
            ),
            (
                "market",
                {"missing_market": True},
                "exactly one requested game",
            ),
        )
        for lane, changes, message in cases:
            with self.subTest(lane=lane):
                with self.assertRaisesRegex(
                    LiveInputError, f"{lane}.*{message}"
                ):
                    compile_live_game(
                        game(),
                        _multigame_compiled_bundle(**changes),
                        fitted_priors(),
                        repository_config(),
                        "replay",
                    )

    def test_visual_lane_team_identity_mismatch_is_blocked(self):
        with self.assertRaisesRegex(
            LiveInputError, "visual.*home team identity mismatch"
        ):
            compile_live_game(
                game(),
                _multigame_compiled_bundle(visual_home_team_id="AWAY"),
                fitted_priors(),
                repository_config(),
                "replay",
            )

    def test_starter_report_normalizes_korean_handedness_aliases(self):
        def aliases(evidence):
            evidence["away"]["starter"]["profile"]["handedness"] = "좌투"
            evidence["home"]["starter"]["profile"]["handedness"] = "우완"

        result = compile_live_game(
            game(),
            _compiled_game_bundle(evidence_mutator=aliases),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertEqual(
            result.response_detail["home"]["opponent_starter"]["handedness"],
            "L",
        )
        self.assertEqual(
            result.response_detail["away"]["opponent_starter"]["handedness"],
            "R",
        )

    def test_invalid_or_conflicting_report_handedness_degrades_without_blocking(self):
        def invalid_report_fields(evidence):
            away = evidence["away"]["starter"]
            away["profile"]["handedness"] = "switch"
            away["identity"]["handedness"] = "L"
            home = evidence["home"]["starter"]
            home["profile"]["handedness"] = "R"
            home["identity"]["handedness"] = "L"

        result = compile_live_game(
            game(),
            _compiled_game_bundle(evidence_mutator=invalid_report_fields),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertIsNone(
            result.response_detail["home"]["opponent_starter"]["handedness"]
        )
        self.assertIsNone(
            result.response_detail["away"]["opponent_starter"]["handedness"]
        )
        self.assertIn(
            "home_response:opponent_starter_invalid_handedness",
            result.quality["flags"],
        )
        self.assertIn(
            "away_response:opponent_starter_conflicting_handedness",
            result.quality["flags"],
        )

    def test_replay_is_ineligible_and_preserves_original_timestamps(self):
        replay = compile_live_game(
            game(),
            _compiled_game_bundle(
                generated_at="2026-07-21T19:00:00+09:00",
                evidence_captured_at="2026-07-21T18:45:00+09:00",
            ),
            fitted_priors(),
            repository_config(),
            "replay",
        )

        self.assertFalse(replay.prospective_eligible)
        self.assertIn("retrospective_replay", replay.quality["flags"])
        self.assertEqual(
            replay.source_timestamps["manifest"]["generated_at"],
            "2026-07-21T19:00:00+09:00",
        )
        self.assertEqual(
            replay.source_timestamps["sources"]["evidence"]["captured_at"],
            "2026-07-21T18:45:00+09:00",
        )
        self.assertEqual(
            replay.source_timestamps["snapshot"]["source_captured_at"],
            "2026-07-21T17:30:00+09:00",
        )

    def test_duplicate_slots_and_unresolved_player_identity_are_blocked(self):
        duplicate = game(duplicate_home_slot=True)
        with self.assertRaisesRegex(LiveInputError, "lineup slots"):
            compile_live_game(
                duplicate,
                _compiled_game_bundle(duplicate),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

        unresolved = game(unknown_hitter=True)
        unresolved["home_lineup"]["players"][-1].pop("player_id")
        with self.assertRaisesRegex(LiveInputError, "unresolved player identity"):
            compile_live_game(
                unresolved,
                _compiled_game_bundle(unresolved),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

    def test_missing_ids_resolve_by_exact_team_and_normalized_name(self):
        requested = game()
        requested["away_lineup"]["players"][0].pop("player_id")
        requested["away_lineup"]["players"][0]["name"] = "  AWAY   Hitter 1  "

        result = compile_live_game(
            requested,
            _compiled_game_bundle(requested),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertEqual(
            result.response_detail["away"]["lineup"][0]["player_id"],
            "AWAY-H1",
        )

    def test_missing_ids_use_unicode_casefold_without_changing_korean_names(self):
        latin = game()
        latin["away_lineup"]["players"][0].pop("player_id")
        latin["away_lineup"]["players"][0]["name"] = "away hitter 1"

        korean = game()
        korean["away_lineup"]["players"][0].pop("player_id")
        korean["away_lineup"]["players"][0]["name"] = "  김민수  "

        def korean_evidence(evidence):
            evidence["away"]["hitters"]["players"][0]["name"] = "김민수"

        cases = (
            (latin, _compiled_game_bundle(latin)),
            (
                korean,
                _compiled_game_bundle(korean, evidence_mutator=korean_evidence),
            ),
        )
        for requested, source_bundle in cases:
            with self.subTest(name=requested["away_lineup"]["players"][0]["name"]):
                result = compile_live_game(
                    requested,
                    source_bundle,
                    fitted_priors(),
                    repository_config(),
                    "prospective",
                )
                self.assertEqual(
                    result.response_detail["away"]["lineup"][0]["player_id"],
                    "AWAY-H1",
                )

    def test_valid_explicit_hitter_id_does_not_require_display_name(self):
        requested = game()
        requested["away_lineup"]["players"][0].pop("name")

        result = compile_live_game(
            requested,
            _compiled_game_bundle(requested),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertEqual(
            result.response_detail["away"]["lineup"][0]["player_id"],
            "AWAY-H1",
        )

    def test_valid_explicit_starter_id_does_not_require_display_name(self):
        requested = game()
        requested["away_starter"] = {
            "player_id": "AWAY-SP",
            "team_id": "AWAY",
        }

        result = compile_live_game(
            requested,
            _compiled_game_bundle(requested),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertEqual(
            result.baseball_input["away_starter"]["starter_id"], "AWAY-SP"
        )

    def test_explicit_wrong_player_id_is_not_replaced_by_name_match(self):
        requested = game()
        requested["away_lineup"]["players"][0]["player_id"] = "WRONG-ID"

        with self.assertRaisesRegex(LiveInputError, "unresolved player identity"):
            compile_live_game(
                requested,
                _compiled_game_bundle(requested),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

        wrong_starter = game()
        wrong_starter["away_starter"] = {
            "player_id": "WRONG-STARTER-ID",
            "name": "AWAY Starter",
            "team_id": "AWAY",
        }
        with self.assertRaisesRegex(LiveInputError, "unresolved player identity"):
            compile_live_game(
                wrong_starter,
                _compiled_game_bundle(wrong_starter),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

    def test_prospective_rejects_final_or_referenced_source_at_first_pitch(self):
        cases = (
            {
                "generated_at": FIRST_PITCH,
                "evidence_captured_at": "2026-07-21T17:15:00+09:00",
            },
            {
                "generated_at": "2026-07-21T17:30:00+09:00",
                "evidence_captured_at": FIRST_PITCH,
            },
        )
        for timestamps in cases:
            with self.subTest(timestamps=timestamps):
                with self.assertRaisesRegex(LiveInputError, "before first pitch"):
                    compile_live_game(
                        game(),
                        _compiled_game_bundle(**timestamps),
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )

    def test_prospective_rejects_late_or_non_kst_component_freshness(self):
        cases = (
            {"batting_cycle_as_of": "2026-07-21T20:00:00+09:00"},
            {"bullpen_as_of": "2026-07-21T20:00:00+09:00"},
            {"hitter_generated_at": "2026-07-21T20:00:00+09:00"},
            {"hitter_row_updated_at": "2026-07-21T20:00:00+09:00"},
            {"visual_row_captured_at": "2026-07-21T20:00:00+09:00"},
            {"reliever_row_as_of": "2026-07-21T20:00:00+09:00"},
            {"bullpen_effective_date": "2026-07-21T20:00:00+09:00"},
            {"evidence_generated_at": "2026-07-21T20:00:00+09:00"},
            {"market_generated_at": "2026-07-21T20:00:00+09:00"},
            {
                "context": {"venue_id": "SEOUL-01"},
                "context_generated_at": "2026-07-21T20:00:00+09:00",
            },
            {"batting_cycle_as_of": "2026-07-21T17:00:00"},
        )
        for timestamps in cases:
            with self.subTest(timestamps=timestamps):
                with self.assertRaisesRegex(
                    LiveInputError, "component.*(before first pitch|KST)"
                ):
                    compile_live_game(
                        game(),
                        _compiled_game_bundle(**timestamps),
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )

    def test_component_freshness_is_retained_without_scanning_historical_dates(self):
        def add_historical_date(evidence):
            evidence["away"]["hitters"]["players"][0]["date_of_birth"] = (
                "2099-01-01T00:00:00+09:00"
            )

        result = compile_live_game(
            game(),
            _compiled_game_bundle(
                hitter_row_updated_at="2026-07-21T17:01:00+09:00",
                visual_row_captured_at="2026-07-21T17:02:00+09:00",
                reliever_row_as_of="2026-07-21T17:03:00+09:00",
                bullpen_effective_date="2026-07-21T17:04:00+09:00",
                evidence_mutator=add_historical_date,
            ),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        components = result.source_timestamps["components"]
        self.assertEqual(
            components["/baseball_evidence/away/batting_cycle"]["as_of"],
            "2026-07-20T18:00:00+09:00",
        )
        expected_rows = {
            (
                "/baseball_evidence/away/hitters/players/0",
                "updated_at",
            ): "2026-07-21T17:01:00+09:00",
            (
                "/baseball_evidence/home/visual/players/0",
                "captured_at",
            ): "2026-07-21T17:02:00+09:00",
            (
                "/baseball_evidence/away/bullpen/relievers/0",
                "as_of",
            ): "2026-07-21T17:03:00+09:00",
            (
                "/baseball_evidence/home/bullpen",
                "effective_date",
            ): "2026-07-21T17:04:00+09:00",
        }
        for (path, field), timestamp in expected_rows.items():
            with self.subTest(path=path, field=field):
                self.assertEqual(components[path][field], timestamp)
        self.assertEqual(
            result.quality["component_timestamps"],
            result.source_timestamps["components"],
        )
        self.assertNotIn("date_of_birth", repr(result.source_timestamps))

    def test_timestamp_audit_namespaces_prevent_source_and_component_collisions(self):
        result = compile_live_game(
            game(),
            _compiled_game_bundle(
                evidence_source_id="manifest_generated_at",
                hitter_row_updated_at="2026-07-21T17:05:00+09:00",
                context={
                    "venue_id": "SEOUL-01",
                    "source_timestamps": {
                        "/baseball_evidence/away/hitters/players/0": (
                            "2026-07-21T17:06:00+09:00"
                        )
                    },
                },
            ),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        audit = result.source_timestamps
        self.assertEqual(
            audit["manifest"]["generated_at"], "2026-07-21T17:30:00+09:00"
        )
        self.assertEqual(
            audit["sources"]["manifest_generated_at"]["captured_at"],
            "2026-07-21T17:15:00+09:00",
        )
        self.assertEqual(
            audit["components"]["/baseball_evidence/away/hitters/players/0"][
                "updated_at"
            ],
            "2026-07-21T17:05:00+09:00",
        )
        self.assertEqual(
            audit["components"]["/game_context/context/source_timestamps"][
                "/baseball_evidence/away/hitters/players/0"
            ],
            "2026-07-21T17:06:00+09:00",
        )

    def test_prospective_rejects_late_freshness_anywhere_in_consumed_roots(self):
        def snapshot_root(requested):
            requested["updated_at"] = "2026-07-21T20:00:00+09:00"

        def lineup_container(requested):
            requested["away_lineup"]["updated_at"] = (
                "2026-07-21T20:00:00+09:00"
            )

        def lineup_player(requested):
            requested["away_lineup"]["players"][0]["updated_at"] = (
                "2026-07-21T20:00:00+09:00"
            )

        def starter(requested):
            requested["away_starter"] = copy.deepcopy(
                baseball_evidence()["away"]["starter"]["identity"]
            )
            requested["away_starter"]["updated_at"] = (
                "2026-07-21T20:00:00+09:00"
            )

        def away_evidence(evidence):
            evidence["away"]["updated_at"] = "2026-07-21T20:00:00+09:00"

        def home_evidence(evidence):
            evidence["home"]["updated_at"] = "2026-07-21T20:00:00+09:00"

        cases = (
            ("snapshot", snapshot_root, None),
            ("lineup container", lineup_container, None),
            ("lineup player", lineup_player, None),
            ("starter", starter, None),
            ("away evidence", None, away_evidence),
            ("home evidence", None, home_evidence),
        )
        for label, request_mutator, evidence_mutator in cases:
            with self.subTest(label=label):
                requested = game()
                if request_mutator is not None:
                    request_mutator(requested)
                with self.assertRaisesRegex(
                    LiveInputError, "component.*before first pitch"
                ):
                    compile_live_game(
                        requested,
                        _compiled_game_bundle(
                            requested, evidence_mutator=evidence_mutator
                        ),
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )

    def test_consumed_root_freshness_is_audited_with_stable_paths(self):
        requested = game()
        requested["updated_at"] = "2026-07-21T17:00:00+09:00"
        requested["away_lineup"]["updated_at"] = "2026-07-21T17:01:00+09:00"
        requested["away_lineup"]["players"][0]["updated_at"] = (
            "2026-07-21T17:02:00+09:00"
        )
        requested["away_starter"] = copy.deepcopy(
            baseball_evidence()["away"]["starter"]["identity"]
        )
        requested["away_starter"]["updated_at"] = (
            "2026-07-21T17:03:00+09:00"
        )

        def evidence_timestamps(evidence):
            evidence["away"]["updated_at"] = "2026-07-21T17:04:00+09:00"
            evidence["home"]["updated_at"] = "2026-07-21T17:05:00+09:00"

        result = compile_live_game(
            requested,
            _compiled_game_bundle(
                requested, evidence_mutator=evidence_timestamps
            ),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        components = result.source_timestamps["components"]
        expected = {
            "/final_snapshot": "2026-07-21T17:00:00+09:00",
            "/final_snapshot/away_lineup": "2026-07-21T17:01:00+09:00",
            "/final_snapshot/away_lineup/players/0": (
                "2026-07-21T17:02:00+09:00"
            ),
            "/final_snapshot/away_starter": "2026-07-21T17:03:00+09:00",
            "/baseball_evidence/away": "2026-07-21T17:04:00+09:00",
            "/baseball_evidence/home": "2026-07-21T17:05:00+09:00",
        }
        for path, timestamp in expected.items():
            with self.subTest(path=path):
                self.assertEqual(components[path]["updated_at"], timestamp)

    def test_future_freshness_in_unconsumed_source_is_ignored(self):
        result = compile_live_game(
            game(),
            _compiled_game_bundle(ignored_source=True),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertTrue(result.prospective_eligible)
        self.assertNotIn("ignored", result.source_timestamps["sources"])
        self.assertNotIn("2026-07-21T20:00:00+09:00", repr(result.source_timestamps))

    def test_top_level_visual_sequence_freshness_is_consumed_and_audited(self):
        baseline = compile_live_game(
            game(),
            _compiled_game_bundle(),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        def visual_sequence(timestamp):
            def mutate(evidence):
                rows = evidence["away"]["visual"]["players"]
                rows[0]["pitch_responses"][0]["avg"] = 0.49
                rows[0]["as_of"] = timestamp
                evidence["away"]["visual"] = rows

            return mutate

        accepted = compile_live_game(
            game(),
            _compiled_game_bundle(
                evidence_mutator=visual_sequence("2026-07-21T17:10:00+09:00")
            ),
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        self.assertNotEqual(
            accepted.baseball_input["away_offense"],
            baseline.baseball_input["away_offense"],
        )

        for timestamp in ("2026-07-21T20:00:00+09:00", "not-a-timestamp"):
            with self.subTest(timestamp=timestamp):
                with self.assertRaisesRegex(LiveInputError, "component.*(before|KST)"):
                    compile_live_game(
                        game(),
                        _compiled_game_bundle(
                            evidence_mutator=visual_sequence(timestamp)
                        ),
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )
        with self.subTest(timestamp="accepted audit"):
            self.assertEqual(
                accepted.source_timestamps["components"][
                    "/baseball_evidence/away/visual/0"
                ]["as_of"],
                "2026-07-21T17:10:00+09:00",
            )

    def test_nested_visual_response_freshness_is_consumed_and_audited(self):
        baseline = compile_live_game(
            game(),
            _compiled_game_bundle(),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        def nested_visual(timestamp):
            def mutate(evidence):
                response = evidence["away"]["visual"]["players"][0][
                    "pitch_responses"
                ][0]
                response["avg"] = 0.49
                response["captured_at"] = timestamp

            return mutate

        accepted = compile_live_game(
            game(),
            _compiled_game_bundle(
                evidence_mutator=nested_visual("2026-07-21T17:11:00+09:00")
            ),
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        self.assertNotEqual(
            accepted.baseball_input["away_offense"],
            baseline.baseball_input["away_offense"],
        )

        with self.subTest(timestamp="late"):
            with self.assertRaisesRegex(
                LiveInputError, "component.*before first pitch"
            ):
                compile_live_game(
                    game(),
                    _compiled_game_bundle(
                        evidence_mutator=nested_visual(
                            "2026-07-21T20:00:00+09:00"
                        )
                    ),
                    fitted_priors(),
                    repository_config(),
                    "prospective",
                )
        with self.subTest(timestamp="accepted audit"):
            path = "/baseball_evidence/away/visual/players/0/pitch_responses/0"
            self.assertEqual(
                accepted.source_timestamps["components"][path]["captured_at"],
                "2026-07-21T17:11:00+09:00",
            )

    def test_nested_reliever_appearance_freshness_is_consumed_and_audited(self):
        baseline = compile_live_game(
            game(),
            _compiled_game_bundle(),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        def tired_reliever(timestamp):
            def mutate(evidence):
                evidence["away"]["bullpen"]["relievers"][0][
                    "recent_appearances"
                ] = [
                    {
                        "days_ago": 1,
                        "pitches": 30,
                        "runs": 0,
                        "as_of": timestamp,
                    },
                    {"days_ago": 2, "pitches": 24, "runs": 0},
                ]

            return mutate

        accepted = compile_live_game(
            game(),
            _compiled_game_bundle(
                evidence_mutator=tired_reliever("2026-07-21T17:12:00+09:00")
            ),
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        self.assertGreater(
            accepted.baseball_input["bullpen"]["away"]["late_runs"],
            baseline.baseball_input["bullpen"]["away"]["late_runs"],
        )

        with self.subTest(timestamp="late"):
            with self.assertRaisesRegex(
                LiveInputError, "component.*before first pitch"
            ):
                compile_live_game(
                    game(),
                    _compiled_game_bundle(
                        evidence_mutator=tired_reliever(
                            "2026-07-21T20:00:00+09:00"
                        )
                    ),
                    fitted_priors(),
                    repository_config(),
                    "prospective",
                )
        with self.subTest(timestamp="accepted audit"):
            path = "/baseball_evidence/away/bullpen/relievers/0/recent_appearances/0"
            self.assertEqual(
                accepted.source_timestamps["components"][path]["as_of"],
                "2026-07-21T17:12:00+09:00",
            )

    def test_recursive_freshness_ignores_unrelated_nested_date_fields(self):
        def historical_dates(evidence):
            player = evidence["away"]["visual"]["players"][0]
            player["birth_date"] = "2099-01-01T00:00:00+09:00"
            player["pitch_responses"][0]["game_date"] = (
                "2099-01-01T00:00:00+09:00"
            )

        result = compile_live_game(
            game(),
            _compiled_game_bundle(evidence_mutator=historical_dates),
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        self.assertNotIn("birth_date", repr(result.source_timestamps))
        self.assertNotIn("game_date", repr(result.source_timestamps))

    def test_prospective_requires_confirmed_final_lineups(self):
        projected = game()
        projected["away_lineup"]["status"] = "projected"
        not_final = game()
        not_final["home_lineup"]["final_lineup"] = False

        for requested in (projected, not_final):
            with self.subTest(lineup=requested):
                with self.assertRaisesRegex(LiveInputError, "final lineup"):
                    compile_live_game(
                        requested,
                        _compiled_game_bundle(requested),
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )

    def test_source_lanes_are_selected_by_reference_kind(self):
        shaped_market = compile_live_game(
            game(),
            _compiled_game_bundle(market_has_teams=True),
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        self.assertEqual(shaped_market.baseball_input["away_team"], "AWAY")

        with self.assertRaisesRegex(LiveInputError, "baseball_evidence"):
            compile_live_game(
                game(),
                _compiled_game_bundle(evidence_kind="market_thresholds"),
                fitted_priors(),
                repository_config(),
                "prospective",
            )
        with self.assertRaisesRegex(LiveInputError, "unknown source kind"):
            compile_live_game(
                game(),
                _compiled_game_bundle(unknown_source=True),
                fitted_priors(),
                repository_config(),
                "prospective",
            )
        for duplicate in ({"extra_evidence": True}, {"extra_market": True}):
            with self.subTest(duplicate=duplicate):
                with self.assertRaisesRegex(LiveInputError, "duplicate source kind"):
                    compile_live_game(
                        game(),
                        _compiled_game_bundle(**duplicate),
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )

    def test_hostile_source_payload_materialization_uses_domain_error(self):
        source_bundle = _compiled_game_bundle()
        hostile_payloads = dict(source_bundle.payloads)
        hostile_payloads["evidence"] = _BrokenMapping()
        object.__setattr__(source_bundle, "payloads", hostile_payloads)

        with self.assertRaisesRegex(
            LiveInputError,
            "source_id=evidence; lane=baseball_evidence; "
            "could not materialize source payload",
        ) as captured:
            compile_live_game(
                game(),
                source_bundle,
                fitted_priors(),
                repository_config(),
                "prospective",
            )
        self.assertIn(
            "_MaterializationError", _exception_type_chain(captured.exception)
        )
        self.assertEqual(
            _exception_type_chain(captured.exception)[-1], "RuntimeError"
        )

    def test_hostile_source_reference_validation_uses_domain_error(self):
        source_bundle = _compiled_game_bundle()
        object.__setattr__(source_bundle, "references", _BrokenMapping())

        with self.assertRaisesRegex(
            LiveInputError,
            "source_id=final; lane=final_snapshot; "
            "could not validate source reference",
        ) as captured:
            compile_live_game(
                game(),
                source_bundle,
                fitted_priors(),
                repository_config(),
                "replay",
            )
        self.assertIn(
            "_MaterializationError", _exception_type_chain(captured.exception)
        )
        self.assertEqual(
            _exception_type_chain(captured.exception)[-1], "RuntimeError"
        )

    def test_hostile_requested_game_materialization_uses_domain_error(self):
        result = compile_live_game(
            _HostileGetMapping(game()),
            _compiled_game_bundle(),
            fitted_priors(),
            repository_config(),
            "replay",
        )
        self.assertEqual(result.baseball_input["away_team"], "AWAY")

        with self.assertRaisesRegex(
            LiveInputError, "could not materialize requested game"
        ) as captured:
            compile_live_game(
                _BrokenMapping(),
                _compiled_game_bundle(),
                fitted_priors(),
                repository_config(),
                "replay",
            )
        self.assertIn(
            "_MaterializationError", _exception_type_chain(captured.exception)
        )
        self.assertEqual(
            _exception_type_chain(captured.exception)[-1], "RuntimeError"
        )

    def test_context_payload_game_identity_must_match_before_consumption(self):
        with self.assertRaisesRegex(LiveInputError, "context.*game identity"):
            compile_live_game(
                game(),
                _compiled_game_bundle(
                    context={"venue_id": "SEOUL-01"},
                    context_game_id="OTHER-GAME",
                ),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

    def test_only_market_source_populates_thresholds(self):
        result = compile_live_game(
            game(total=8.5),
            _compiled_game_bundle(
                game(total=8.5),
                market_thresholds={"total": 9.5, "odds": {"home": 1.7}},
            ),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertEqual(result.thresholds["total"], 9.5)

    def test_market_metadata_is_separate_and_cannot_change_baseball_input(self):
        baseline_game = game(total=8.5, odds={"away": 1.95, "home": 1.85})
        changed_game = game(total=11.5, odds={"away": 9.99, "home": 1.01})
        baseline = compile_live_game(
            baseline_game,
            _compiled_game_bundle(baseline_game),
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        changed = compile_live_game(
            changed_game,
            _compiled_game_bundle(changed_game),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertEqual(baseline.baseball_input, changed.baseball_input)
        self.assertNotEqual(baseline.thresholds, changed.thresholds)
        self.assertNotIn("market", repr(baseline.baseball_input).lower())
        self.assertNotIn("odds", repr(baseline.response_detail).lower())

        nonfinite_market = game(total=math.nan)
        with self.assertRaisesRegex(LiveInputError, "thresholds.*finite"):
            compile_live_game(
                nonfinite_market,
                _compiled_game_bundle(nonfinite_market),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

    def test_market_only_final_source_hash_change_does_not_change_offense_lineage(self):
        baseline_game = game(total=8.5, odds={"away": 1.95, "home": 1.85})
        changed_game = game(total=11.5, odds={"away": 9.99, "home": 1.01})
        baseline_bundle = _compiled_game_bundle(baseline_game)
        changed_bundle = _compiled_game_bundle(changed_game)
        changed_references = dict(changed_bundle.references)
        changed_references["final"] = changed_references["final"].model_copy(
            update={"sha256": "sha256:" + "e" * 64}
        )
        changed_references["market"] = changed_references["market"].model_copy(
            update={"sha256": "sha256:" + "f" * 64}
        )
        changed_bundle = LiveSourceBundle(
            manifest=changed_bundle.manifest.model_copy(
                update={"sources": tuple(changed_references.values())}
            ),
            repository_root=changed_bundle.repository_root,
            references=changed_references,
            payloads={
                source_id: changed_bundle.payload(source_id)
                for source_id in changed_references
            },
        )

        baseline = compile_live_game(
            baseline_game,
            baseline_bundle,
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        changed = compile_live_game(
            changed_game,
            changed_bundle,
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertEqual(baseline.baseball_input, changed.baseball_input)
        self.assertNotEqual(baseline.thresholds, changed.thresholds)

    def test_explicit_identity_name_and_global_id_must_match_evidence(self):
        wrong_name = game()
        wrong_name["away_lineup"]["players"][0]["name"] = "AWAY Hitter 2"
        with self.assertRaisesRegex(LiveInputError, "player identity.*name"):
            compile_live_game(
                wrong_name,
                _compiled_game_bundle(wrong_name),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

        wrong_starter_name = game()
        wrong_starter_name["away_starter"] = {
            "player_id": "AWAY-SP",
            "name": "Different Starter",
            "team_id": "AWAY",
        }
        with self.assertRaisesRegex(LiveInputError, "starter.*name"):
            compile_live_game(
                wrong_starter_name,
                _compiled_game_bundle(wrong_starter_name),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

        duplicate = game()
        duplicate["home_lineup"]["players"][0]["player_id"] = "AWAY-H1"

        def duplicate_global_id(evidence):
            evidence["home"]["hitters"]["players"][0]["player_id"] = "AWAY-H1"

        with self.assertRaisesRegex(LiveInputError, "global player identities"):
            compile_live_game(
                duplicate,
                _compiled_game_bundle(
                    duplicate, evidence_mutator=duplicate_global_id
                ),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

    def test_lineup_reporting_uses_identity_allowlist(self):
        baseline_game = game()
        injected_game = game()
        injected_game["away_lineup"]["players"][0].update(
            {
                "odds": 9.99,
                "price": 1200,
                "line": -1.5,
                "metadata": {"secret": "market"},
            }
        )
        baseline = compile_live_game(
            baseline_game,
            _compiled_game_bundle(baseline_game),
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        injected = compile_live_game(
            injected_game,
            _compiled_game_bundle(injected_game),
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        self.assertEqual(baseline.baseball_input, injected.baseball_input)
        self.assertEqual(baseline.response_detail, injected.response_detail)
        self.assertEqual(
            set(injected.response_detail["away"]["lineup"][0]),
            {"slot", "player_id", "name"},
        )

    def test_lineup_reporting_rejects_non_scalar_allowed_fields(self):
        for invalid_position in ({"odds": 9.99}, ["CF"], True):
            with self.subTest(position=invalid_position):
                requested = game()
                requested["away_lineup"]["players"][0]["position"] = (
                    invalid_position
                )
                with self.assertRaisesRegex(
                    LiveInputError, "lineup reporting position"
                ):
                    compile_live_game(
                        requested,
                        _compiled_game_bundle(requested),
                        fitted_priors(),
                        repository_config(),
                        "prospective",
                    )

        valid = game()
        valid["away_lineup"]["players"][0]["position"] = "CF"
        result = compile_live_game(
            valid,
            _compiled_game_bundle(valid),
            fitted_priors(),
            repository_config(),
            "prospective",
        )
        self.assertEqual(
            result.response_detail["away"]["lineup"][0]["position"], "CF"
        )

    def test_team_cross_wiring_and_unknown_mode_are_blocked(self):
        requested = game()

        with self.assertRaisesRegex(LiveInputError, "team identity"):
            compile_live_game(
                requested,
                _compiled_game_bundle(requested, crosswire_home_hitters=True),
                fitted_priors(),
                repository_config(),
                "prospective",
            )
        with self.assertRaisesRegex(LiveInputError, "mode"):
            compile_live_game(
                game(),
                _compiled_game_bundle(),
                fitted_priors(),
                repository_config(),
                "backfill",
            )

    def test_referenced_source_game_identity_must_match(self):
        with self.assertRaisesRegex(LiveInputError, "source.*game identity"):
            compile_live_game(
                game(),
                _compiled_game_bundle(
                    evidence_reference_game_id="20260721-OTHER-GAME-01"
                ),
                fitted_priors(),
                repository_config(),
                "prospective",
            )

    def test_result_contract_is_defensive_and_keeps_separate_provenance(self):
        requested = game()
        source_bundle = _compiled_game_bundle(requested)
        result = compile_live_game(
            requested,
            source_bundle,
            fitted_priors(),
            repository_config(),
            "prospective",
        )

        copied_payload = source_bundle.payload("market")
        copied_payload["thresholds"]["total"] = 99.0
        with self.assertRaises(TypeError):
            result.baseball_input["home_team"] = "CHANGED"
        with self.assertRaises(TypeError):
            result.response_detail["home"]["lineup"][0]["player_id"] = "CHANGED"
        self.assertEqual(result.thresholds["total"], 8.5)
        self.assertEqual(result.fitted_provenance["fitted_artifact_hash"], SHA_C)
        self.assertEqual(result.source_hashes, tuple(sorted((SHA_A, SHA_B, SHA_D))))
        self.assertTrue(result.prospective_eligible)


if __name__ == "__main__":
    unittest.main()
