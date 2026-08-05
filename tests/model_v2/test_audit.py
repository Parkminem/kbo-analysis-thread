from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest

import analysis_tools.model_v2.audit as audit_module
from analysis_tools.model_v2.audit import (
    ComponentResult,
    InsufficientEvidence,
    assign_grade,
    baseruns_supports_class,
    build_component_results,
    bullpen_entry_matches,
    classify_tertile,
    decisive_bullpen_effect,
    finalize_grade,
    grade_game,
    interval_contains,
    margin_class,
    observed_margin_class,
    weighted_script_score,
)
from analysis_tools.model_v2.config import load_config
from analysis_tools.model_v2.reference_stats import (
    TertileCutpoints,
    validate_reference_statistics,
)
from analysis_tools.model_v2.schemas import (
    ComponentName,
    PostgameArtifact,
    PregameArtifact,
    PrimaryCause,
    RelieverLine,
    ScriptGrade,
)


ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "model_v2"
KST = timezone(timedelta(hours=9))
HASH_A = "sha256:" + "a" * 64
HASH_B = "sha256:" + "b" * 64
HASH_C = "sha256:" + "c" * 64


def _load_json(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _reference_stats():
    fixture = _load_json("reference_stats.json")
    source = ROOT / fixture.pop("source_artifact")
    artifact = validate_reference_statistics(source)
    assert artifact.traffic_cutpoints == TertileCutpoints(
        **fixture["traffic_cutpoints"]
    )
    assert artifact.scoreboard_conversion_cutpoints == TertileCutpoints(
        **fixture["scoreboard_conversion_cutpoints"]
    )
    assert (
        artifact.league_relief_runs_per_inning
        == fixture["league_relief_runs_per_inning"]
    )
    assert artifact.content_hash == fixture["content_hash"]
    return artifact


def _pregame(claims, selections=(), *, model_version="legacy-v1"):
    return PregameArtifact.model_validate(
        {
            "schema_version": "2.0",
            "model_version": model_version,
            "game_id": "20260709-AWAY-HOME",
            "scheduled_first_pitch": datetime(2026, 7, 9, 18, 30, tzinfo=KST),
            "generated_at": datetime(2026, 7, 9, 17, 30, tzinfo=KST),
            "phase": "FINAL",
            "immutable": True,
            "home_team": {"team_id": "HOME", "name": "Home"},
            "away_team": {"team_id": "AWAY", "name": "Away"},
            "home_starter": {
                "player_id": "HOME-SP",
                "team_id": "HOME",
                "name": "Home Starter",
            },
            "away_starter": {
                "player_id": "AWAY-SP",
                "team_id": "AWAY",
                "name": "Away Starter",
            },
            "lineups": {},
            "bullpen": {},
            "park_weather": {},
            "market_thresholds": {
                "full_game_handicap": 1.5,
                "full_game_handicap_team_id": "HOME",
                "full_game_total": 8.5,
            },
            "market_selections": selections,
            "source_snapshots": [
                {
                    "source_name": "legacy-session",
                    "sha256": HASH_A,
                    "captured_at": datetime(2026, 7, 9, 17, 0, tzinfo=KST),
                }
            ],
            "features": {"audit_claims": claims},
            "prediction_intervals": {
                "home_runs": {"lower": 1, "median": 4, "upper": 8, "coverage": 0.7},
                "away_runs": {"lower": 1, "median": 3, "upper": 8, "coverage": 0.7},
                "total_runs": {"lower": 3, "median": 7, "upper": 12, "coverage": 0.7},
            },
            "segment_predictions": [
                {
                    "segment": "FIRST_FIVE",
                    "expected_home_runs": 2,
                    "expected_away_runs": 2,
                    "home_win_probability": 0.5,
                },
                {
                    "segment": "FULL_GAME",
                    "expected_home_runs": 4,
                    "expected_away_runs": 3,
                    "home_win_probability": 0.55,
                },
            ],
            "data_quality_flags": [],
            "baseball_input_hash": HASH_B,
        }
    )


def _pitcher_line(player_id, team_id, outs, runs):
    return {
        "player_id": player_id,
        "team_id": team_id,
        "outs": outs,
        "batters_faced": max(outs + 5, 18),
        "pitches": 80,
        "hits": min(runs + 3, 8),
        "doubles": 1,
        "triples": 0,
        "home_runs": 1 if runs else 0,
        "walks": 2,
        "hit_by_pitch": 0,
        "strikeouts": 4,
        "runs": runs,
    }


def _postgame(actual, reference_revision):
    home_by_inning = actual["home_runs_by_inning"]
    away_by_inning = actual["away_runs_by_inning"]
    final_home = sum(value for value in home_by_inning if value is not None)
    final_away = sum(away_by_inning)
    first_five_home = sum(home_by_inning[:5])
    first_five_away = sum(away_by_inning[:5])

    team_lines = []
    for side, team_id in (("home", "HOME"), ("away", "AWAY")):
        source = actual[f"{side}_team"]
        team_lines.append(
            {
                "team_id": team_id,
                "hits": source["hits"],
                "walks": source["walks"],
                "hit_by_pitch": source["hit_by_pitch"],
                "extra_base_hits": min(3, source["hits"]),
                "home_runs": min(1, source["hits"]),
                "grounded_into_double_plays": 2,
                "left_on_base": max(6, source["hits"] + source["walks"] - source["runs"]),
                "stolen_bases": 0,
                "caught_stealing": 0,
                "errors": source.get("errors", 0),
                "runs": source["runs"],
            }
        )

    relievers = []
    for side, team_id in (("home", "HOME"), ("away", "AWAY")):
        source = actual[f"{side}_reliever"]
        line = {
            "player_id": f"{team_id}-RP",
            "team_id": team_id,
            "role": "RELIEF",
            "entry_inning": source["entry_inning"],
            "pitches": 35,
            "inherited_runners": source.get("inherited_runners", 0),
            "runs": source["runs"],
        }
        if "outs" in source:
            line["outs"] = source["outs"]
        relievers.append(line)

    re24 = None
    if "home_re24" in actual and "away_re24" in actual:
        re24 = [
            {"team_id": "HOME", "value": actual["home_re24"]},
            {"team_id": "AWAY", "value": actual["away_re24"]},
        ]

    return PostgameArtifact.model_validate(
        {
            "schema_version": "2.0",
            "model_version": "postgame-v1",
            "game_id": "20260709-AWAY-HOME",
            "home_team": {"team_id": "HOME", "name": "Home"},
            "away_team": {"team_id": "AWAY", "name": "Away"},
            "official_status": "FINAL",
            "completed_at": datetime(2026, 7, 9, 22, 0, tzinfo=KST),
            "final_score": {"home": final_home, "away": final_away},
            "first_five_score": {"home": first_five_home, "away": first_five_away},
            "inning_scores": [
                {"inning": index + 1, "home": home, "away": away}
                for index, (home, away) in enumerate(
                    zip(home_by_inning, away_by_inning, strict=True)
                )
            ],
            "starter_lines": [
                _pitcher_line(
                    "HOME-SP",
                    "HOME",
                    actual["home_starter"]["outs"],
                    actual["home_starter"]["runs"],
                ),
                _pitcher_line(
                    "AWAY-SP",
                    "AWAY",
                    actual["away_starter"]["outs"],
                    actual["away_starter"]["runs"],
                ),
            ],
            "reliever_lines": relievers,
            "team_lines": team_lines,
            "base_runs": [
                {"team_id": "HOME", "value": actual["home_base_runs"]},
                {"team_id": "AWAY", "value": actual["away_base_runs"]},
            ],
            "re24": re24,
            "exclusion_reasons": ["re24_incomplete"] if re24 is None else [],
            "source_snapshots": [
                {
                    "source_name": "official-box",
                    "sha256": HASH_C,
                    "captured_at": datetime(2026, 7, 9, 22, 5, tzinfo=KST),
                }
            ],
            "reference_stats_revision": reference_revision,
        }
    )


def _cancelled_postgame(reference_revision):
    return PostgameArtifact.model_validate(
        {
            "schema_version": "2.0",
            "model_version": "postgame-v1",
            "game_id": "20260709-AWAY-HOME",
            "home_team": {"team_id": "HOME", "name": "Home"},
            "away_team": {"team_id": "AWAY", "name": "Away"},
            "official_status": "CANCELLED",
            "exclusion_reasons": ["cancelled"],
            "source_snapshots": [
                {
                    "source_name": "official-box",
                    "sha256": HASH_C,
                    "captured_at": datetime(2026, 7, 9, 22, 5, tzinfo=KST),
                }
            ],
            "reference_stats_revision": reference_revision,
        }
    )


class ScriptScoringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = _load_json("audit_cases.json")

    def _components(self, name):
        return {
            key: ComponentResult(**item)
            for key, item in self.cases["aggregate_boundaries"][name].items()
        }

    def test_score_75_without_inversion_is_a(self):
        result = finalize_grade(
            self._components("score_75"),
            primary_source_supported=True,
            primary_source_inverted=False,
            starter_collapse_inverted=False,
        )

        self.assertEqual(result.score, 75.0)
        self.assertEqual(result.grade, ScriptGrade.A)

    def test_score_75_with_primary_inversion_is_b(self):
        result = finalize_grade(
            self._components("score_75"),
            primary_source_supported=True,
            primary_source_inverted=True,
            starter_collapse_inverted=False,
        )

        self.assertEqual(result.score, 75.0)
        self.assertEqual(result.grade, ScriptGrade.B)

    def test_score_44_99_is_c(self):
        self.assertEqual(
            assign_grade(
                44.99,
                primary_source_supported=True,
                primary_inversion=False,
                timing_inversion=False,
                starter_inversion=False,
                central_scenario_reversed=False,
                side_supported=True,
                scoring_supported=True,
            ),
            ScriptGrade.C,
        )

    def test_fewer_than_four_components_is_insufficient_evidence(self):
        components = {
            "starter": ComponentResult(1.0, 25),
            "scoring": ComponentResult(1.0, 20),
            "side": ComponentResult(1.0, 15),
            "traffic": ComponentResult(None, 15),
        }

        with self.assertRaisesRegex(InsufficientEvidence, "4 components"):
            weighted_script_score(components)
        result = finalize_grade(
            components,
            primary_source_supported=True,
            primary_source_inverted=False,
            starter_collapse_inverted=False,
        )
        self.assertEqual((result.score, result.grade), (0.0, ScriptGrade.EXCLUDED))
        self.assertEqual(result.exclusion_reason, "insufficient_evidence")

    def test_four_components_with_at_least_70_weight_are_renormalized(self):
        components = self._components("renormalized_four")

        self.assertEqual(weighted_script_score(components), 90.0)

    def test_zero_scorable_original_weight_is_insufficient_evidence(self):
        components = {
            "starter": ComponentResult(1.0, 0),
            "scoring": ComponentResult(0.5, 0),
            "side": ComponentResult(1.0, 0),
            "traffic": ComponentResult(0.0, 0),
        }

        with self.assertRaisesRegex(
            InsufficientEvidence, "positive scorable original weight"
        ):
            weighted_script_score(
                components,
                minimum_components=4,
                minimum_original_weight=0,
            )


class ExactRubricHelpersTest(unittest.TestCase):
    def test_tertile_boundaries_are_low_inclusive_neutral_and_inclusive_high(self):
        cutpoints = TertileCutpoints(lower=9.0, upper=13.0)
        self.assertEqual(classify_tertile(8.99, cutpoints), "low")
        self.assertEqual(classify_tertile(9.0, cutpoints), "neutral")
        self.assertEqual(classify_tertile(12.99, cutpoints), "neutral")
        self.assertEqual(classify_tertile(13.0, cutpoints), "high")

    def test_prediction_interval_endpoints_are_inclusive(self):
        self.assertTrue(interval_contains(3, (3, 7)))
        self.assertTrue(interval_contains(7, (3, 7)))
        self.assertFalse(interval_contains(7.01, (3, 7)))

    def test_predicted_and_observed_margin_classes_use_exact_three_run_boundary(self):
        self.assertEqual(margin_class([1, -3, 3]), "separation")
        self.assertEqual(margin_class([1, -2, 3]), "close")
        self.assertEqual(observed_margin_class(4, 2), "close")
        self.assertEqual(observed_margin_class(5, 2), "separation")

    def test_baseruns_support_uses_conversion_cutpoints(self):
        cutpoints = TertileCutpoints(lower=0.25, upper=0.45)
        self.assertTrue(baseruns_supports_class(5.0, 10, "high", cutpoints))
        self.assertFalse(baseruns_supports_class(2.0, 10, "high", cutpoints))

    def test_bullpen_entry_and_decisive_effect_boundaries_are_exact(self):
        self.assertTrue(bullpen_entry_matches(None, None))
        self.assertFalse(bullpen_entry_matches(None, 9))
        self.assertTrue(bullpen_entry_matches(6, 7))
        self.assertFalse(bullpen_entry_matches(6, 8))
        self.assertEqual(
            decisive_bullpen_effect(
                {"HOME": (0.5, 2.0), "AWAY": (2.0, 2.0)},
                relief_runs_per_inning=0.5,
            ),
            ("AWAY", "adds"),
        )


class GradeGameTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = _load_json("audit_cases.json")
        cls.reference = _reference_stats()
        cls.config = load_config(ROOT / "config" / "model_v2.yaml")

    def _artifacts(self, name, *, claims=None, selections=None, actual=None):
        case = self.cases[name]
        pregame = _pregame(
            case["claims"] if claims is None else claims,
            case["selections"] if selections is None else selections,
        )
        postgame = _postgame(
            case["actual"] if actual is None else actual,
            self.reference.content_hash,
        )
        return pregame, postgame

    def test_grade_rejects_reference_with_stale_canonical_content_hash(self):
        pregame, postgame = self._artifacts("wrong_starter_market_win")
        tampered = replace(
            self.reference,
            traffic_cutpoints=replace(
                self.reference.traffic_cutpoints,
                lower=self.reference.traffic_cutpoints.lower + 0.01,
            ),
        )

        with self.assertRaisesRegex(ValueError, "reference content hash mismatch"):
            grade_game(pregame, postgame, tampered, self.config)

    def test_grade_uses_configured_component_evidence_gates(self):
        config_payload = self.config.model_dump(mode="python")
        config_payload["audit"]["minimum_components"] = 6
        config_payload["audit"]["minimum_original_weight"] = 100
        strict_config = type(self.config).model_validate(config_payload)
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        del claims["traffic_creation"]
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        artifact = grade_game(
            pregame, postgame, self.reference, strict_config
        )

        self.assertEqual(artifact.script_score, 0.0)
        self.assertEqual(artifact.script_grade, ScriptGrade.EXCLUDED)
        self.assertEqual(artifact.exclusion_reasons, ("insufficient_evidence",))
        self.assertEqual(artifact.evidence.scorable_component_count, 5)
        self.assertEqual(artifact.evidence.scorable_original_weight, 85)
        self.assertEqual(artifact.evidence.minimum_scorable_components, 6)
        self.assertEqual(artifact.evidence.minimum_original_weight, 100)
        self.assertFalse(artifact.evidence.sufficient_for_score)

    def test_grade_excludes_zero_scorable_original_weight(self):
        config_payload = self.config.model_dump(mode="python")
        config_payload["audit"]["component_weights"] = {
            "starter_survival": 0,
            "scoring_environment": 0,
            "side_margin": 0,
            "traffic_creation": 0,
            "run_conversion": 50,
            "bullpen_timing_effect": 50,
        }
        config_payload["audit"]["minimum_components"] = 4
        config_payload["audit"]["minimum_original_weight"] = 0
        zero_minimum_config = type(self.config).model_validate(config_payload)
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        del claims["run_conversion"]
        del claims["bullpen_timing_effect"]
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        artifact = grade_game(
            pregame, postgame, self.reference, zero_minimum_config
        )

        self.assertEqual(artifact.script_score, 0.0)
        self.assertEqual(artifact.script_grade, ScriptGrade.EXCLUDED)
        self.assertEqual(artifact.exclusion_reasons, ("insufficient_evidence",))
        self.assertEqual(artifact.evidence.scorable_component_count, 4)
        self.assertEqual(artifact.evidence.scorable_original_weight, 0)
        self.assertEqual(artifact.evidence.minimum_scorable_components, 4)
        self.assertEqual(artifact.evidence.minimum_original_weight, 0)
        self.assertFalse(artifact.evidence.sufficient_for_score)

    def test_a_requires_an_explicit_supported_primary_scoring_source(self):
        case = self.cases["wrong_starter_market_win"]
        supported_claims = deepcopy(case["claims"])
        supported_claims["starter_survival"] = {
            "vulnerable_team_id": "HOME",
            "home": {"expected_outs": 14, "expected_runs": 7},
            "away": {"expected_outs": 15, "expected_runs": 5},
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=supported_claims
        )
        supported = grade_game(pregame, postgame, self.reference, self.config)
        self.assertEqual(
            (supported.script_score, supported.script_grade),
            (87.5, ScriptGrade.A),
        )

        cases = ("missing", "unsupported")
        for name in cases:
            with self.subTest(name=name):
                claims = deepcopy(supported_claims)
                if name == "missing":
                    del claims["primary_scoring_source"]
                else:
                    claims["primary_scoring_source"]["segment"] = "unsupported"
                pregame, postgame = self._artifacts(
                    "wrong_starter_market_win", claims=claims
                )

                artifact = grade_game(
                    pregame, postgame, self.reference, self.config
                )

                self.assertEqual(artifact.script_score, 87.5)
                self.assertEqual(artifact.script_grade, ScriptGrade.B)

    def test_projected_survivor_inversion_blocks_an_a_grade(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["starter_survival"] = {
            "home": {"expected_outs": 18, "expected_runs": 2},
            "away": {"expected_outs": 18, "expected_runs": 2},
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(artifact.script_score, 75.0)
        self.assertEqual(artifact.script_grade, ScriptGrade.B)
        self.assertTrue(artifact.evidence.projected_survivor_inverted)
        self.assertIn(
            "projected_survivor_inversion",
            artifact.evidence.a_ineligibility_reasons,
        )

    def test_ineligible_pregame_is_excluded_before_component_or_market_scoring(self):
        case = self.cases["wrong_starter_market_win"]
        base = _pregame(case["claims"], case["selections"])
        cases = (
            (
                "post first pitch",
                base.scheduled_first_pitch,
                [{"source_name": "legacy-session"}],
                {"pregame_leakage", "insufficient_pregame_evidence"},
            ),
            (
                "unhashed prelineup",
                base.generated_at,
                [
                    {
                        "source_name": "legacy-session",
                        "captured_at": base.generated_at,
                    }
                ],
                {"insufficient_pregame_evidence"},
            ),
        )
        postgame = _postgame(case["actual"], self.reference.content_hash)
        for name, generated_at, snapshots, expected_reasons in cases:
            with self.subTest(name=name):
                payload = base.model_dump(mode="python")
                payload.update(
                    phase="PRELINEUP",
                    generated_at=generated_at,
                    source_snapshots=snapshots,
                )
                pregame = PregameArtifact.model_validate(payload)

                artifact = grade_game(
                    pregame, postgame, self.reference, self.config
                )

                self.assertEqual(artifact.script_grade, ScriptGrade.EXCLUDED)
                self.assertEqual(artifact.script_score, 0.0)
                self.assertTrue(
                    expected_reasons.issubset(set(artifact.exclusion_reasons))
                )
                self.assertEqual(artifact.market_results, ())
                self.assertTrue(
                    all(not component.scorable for component in artifact.component_scores)
                )

    def test_frozen_v1_versions_never_infer_absent_component_claims(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        del claims["scoring_environment"]
        del claims["side_margin"]
        for model_version in ("v1-frozen", "legacy-v1"):
            with self.subTest(model_version=model_version):
                pregame = _pregame(claims, model_version=model_version)
                postgame = _postgame(
                    self.cases["wrong_starter_market_win"]["actual"],
                    self.reference.content_hash,
                )

                components = build_component_results(
                    pregame, postgame, self.reference
                )

                self.assertIsNone(
                    components[ComponentName.SCORING_ENVIRONMENT].value
                )
                self.assertIsNone(components[ComponentName.SIDE_MARGIN].value)

    def test_bullpen_only_primary_inversion_at_65_is_b(self):
        case = self.cases["wrong_starter_market_win"]
        claims = deepcopy(case["claims"])
        claims["starter_survival"] = {
            "home": {"expected_outs": 12, "expected_runs": 4},
            "away": {"expected_outs": 18, "expected_runs": 2},
        }
        claims["scoring_environment"] = {
            "first_five": {"direction": "over", "threshold": 9.5},
            "full_game": {"direction": "over", "threshold": 11.0},
        }
        claims["side_margin"] = {
            "winner": "AWAY",
            "margin_class": "separation",
        }
        claims["primary_scoring_source"] = {
            "team_id": "AWAY",
            "segment": "bullpen",
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(artifact.script_score, 65.0)
        self.assertEqual(artifact.script_grade, ScriptGrade.B)

    def test_primary_source_attribution_is_scoring_team_specific(self):
        case = self.cases["wrong_starter_market_win"]
        cases = (
            ("home bullpen", "HOME", "bullpen"),
            ("away starter", "AWAY", "starter"),
        )
        for name, team_id, segment in cases:
            with self.subTest(name=name):
                claims = deepcopy(case["claims"])
                claims["primary_scoring_source"] = {
                    "team_id": team_id,
                    "segment": segment,
                }
                pregame, postgame = self._artifacts(
                    "wrong_starter_market_win", claims=claims
                )

                artifact = grade_game(
                    pregame, postgame, self.reference, self.config
                )

                self.assertTrue(artifact.evidence.primary_source_supported)
                self.assertFalse(artifact.evidence.primary_source_inverted)

    def test_opposite_team_dominance_inverts_team_specific_pitching_source(self):
        actual = {
            "home_runs_by_inning": [0, 0, 0, 0, 0, 0, 0, 1, 0],
            "away_runs_by_inning": [3, 2, 1, 1, 1, 1, 0, 0, 0],
            "home_starter": {"outs": 12, "runs": 9},
            "away_starter": {"outs": 18, "runs": 0},
            "home_reliever": {"entry_inning": 5, "outs": 15, "runs": 0},
            "away_reliever": {"entry_inning": 7, "outs": 9, "runs": 1},
            "home_team": {
                "hits": 9,
                "walks": 3,
                "hit_by_pitch": 1,
                "runs": 1,
            },
            "away_team": {
                "hits": 12,
                "walks": 3,
                "hit_by_pitch": 1,
                "runs": 9,
            },
            "home_base_runs": 1.0,
            "away_base_runs": 9.0,
        }
        claims = {
            "starter_survival": {
                "home": {"expected_outs": 12, "expected_runs": 9},
                "away": {"expected_outs": 18, "expected_runs": 0},
            },
            "scoring_environment": {
                "first_five": {"interval": [8, 8]},
                "full_game": {"interval": [10, 10]},
            },
            "side_margin": {"winner": "AWAY", "margin_class": "separation"},
            "traffic_creation": {"home_expected": 13, "away_expected": 16},
            "run_conversion": {
                "home_expected_runs": 1,
                "away_expected_runs": 9,
                "home_expected_traffic": 13,
                "away_expected_traffic": 16,
            },
            "bullpen_timing_effect": {
                "home_entry_inning": 5,
                "away_entry_inning": 7,
                "home_relief_runs": 0,
                "home_relief_innings": 5,
                "away_relief_runs": 1,
                "away_relief_innings": 3,
            },
            "primary_scoring_source": {"team_id": "HOME", "segment": "bullpen"},
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims, actual=actual
        )

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertGreaterEqual(artifact.script_score, 75)
        self.assertFalse(artifact.evidence.primary_source_supported)
        self.assertTrue(artifact.evidence.primary_source_inverted)
        self.assertEqual(artifact.script_grade, ScriptGrade.B)

    def test_primary_cause_uses_exact_six_family_taxonomy(self):
        self.assertEqual(
            tuple(cause.value for cause in PrimaryCause),
            (
                "starter",
                "offense",
                "bullpen_defense",
                "segment_translation",
                "data_uncertainty",
                "external_variance",
            ),
        )
        complete = {
            name: ComponentResult(1.0, weight)
            for name, weight in audit_module.DEFAULT_COMPONENT_WEIGHTS.items()
        }
        cases = (
            (
                "starter",
                {ComponentName.STARTER_SURVIVAL: ComponentResult(0.0, 25)},
                (),
                PrimaryCause.STARTER,
            ),
            (
                "offense",
                {ComponentName.TRAFFIC_CREATION: ComponentResult(0.0, 15)},
                (),
                PrimaryCause.OFFENSE,
            ),
            (
                "bullpen defense",
                {ComponentName.BULLPEN_TIMING_EFFECT: ComponentResult(0.0, 10)},
                (),
                PrimaryCause.BULLPEN_DEFENSE,
            ),
            (
                "segment translation",
                {ComponentName.SCORING_ENVIRONMENT: ComponentResult(0.0, 20)},
                (),
                PrimaryCause.SEGMENT_TRANSLATION,
            ),
            (
                "data uncertainty",
                {ComponentName.SIDE_MARGIN: ComponentResult(None, 15)},
                (),
                PrimaryCause.DATA_UNCERTAINTY,
            ),
            (
                "external variance",
                {},
                ("sequencing_conversion_loss",),
                PrimaryCause.EXTERNAL_VARIANCE,
            ),
        )
        for name, changes, tags, expected in cases:
            with self.subTest(name=name):
                components = {**complete, **changes}
                cause = audit_module._primary_cause(
                    components,
                    {},
                    starter_inversion=False,
                    primary_inversion=False,
                    timing_inversion=False,
                    tags=tags,
                )
                self.assertEqual(cause, expected)

    def test_partial_traffic_claims_are_half_credit_anchors(self):
        claims = self.cases["wrong_starter_market_win"]["claims"]
        cases = (
            ({"home_class": "neutral"}, 0.5),
            ({"ordering": "tie"}, 0.5),
        )
        for traffic_claim, expected in cases:
            with self.subTest(traffic_claim=traffic_claim):
                partial = deepcopy(claims)
                partial["traffic_creation"] = traffic_claim
                pregame, postgame = self._artifacts(
                    "wrong_starter_market_win", claims=partial
                )

                result = build_component_results(
                    pregame, postgame, self.reference
                )[ComponentName.TRAFFIC_CREATION]

                self.assertEqual(result.value, expected)

    def test_mixed_traffic_representations_do_not_infer_ordering(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["traffic_creation"] = {
            "home_expected": 13,
            "away_class": "neutral",
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.TRAFFIC_CREATION]

        self.assertEqual(result.value, 0.5)
        self.assertEqual(
            result.evidence["predicted_classes"],
            {"home": "neutral", "away": "neutral"},
        )
        self.assertIsNone(result.evidence["predicted_ordering"])
        self.assertIsNone(result.evidence["ordering_match"])

    def test_partial_conversion_claims_are_half_credit_anchors(self):
        claims = self.cases["wrong_starter_market_win"]["claims"]
        cases = (
            {"home_class": "neutral"},
            {"primary_damage": "home"},
            {"home_class": "neutral", "away_class": "neutral"},
        )
        for conversion_claim in cases:
            with self.subTest(conversion_claim=conversion_claim):
                partial = deepcopy(claims)
                partial["run_conversion"] = conversion_claim
                pregame, postgame = self._artifacts(
                    "wrong_starter_market_win", claims=partial
                )

                try:
                    result = build_component_results(
                        pregame, postgame, self.reference
                    )[ComponentName.RUN_CONVERSION]
                except ValueError as error:
                    self.fail(f"explicit conversion classes raised: {error}")

                self.assertEqual(result.value, 0.5)

    def test_legacy_bullpen_timing_bands_are_scorable_without_numeric_innings(self):
        cases = (
            ({"home_entry_inning": "early"}, 0.5),
            ({"away_entry_inning": "normal"}, 0.5),
            ({"away_entry_inning": "late"}, 0.0),
        )
        for bullpen_claim, expected in cases:
            with self.subTest(bullpen_claim=bullpen_claim):
                claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
                claims["bullpen_timing_effect"] = bullpen_claim
                pregame, postgame = self._artifacts(
                    "wrong_starter_market_win", claims=claims
                )

                result = build_component_results(
                    pregame, postgame, self.reference
                )[ComponentName.BULLPEN_TIMING_EFFECT]

                self.assertEqual(result.value, expected)

    def test_legacy_named_bullpen_effect_is_scorable_without_numeric_projection(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["bullpen_timing_effect"] = {
            "team_id": "HOME",
            "effect": "suppresses",
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.BULLPEN_TIMING_EFFECT]

        self.assertEqual(result.value, 0.5)

    def test_decisive_bullpen_inversion_overrides_matching_entry_timing(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["bullpen_timing_effect"] = {
            "home_entry_inning": 5,
            "away_entry_inning": 7,
            "effect_team_id": "HOME",
            "effect": "adds",
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.BULLPEN_TIMING_EFFECT]

        self.assertEqual(result.value, 0.0)

    def test_vulnerability_only_starter_claim_is_capped_at_half_credit(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["starter_survival"] = {"vulnerable_team_id": "HOME"}
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.STARTER_SURVIVAL]

        self.assertEqual(result.value, 0.5)

    def test_correct_starter_risk_anchor_survives_wrong_numeric_details(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["starter_survival"] = {
            "vulnerable_team_id": "HOME",
            "home": {"expected_outs": 14, "expected_runs": 7},
            "away": {"expected_outs": 15, "expected_runs": 5},
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.STARTER_SURVIVAL]

        self.assertEqual(result.value, 0.5)

    def test_named_risk_does_not_suppress_projected_survivor_inversion(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["starter_survival"] = {
            "vulnerable_team_id": "HOME",
            "home": {"expected_outs": 18, "expected_runs": 2},
            "away": {"expected_outs": 18, "expected_runs": 2},
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.STARTER_SURVIVAL]
        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertTrue(result.evidence["general_risk_supported"])
        self.assertTrue(result.evidence["projected_survivor_inverted"])
        self.assertEqual(result.value, 0.0)
        self.assertEqual(artifact.script_score, 75.0)
        self.assertEqual(artifact.script_grade, ScriptGrade.B)
        self.assertTrue(artifact.evidence.projected_survivor_inverted)

    def test_general_starter_risk_uses_relative_weaker_performance(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["starter_survival"] = {"vulnerable_team_id": "HOME"}
        actual = deepcopy(self.cases["wrong_starter_market_win"]["actual"])
        actual["home_starter"].update(outs=15, runs=3)
        actual["home_reliever"].update(entry_inning=6, outs=12, runs=1)
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims, actual=actual
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.STARTER_SURVIVAL]

        self.assertEqual(result.value, 0.5)
        self.assertTrue(result.evidence["general_risk_supported"])

    def test_projected_survivor_collapse_overrides_numeric_half_credit(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["starter_survival"] = {
            "home": {"expected_outs": 18, "expected_runs": 2},
            "away": {"expected_outs": 18, "expected_runs": 2},
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.STARTER_SURVIVAL]

        self.assertEqual(result.value, 0.0)
        self.assertTrue(result.evidence["projected_survivor_inverted"])

    def test_partial_walkoff_relief_outs_flow_through_real_postgame_and_grade(self):
        self.assertIn("outs", RelieverLine.model_fields)
        case = self.cases["wrong_starter_market_win"]
        actual = deepcopy(case["actual"])
        actual["home_runs_by_inning"][7:] = [1, 1]
        actual["home_reliever"]["outs"] = 15
        actual["away_reliever"]["outs"] = 7
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", actual=actual
        )

        observed = audit_module._observed_relief(postgame, ("HOME", "AWAY"))
        artifact = grade_game(pregame, postgame, self.reference, self.config)
        components = {item.name: item for item in artifact.component_scores}

        self.assertIsInstance(postgame, PostgameArtifact)
        self.assertEqual(observed["HOME"], (0.0, 5.0))
        self.assertEqual(observed["AWAY"], (3.0, 7 / 3))
        self.assertEqual(
            components[ComponentName.BULLPEN_TIMING_EFFECT].score,
            100.0,
        )

    def test_one_team_entry_prediction_cannot_make_full_bullpen_score(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        del claims["bullpen_timing_effect"]["away_entry_inning"]
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.BULLPEN_TIMING_EFFECT]

        self.assertEqual(result.value, 0.5)

    def test_full_total_miss_by_two_overrides_matching_first_five_direction(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["scoring_environment"] = {
            "first_five": {"direction": "under", "threshold": 6.5},
            "full_game": {"direction": "over", "threshold": 11.0},
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.SCORING_ENVIRONMENT]

        self.assertEqual(result.value, 0.0)

    def test_late_bullpen_timing_uses_opposing_defensive_bullpen(self):
        case = self.cases["wrong_starter_market_win"]
        claims = deepcopy(case["claims"])
        claims["primary_scoring_source"] = {
            "team_id": "HOME",
            "segment": "bullpen",
            "timing": "late",
        }
        own_early = deepcopy(case["actual"])
        own_early["home_starter"]["runs"] = 1
        own_early["home_reliever"]["runs"] = 3
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims, actual=own_early
        )

        own_result = grade_game(
            pregame, postgame, self.reference, self.config
        )

        self.assertNotIn("timing_inversion", own_result.secondary_tags)

        opposing_early = deepcopy(own_early)
        opposing_early["away_starter"]["outs"] = 12
        opposing_early["away_reliever"].update(entry_inning=5, outs=12)
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims, actual=opposing_early
        )

        opposing_result = grade_game(
            pregame, postgame, self.reference, self.config
        )

        self.assertIn("timing_inversion", opposing_result.secondary_tags)

    def test_late_bullpen_timing_inversion_requires_segment_and_decisive_hook(self):
        case = self.cases["wrong_starter_market_win"]
        addition_actual = deepcopy(case["actual"])
        addition_actual["home_starter"]["runs"] = 1
        addition_actual["home_reliever"]["runs"] = 3

        for segment, expected in (("offense", False), ("bullpen", False)):
            with self.subTest(path="addition", segment=segment):
                claims = deepcopy(case["claims"])
                claims["primary_scoring_source"].update(
                    segment=segment, timing="late"
                )
                pregame, postgame = self._artifacts(
                    "wrong_starter_market_win",
                    claims=claims,
                    actual=addition_actual,
                )

                artifact = grade_game(
                    pregame, postgame, self.reference, self.config
                )

                self.assertEqual(
                    "timing_inversion" in artifact.secondary_tags,
                    expected,
                )

        suppression_case = self.cases["traffic_sequence"]
        suppression_claims = deepcopy(suppression_case["claims"])
        suppression_claims["primary_scoring_source"] = {
            "team_id": "HOME",
            "segment": "bullpen",
            "timing": "late",
        }
        suppression_actual = deepcopy(suppression_case["actual"])
        suppression_actual["home_runs_by_inning"][1] = 1
        suppression_actual["home_team"]["runs"] = 2
        suppression_actual["away_starter"]["outs"] = 12
        suppression_actual["away_reliever"]["entry_inning"] = 5
        suppression_actual["away_reliever"]["outs"] = 15
        suppression_actual["away_reliever"]["runs"] = 1
        pregame, postgame = self._artifacts(
            "traffic_sequence",
            claims=suppression_claims,
            actual=suppression_actual,
        )

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertIn("timing_inversion", artifact.secondary_tags)

    def test_explicit_underdog_plus_one_half_cover_is_half_credit(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["side_margin"] = {
            "underdog_team_id": "AWAY",
            "cover": "+1.5",
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.SIDE_MARGIN]

        self.assertEqual(result.value, 0.5)

        claims["side_margin"]["cover"] = "+2.5"
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )
        invalid = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.SIDE_MARGIN]
        self.assertIsNone(invalid.value)

    def test_failed_under_path_is_not_tagged_as_sequencing_conversion_loss(self):
        case = self.cases["wrong_starter_market_win"]
        claims = deepcopy(case["claims"])
        claims["scoring_environment"]["full_game"] = {
            "direction": "under",
            "threshold": 4.5,
        }
        actual = deepcopy(case["actual"])
        actual["home_base_runs"] = 2.0
        actual["away_base_runs"] = 2.0
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims, actual=actual
        )

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertNotIn("traffic_model_supported", artifact.secondary_tags)
        self.assertNotIn("sequencing_conversion_loss", artifact.secondary_tags)

    def test_both_wrong_threshold_directions_override_near_miss_credit(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["scoring_environment"] = {
            "first_five": {"direction": "over", "threshold": 6.5},
            "full_game": {"direction": "over", "threshold": 9.5},
        }
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.SCORING_ENVIRONMENT]

        self.assertEqual(result.value, 0.0)

    def test_malformed_explicit_scoring_claim_is_unscorable(self):
        malformed_claims = (
            {"direction": "over"},
            {"interval": [8.0]},
            "over",
        )
        for malformed in malformed_claims:
            with self.subTest(malformed=malformed):
                claims = deepcopy(
                    self.cases["wrong_starter_market_win"]["claims"]
                )
                claims["scoring_environment"]["full_game"] = malformed
                pregame, postgame = self._artifacts(
                    "wrong_starter_market_win", claims=claims
                )

                try:
                    artifact = grade_game(
                        pregame, postgame, self.reference, self.config
                    )
                except (TypeError, ValueError) as error:
                    self.fail(f"malformed legacy claim aborted grading: {error}")

                component = next(
                    item
                    for item in artifact.component_scores
                    if item.name == ComponentName.SCORING_ENVIRONMENT
                )
                self.assertFalse(component.scorable)
                self.assertIsNone(component.score)
                self.assertEqual(
                    component.evidence["reason"],
                    "malformed_explicit_scoring_claim",
                )

    def test_malformed_scoring_claim_is_quarantined_from_sequencing_tags(self):
        claims = deepcopy(self.cases["traffic_sequence"]["claims"])
        claims["scoring_environment"]["full_game"] = {
            "direction": "over",
            "threshold": "8.5",
        }
        pregame, postgame = self._artifacts(
            "traffic_sequence", claims=claims
        )

        try:
            artifact = grade_game(
                pregame, postgame, self.reference, self.config
            )
        except (TypeError, ValueError) as error:
            self.fail(f"quarantined scoring claim escaped downstream: {error}")

        component = next(
            item
            for item in artifact.component_scores
            if item.name == ComponentName.SCORING_ENVIRONMENT
        )
        self.assertFalse(component.scorable)
        self.assertEqual(
            component.evidence["reason"],
            "malformed_explicit_scoring_claim",
        )
        self.assertNotIn("traffic_model_supported", artifact.secondary_tags)
        self.assertNotIn("sequencing_conversion_loss", artifact.secondary_tags)

    def test_malformed_legacy_subclaims_are_unscorable_for_all_components(self):
        malformed = (
            (
                ComponentName.STARTER_SURVIVAL,
                "starter_survival",
                {"home": {"expected_outs": "six", "expected_runs": 2}},
            ),
            (
                ComponentName.SCORING_ENVIRONMENT,
                "scoring_environment",
                {"full_game": {"direction": "over"}},
            ),
            (
                ComponentName.SIDE_MARGIN,
                "side_margin",
                {"winner": "NOT-A-TEAM"},
            ),
            (
                ComponentName.TRAFFIC_CREATION,
                "traffic_creation",
                {"home_class": "medium"},
            ),
            (
                ComponentName.RUN_CONVERSION,
                "run_conversion",
                {"primary_damage": "HOME"},
            ),
            (
                ComponentName.BULLPEN_TIMING_EFFECT,
                "bullpen_timing_effect",
                {"home_entry_inning": "sixth"},
            ),
        )
        for component_name, claim_name, bad_claim in malformed:
            with self.subTest(component=component_name):
                claims = deepcopy(
                    self.cases["wrong_starter_market_win"]["claims"]
                )
                claims[claim_name] = bad_claim
                pregame, postgame = self._artifacts(
                    "wrong_starter_market_win", claims=claims
                )

                try:
                    artifact = grade_game(
                        pregame, postgame, self.reference, self.config
                    )
                except (TypeError, ValueError) as error:
                    self.fail(f"malformed legacy claim aborted grading: {error}")

                component = next(
                    item
                    for item in artifact.component_scores
                    if item.name == component_name
                )
                self.assertFalse(component.scorable)
                self.assertIsNone(component.score)
                self.assertTrue(
                    component.evidence["reason"].startswith("malformed_explicit")
                )

    def test_28_baserunners_and_three_runs_preserve_traffic_and_tag_conversion_loss(self):
        claims = deepcopy(self.cases["traffic_sequence"]["claims"])
        claims["scoring_environment"]["full_game"] = {
            "direction": "over",
            "threshold": 8.5,
        }
        pregame, postgame = self._artifacts(
            "traffic_sequence", claims=claims
        )

        artifact = grade_game(pregame, postgame, self.reference, self.config)
        components = {item.name: item for item in artifact.component_scores}

        self.assertEqual(components[ComponentName.TRAFFIC_CREATION].score, 100.0)
        self.assertEqual(components[ComponentName.RUN_CONVERSION].score, 50.0)
        self.assertIn("traffic_model_supported", artifact.secondary_tags)
        self.assertIn("sequencing_conversion_loss", artifact.secondary_tags)

    def test_interval_claim_does_not_receive_over_only_sequencing_tags(self):
        pregame, postgame = self._artifacts("traffic_sequence")

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertNotIn("traffic_model_supported", artifact.secondary_tags)
        self.assertNotIn("sequencing_conversion_loss", artifact.secondary_tags)

    def test_re24_can_support_sequencing_tags_without_changing_conversion_score(self):
        case = self.cases["wrong_starter_market_win"]
        claims = deepcopy(case["claims"])
        claims["scoring_environment"]["full_game"] = {
            "direction": "over",
            "threshold": 10.0,
        }
        actual = deepcopy(case["actual"])
        actual["home_re24"] = -1.25
        actual["away_re24"] = -0.25
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims, actual=actual
        )

        artifact = grade_game(pregame, postgame, self.reference, self.config)
        components = {item.name: item for item in artifact.component_scores}

        self.assertEqual(components[ComponentName.RUN_CONVERSION].score, 100.0)
        self.assertIn("traffic_model_supported", artifact.secondary_tags)
        self.assertIn("sequencing_conversion_loss", artifact.secondary_tags)

    def test_noncontract_handicaps_are_omitted_before_market_evaluation(self):
        selections = (
            {"kind": "handicap", "team_id": "HOME", "value": 1.5},
            {"kind": "handicap", "team_id": "AWAY", "value": 2.5},
            {"kind": "handicap", "team_id": "HOME", "value": -2.5},
        )
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", selections=selections
        )

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(len(artifact.market_results), 1)
        self.assertEqual(artifact.market_results[0].threshold, 1.5)

    def test_market_results_require_dedicated_selection_and_matching_threshold(self):
        case = self.cases["traffic_sequence"]
        base = _pregame(case["claims"])
        payload = base.model_dump(mode="python")
        payload["features"] = {
            "audit_claims": case["claims"],
            "selection_source_model": "V1",
        }
        payload["market_selections"] = [
            {"kind": "full_total", "direction": "over", "value": 8.5}
        ]
        pregame = PregameArtifact.model_validate(payload)
        postgame = _postgame(case["actual"], self.reference.content_hash)

        matched = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(len(matched.market_results), 1)
        self.assertEqual(matched.market_results[0].threshold, 8.5)
        self.assertEqual(
            matched.market_results[0].evidence["source_model"],
            "V1",
        )

        missing = deepcopy(payload)
        missing["market_thresholds"].pop("full_game_total")
        without_product = grade_game(
            PregameArtifact.model_validate(missing),
            postgame,
            self.reference,
            self.config,
        )
        self.assertEqual(without_product.market_results, ())

        mismatched = deepcopy(payload)
        mismatched["market_selections"][0]["value"] = 9.5
        wrong_threshold = grade_game(
            PregameArtifact.model_validate(mismatched),
            postgame,
            self.reference,
            self.config,
        )
        self.assertEqual(wrong_threshold.market_results, ())

    def test_total_threshold_matching_is_exact(self):
        case = self.cases["wrong_starter_market_win"]
        base = _pregame(
            case["claims"],
            selections=(
                {
                    "kind": "full_total",
                    "direction": "under",
                    "value": 9.000000001,
                },
            ),
        )
        payload = base.model_dump(mode="python")
        payload["market_thresholds"]["full_game_total"] = 9.0
        pregame = PregameArtifact.model_validate(payload)
        postgame = _postgame(case["actual"], self.reference.content_hash)

        artifact = grade_game(
            pregame, postgame, self.reference, self.config
        )

        self.assertEqual(postgame.final_score.home + postgame.final_score.away, 9)
        self.assertEqual(artifact.market_results, ())

    def test_duplicate_market_selections_are_deduplicated_or_unscorable(self):
        cases = (
            (
                "exact total",
                (
                    {"kind": "full_total", "direction": "over", "value": 8.5},
                    {"kind": "full_total", "direction": "over", "value": 8.5},
                ),
                "WIN",
            ),
            (
                "conflicting total",
                (
                    {"kind": "full_total", "direction": "over", "value": 8.5},
                    {"kind": "full_total", "direction": "under", "value": 8.5},
                ),
                "UNSCORABLE",
            ),
            (
                "exact handicap",
                (
                    {"kind": "handicap", "team_id": "HOME", "value": 1.5},
                    {"kind": "handicap", "team_id": "HOME", "value": 1.5},
                ),
                "WIN",
            ),
            (
                "conflicting handicap",
                (
                    {"kind": "handicap", "team_id": "HOME", "value": 1.5},
                    {"kind": "handicap", "team_id": "HOME", "value": -1.5},
                ),
                "UNSCORABLE",
            ),
        )
        for name, selections, expected_result in cases:
            with self.subTest(name=name):
                pregame, postgame = self._artifacts(
                    "wrong_starter_market_win", selections=selections
                )

                artifact = grade_game(
                    pregame, postgame, self.reference, self.config
                )

                self.assertEqual(len(artifact.market_results), 1)
                self.assertEqual(
                    artifact.market_results[0].result, expected_result
                )
                if expected_result == "UNSCORABLE":
                    self.assertEqual(
                        artifact.market_results[0].evidence["reason"],
                        "conflicting_duplicate_selections",
                    )

    def test_winner_selection_is_scored_without_a_numeric_threshold(self):
        case = self.cases["wrong_starter_market_win"]
        base = _pregame(case["claims"])
        payload = base.model_dump(mode="python")
        payload["market_thresholds"] = None
        payload["market_selections"] = [{"kind": "winner", "team_id": "HOME"}]
        try:
            pregame = PregameArtifact.model_validate(payload)
        except ValueError as error:
            self.fail(f"threshold-free winner selection was rejected: {error}")
        postgame = _postgame(case["actual"], self.reference.content_hash)

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(len(artifact.market_results), 1)
        self.assertEqual(artifact.market_results[0].threshold, None)
        self.assertEqual(artifact.market_results[0].result, "WIN")
        self.assertEqual(
            artifact.market_results[0].evidence["selected_team_id"], "HOME"
        )

    def test_handicap_threshold_requires_exact_sign_and_team_orientation(self):
        case = self.cases["wrong_starter_market_win"]
        postgame = _postgame(case["actual"], self.reference.content_hash)
        cases = (
            ("match", 1.5, "HOME", 1),
            ("wrong sign", -1.5, "HOME", 0),
            ("wrong team", 1.5, "AWAY", 0),
        )
        for name, threshold, threshold_team, expected_count in cases:
            with self.subTest(name=name):
                base = _pregame(
                    case["claims"],
                    ({"kind": "handicap", "team_id": "HOME", "value": 1.5},),
                )
                payload = base.model_dump(mode="python")
                payload["market_thresholds"].update(
                    full_game_handicap=threshold,
                    full_game_handicap_team_id=threshold_team,
                )
                pregame = PregameArtifact.model_validate(payload)

                artifact = grade_game(
                    pregame, postgame, self.reference, self.config
                )

                self.assertEqual(len(artifact.market_results), expected_count)

    def test_handicap_threshold_matching_rejects_near_one_and_half(self):
        case = self.cases["wrong_starter_market_win"]
        base = _pregame(
            case["claims"],
            ({"kind": "handicap", "team_id": "HOME", "value": 1.5},),
        )
        payload = base.model_dump(mode="python")
        payload["market_thresholds"]["full_game_handicap"] = 1.500000001
        pregame = PregameArtifact.model_validate(payload)
        postgame = _postgame(case["actual"], self.reference.content_hash)

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(artifact.market_results, ())

    def test_external_variance_tag_is_explanatory_only(self):
        case = self.cases["traffic_sequence"]
        pregame, postgame = self._artifacts("traffic_sequence")
        baseline = grade_game(pregame, postgame, self.reference, self.config)
        baseline_scores = tuple(
            (component.name, component.score) for component in baseline.component_scores
        )
        cases = (
            ("errors", "home_team", "errors"),
            ("reliever event", "home_reliever", "inherited_runners"),
        )
        for name, family, field in cases:
            with self.subTest(name=name):
                actual = deepcopy(case["actual"])
                actual[family][field] = 3
                pregame, postgame = self._artifacts(
                    "traffic_sequence", actual=actual
                )

                artifact = grade_game(
                    pregame, postgame, self.reference, self.config
                )

                self.assertIn("external_variance", artifact.secondary_tags)
                self.assertEqual(
                    tuple(
                        (component.name, component.score)
                        for component in artifact.component_scores
                    ),
                    baseline_scores,
                )

    def test_primary_cause_keeps_uncertainty_separate_from_variance_tags(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["starter_survival"] = {
            "vulnerable_team_id": "HOME",
            "home": {"expected_outs": 14, "expected_runs": 7},
            "away": {"expected_outs": 15, "expected_runs": 5},
        }
        del claims["primary_scoring_source"]
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        uncertain = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(uncertain.script_score, 87.5)
        self.assertEqual(uncertain.primary_cause, PrimaryCause.DATA_UNCERTAINTY)

        baseline_pregame, baseline_postgame = self._artifacts("traffic_sequence")
        baseline = grade_game(
            baseline_pregame, baseline_postgame, self.reference, self.config
        )
        actual = deepcopy(self.cases["traffic_sequence"]["actual"])
        actual["home_team"]["errors"] = 3
        tagged_pregame, tagged_postgame = self._artifacts(
            "traffic_sequence", actual=actual
        )

        tagged = grade_game(
            tagged_pregame, tagged_postgame, self.reference, self.config
        )

        self.assertIn("external_variance", tagged.secondary_tags)
        self.assertEqual(tagged.script_score, baseline.script_score)
        self.assertEqual(tagged.primary_cause, baseline.primary_cause)

    def test_winning_selection_with_wrong_starter_collapse_is_never_a(self):
        pregame, postgame = self._artifacts("wrong_starter_market_win")

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(artifact.script_score, 75.0)
        self.assertEqual(artifact.script_grade, ScriptGrade.B)
        self.assertIn("starter_collapse_inversion", artifact.secondary_tags)
        self.assertEqual(artifact.market_results[0].result, "WIN")

    def test_artifact_preserves_unscorable_components_and_evidence_gate(self):
        case = self.cases["wrong_starter_market_win"]
        claims = deepcopy(case["claims"])
        del claims["side_margin"]
        del claims["primary_scoring_source"]
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        component_results = build_component_results(
            pregame, postgame, self.reference
        )
        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertIsNone(component_results[ComponentName.SIDE_MARGIN].value)
        components = {item.name: item for item in artifact.component_scores}
        self.assertEqual(set(components), set(ComponentName))
        self.assertIsNone(components[ComponentName.SIDE_MARGIN].score)
        self.assertFalse(components[ComponentName.SIDE_MARGIN].scorable)
        self.assertEqual(
            components[ComponentName.SIDE_MARGIN].evidence["reason"],
            "missing_explicit_claim",
        )
        self.assertEqual(artifact.evidence.scorable_component_count, 5)
        self.assertEqual(artifact.evidence.scorable_original_weight, 85)
        self.assertTrue(artifact.evidence.sufficient_for_score)
        self.assertFalse(artifact.evidence.primary_source_supported)
        self.assertFalse(artifact.evidence.a_eligible)
        self.assertIn(
            "primary_scoring_source_unscorable",
            artifact.evidence.a_ineligibility_reasons,
        )
        self.assertEqual(artifact.market_results[0].result, "WIN")

    def test_nonfinal_game_is_excluded_without_attempting_to_score_a_selection(self):
        case = self.cases["wrong_starter_market_win"]
        pregame = _pregame(case["claims"], case["selections"])
        postgame = _cancelled_postgame(self.reference.content_hash)

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(artifact.script_grade, ScriptGrade.EXCLUDED)
        self.assertEqual(artifact.exclusion_reasons, ("cancelled",))
        self.assertEqual(artifact.market_results, ())


if __name__ == "__main__":
    unittest.main()
