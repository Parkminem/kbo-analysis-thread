from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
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
                "full_game_total": 8.5,
            },
            "source_snapshots": [
                {
                    "source_name": "legacy-session",
                    "sha256": HASH_A,
                    "captured_at": datetime(2026, 7, 9, 17, 0, tzinfo=KST),
                }
            ],
            "features": {
                "audit_claims": claims,
                "explicit_selections": selections,
            },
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
                "errors": 0,
                "runs": source["runs"],
            }
        )

    relievers = []
    for side, team_id in (("home", "HOME"), ("away", "AWAY")):
        source = actual[f"{side}_reliever"]
        relievers.append(
            {
                "player_id": f"{team_id}-RP",
                "team_id": team_id,
                "role": "RELIEF",
                "entry_inning": source["entry_inning"],
                "pitches": 35,
                "inherited_runners": 0,
                "runs": source["runs"],
            }
        )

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
            "re24": [],
            "exclusion_reasons": [],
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
            "source_snapshots": [],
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
            primary_source_inverted=False,
            starter_collapse_inverted=False,
        )

        self.assertEqual(result.score, 75.0)
        self.assertEqual(result.grade, ScriptGrade.A)

    def test_score_75_with_primary_inversion_is_b(self):
        result = finalize_grade(
            self._components("score_75"),
            primary_source_inverted=True,
            starter_collapse_inverted=False,
        )

        self.assertEqual(result.score, 75.0)
        self.assertEqual(result.grade, ScriptGrade.B)

    def test_score_44_99_is_c(self):
        self.assertEqual(
            assign_grade(
                44.99,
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

        with self.assertRaisesRegex(InsufficientEvidence, "four components"):
            weighted_script_score(components)
        result = finalize_grade(
            components,
            primary_source_inverted=False,
            starter_collapse_inverted=False,
        )
        self.assertEqual((result.score, result.grade), (0.0, ScriptGrade.EXCLUDED))
        self.assertEqual(result.exclusion_reason, "insufficient_evidence")

    def test_four_components_with_at_least_70_weight_are_renormalized(self):
        components = self._components("renormalized_four")

        self.assertEqual(weighted_script_score(components), 90.0)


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

    def test_partial_walkoff_relief_uses_exact_pitcher_outs(self):
        postgame = SimpleNamespace(
            home_team=SimpleNamespace(team_id="HOME"),
            away_team=SimpleNamespace(team_id="AWAY"),
            final_score=SimpleNamespace(home=1, away=0),
            inning_scores=tuple(
                SimpleNamespace(
                    inning=inning,
                    home=1 if inning == 9 else 0,
                    away=0,
                )
                for inning in range(1, 10)
            ),
            starter_lines=(
                SimpleNamespace(team_id="HOME", outs=18),
                SimpleNamespace(team_id="AWAY", outs=18),
            ),
            reliever_lines=(
                SimpleNamespace(team_id="HOME", outs=9, runs=0),
                SimpleNamespace(team_id="AWAY", outs=1, runs=0),
            ),
        )

        observed = audit_module._observed_relief(postgame, ("HOME", "AWAY"))

        self.assertEqual(observed["HOME"], (0.0, 3.0))
        self.assertEqual(observed["AWAY"], (0.0, 1 / 3))

    def test_partial_walkoff_without_relief_outs_does_not_score_effect_as_wrong(self):
        case = self.cases["wrong_starter_market_win"]
        claims = deepcopy(case["claims"])
        claims["bullpen_timing_effect"] = {
            key: value
            for key, value in claims["bullpen_timing_effect"].items()
            if "relief_" in key
        }
        actual = deepcopy(case["actual"])
        actual["home_runs_by_inning"][7:] = [1, 1]
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims, actual=actual
        )

        result = build_component_results(
            pregame, postgame, self.reference
        )[ComponentName.BULLPEN_TIMING_EFFECT]

        self.assertIsNone(result.value)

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

    def test_early_hook_without_bullpen_deciding_first_five_is_not_timing_inversion(self):
        claims = deepcopy(self.cases["wrong_starter_market_win"]["claims"])
        claims["primary_scoring_source"]["timing"] = "late"
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertNotIn("timing_inversion", artifact.secondary_tags)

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

    def test_28_baserunners_and_three_runs_preserve_traffic_and_tag_conversion_loss(self):
        pregame, postgame = self._artifacts("traffic_sequence")

        artifact = grade_game(pregame, postgame, self.reference, self.config)
        components = {item.name: item for item in artifact.component_scores}

        self.assertEqual(components[ComponentName.TRAFFIC_CREATION].score, 100.0)
        self.assertEqual(components[ComponentName.RUN_CONVERSION].score, 50.0)
        self.assertIn("traffic_model_supported", artifact.secondary_tags)
        self.assertIn("sequencing_conversion_loss", artifact.secondary_tags)

    def test_winning_selection_with_wrong_starter_collapse_is_never_a(self):
        pregame, postgame = self._artifacts("wrong_starter_market_win")

        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertEqual(artifact.script_score, 75.0)
        self.assertEqual(artifact.script_grade, ScriptGrade.B)
        self.assertIn("starter_collapse_inversion", artifact.secondary_tags)
        self.assertEqual(artifact.market_results[0].result, "WIN")

    def test_missing_legacy_side_claim_is_unscorable_and_not_inferred_from_pick(self):
        case = self.cases["wrong_starter_market_win"]
        claims = deepcopy(case["claims"])
        del claims["side_margin"]
        pregame, postgame = self._artifacts(
            "wrong_starter_market_win", claims=claims
        )

        component_results = build_component_results(
            pregame, postgame, self.reference
        )
        artifact = grade_game(pregame, postgame, self.reference, self.config)

        self.assertIsNone(component_results[ComponentName.SIDE_MARGIN].value)
        self.assertNotIn(
            ComponentName.SIDE_MARGIN,
            {item.name for item in artifact.component_scores},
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
