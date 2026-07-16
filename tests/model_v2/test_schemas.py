import unittest
import warnings
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from enum import Enum
from json import loads

from pydantic import ValidationError

from analysis_tools.model_v2.schemas import (
    AuditArtifact,
    FittedArtifact,
    FrozenJsonMapping,
    Phase,
    PostgameArtifact,
    PregameArtifact,
    RelieverLine,
    ScriptGrade,
)


KST = timezone(timedelta(hours=9))
HASH_A = "sha256:" + "a" * 64
HASH_B = "sha256:" + "b" * 64
HASH_C = "sha256:" + "c" * 64
HASH_D = "sha256:" + "d" * 64


def kst_datetime(hour, minute=0):
    return datetime(2026, 7, 14, hour, minute, tzinfo=KST)


def split_market_payloads():
    return (
        ("market movement", {"market": {"movement": 0.2}}),
        ("line movement", {"line": {"movement": 0.2}}),
        ("odds movement", {"odds": {"movement": 0.2}}),
        ("decimal price", {"decimal": {"price": 1.55}}),
        ("market price", {"market": {"price": 1.55}}),
        ("moneyline price", {"moneyline": {"price": 1.55}}),
        ("market thresholds", {"market": {"thresholds": {"total": 8.5}}}),
        ("betman thresholds", {"betman": {"thresholds": {"total": 8.5}}}),
        (
            "oddsportal thresholds",
            {"oddsportal": {"thresholds": {"total": 8.5}}},
        ),
        (
            "camel ancestor threshold",
            {"marketData": {"alert_threshold": 1.5}},
        ),
        (
            "camel vendor threshold",
            {"betMan": {"alertThreshold": 1.5}},
        ),
    )


def market_product_payloads():
    product_keys = (
        "full_game_total",
        "firstFiveTotal",
        "full-game-handicap",
        "first_five_handicap",
        "runLine",
        "total-line",
    )
    payloads = []
    for key in product_keys:
        payloads.append((f"direct {key}", {"model": {key: 1.5}}))
        for container in ("threshold", "thresholds"):
            payloads.append(
                (
                    f"{container} container {key}",
                    {container: {key: 1.5}},
                )
            )
    payloads.extend(
        (
            ("plural markets movement", {"markets": {"movement": 0.2}}),
            ("plural lines movement", {"lines": {"movement": 0.2}}),
        )
    )
    return tuple(payloads)


def explicit_market_payloads():
    direct_keys = (
        "moneyline",
        "money_line",
        "opening_line",
        "closingLine",
        "betting-line",
        "wager_line",
        "runLine",
        "total-line",
        "over_under",
        "bookmaker",
        "bookmakers",
        "sportsbook",
        "sports_book",
        "betman",
        "oddsportal",
        "wager",
        "betting",
        "bet",
        "vig",
        "juice",
        "payout",
        "wager_price",
        "marketPrice",
        "moneyline-price",
        "decimalprice",
        "american_price",
        "fractionalPrice",
        "decimal_odds",
        "decimalodds",
        "AmericanOdds",
        "americanodds",
        "fractional_odds",
        "fractionalodds",
        "impliedOdds",
        "impliedodds",
        "homeodds",
        "awayodds",
        "bestodds",
        "closingodds",
        "marketmovement",
        "lineMovement",
        "oddsmovement",
        "bet_odds_ratio",
        "betoddsratio",
        "bettingoddsratio",
        "wageroddsratio",
        "wagerOddsRatio",
        "moneylineOddsRatio",
        "bookmakerOddsRatio",
        "sportsbookOddsRatio",
        "marketOddsRatio",
        "betmanOddsRatio",
        "oddsportalOddsRatio",
        "vigOddsRatio",
        "juiceOddsRatio",
        "pointspread",
        "point_spread",
        "handicap",
        "home_handicap",
        "openingtotal",
        "closingTotal",
    )
    payloads = [
        (f"direct {key}", {"nested": {key: 1.5}}) for key in direct_keys
    ]
    payloads.extend(
        (
            ("market context", {"inputs": {"markets": {"value": 1.5}}}),
            ("sportsbook context", {"sportsbook": {"feed": "consensus"}}),
            ("betman context", {"sources": {"betMan": {"value": 1.5}}}),
            ("oddsportal context", {"oddsPortal": {"snapshot": "closing"}}),
            ("raw odds", {"model": {"homeOdds": 1.55}}),
            ("raw payout", {"model": {"payout_rate": 0.9}}),
            ("decimal price", {"model": {"decimalPrice": 1.55}}),
            ("moneyline price", {"model": {"moneyline-price": -120}}),
            ("closing line", {"model": {"closingLine": 1.5}}),
            ("line movement", {"line": {"movement": 0.25}}),
            ("odds movement", {"odds": {"movement": 0.25}}),
            ("wager price path", {"wager": {"price": 1.55}}),
            ("american price path", {"american": {"price": -120}}),
            ("fractional price path", {"fractional": {"price": "5/4"}}),
        )
    )
    return tuple(payloads)


def ambiguous_market_compound_payloads():
    suffix_spellings = (
        ("odds", "Odds", "odds"),
        ("oddsratio", "OddsRatio", "odds_ratio"),
        ("oddsratios", "OddsRatios", "odds_ratios"),
        ("logodds", "LogOdds", "log_odds"),
        ("line", "Line", "line"),
        ("price", "Price", "price"),
        ("spread", "Spread", "spread"),
        ("total", "Total", "total"),
        ("payout", "Payout", "payout"),
        ("handicap", "Handicap", "handicap"),
        ("movement", "Movement", "movement"),
        ("threshold", "Threshold", "threshold"),
        ("vig", "Vig", "vig"),
        ("juice", "Juice", "juice"),
    )
    keys = [
        spelling
        for prefix in ("bet", "vig", "juice")
        for compact, camel, snake in suffix_spellings
        for spelling in (prefix + compact, prefix + camel, f"{prefix}_{snake}")
    ]
    keys.extend(
        (
            "vigrate",
            "vigpercent",
            "vigpercentage",
            "juicerate",
            "juicepercent",
            "juicepercentage",
        )
    )
    return tuple((key, {"nested": {key: 1.5}}) for key in keys)


def ambiguous_market_prefix_baseball_payloads():
    keys = (
        "beta",
        "beta_coefficient",
        "better",
        "beta_log_odds",
        "between",
        "between_team_variance",
        "better_pitching_score",
        "betweenness",
        "betweenness_centrality",
        "juiced",
        "juiced_ball",
        "juiced_ball_index",
    )
    return tuple((key, {"statistics": {key: 0.5}}) for key in keys)


def legitimate_baseball_json():
    return {
        "physics": {
            "pitch_movement": {
                "release_line": 5.9,
                "horizontal": 11.2,
            }
        },
        "pitcher": {"movement_profile": {"arm_side": 8.1}},
        "fatigue": {"warning_threshold": 0.75},
        "geometry": {"foul_line": {"detection_threshold": 0.8}},
        "statistics": {
            "log_odds": -0.42,
            "logodds": -0.42,
            "home_log_odds": -0.38,
            "pitcher_log_odds": -0.31,
            "conditional_log_odds": -0.27,
            "odds_ratio": 1.08,
            "odds_ratios": [1.08, 0.96],
            "home_odds_ratio": 1.05,
            "home_odds_ratios": [1.05, 0.98],
            "adjusted_batting_odds_ratio": 1.04,
            "parkAdjustedOddsRatios": [1.01, 0.99],
            "total_bases": 12,
            "home_total_runs": 5,
            "thresholds": {"minimum_sample_size": 30},
        },
        "replacement_price_index": 0.42,
    }


def minimal_pregame_payload():
    return {
        "schema_version": "2.0",
        "model_version": "kbo-v2.0.0",
        "game_id": "20260714-LG-KT",
        "scheduled_first_pitch": kst_datetime(18, 30),
        "generated_at": kst_datetime(17),
        "phase": "FINAL",
        "immutable": True,
        "home_team": {"team_id": "KT", "name": "KT Wiz"},
        "away_team": {"team_id": "LG", "name": "LG Twins"},
        "home_starter": {
            "player_id": "KT-SP-01",
            "team_id": "KT",
            "name": "Home Starter",
        },
        "away_starter": {
            "player_id": "LG-SP-01",
            "team_id": "LG",
            "name": "Away Starter",
        },
        "lineups": {
            "home": [{"player_id": "KT-B-01"}],
            "away": [{"player_id": "LG-B-01"}],
        },
        "bullpen": {
            "home": {"available": ["KT-RP-01"]},
            "away": {"available": ["LG-RP-01"]},
        },
        "park_weather": {
            "park_id": "suwon",
            "temperature_c": 25.5,
            "roof_closed": False,
        },
        "market_thresholds": {
            "full_game_handicap": 1.5,
            "full_game_handicap_team_id": "KT",
            "full_game_total": 8.5,
            "source_name": "market-consensus",
            "source_url": "https://example.test/market",
            "source_hash": HASH_A,
        },
        "source_snapshots": [
            {
                "source_name": "kbo-official",
                "source_url": "https://example.test/game",
                "sha256": HASH_A,
                "captured_at": kst_datetime(16, 55),
            }
        ],
        "features": {
            "starter": {
                "home": {"era": 2.5, "pitch_mix": [0.5, 0.3, 0.2]},
                "away": {"era": 3.1, "pitch_mix": [0.4, 0.4, 0.2]},
            }
        },
        "prediction_intervals": {
            "home_runs": {
                "lower": 2.0,
                "median": 4.1,
                "upper": 6.5,
                "coverage": 0.7,
            },
            "away_runs": {
                "lower": 1.5,
                "median": 3.6,
                "upper": 6.0,
                "coverage": 0.7,
            },
            "total_runs": {
                "lower": 5.0,
                "median": 7.7,
                "upper": 11.0,
                "coverage": 0.7,
            },
        },
        "segment_predictions": [
            {
                "segment": "FULL_GAME",
                "expected_home_runs": 4.1,
                "expected_away_runs": 3.6,
                "home_win_probability": 0.57,
            },
            {
                "segment": "FIRST_FIVE",
                "expected_home_runs": 2.3,
                "expected_away_runs": 2.0,
                "home_win_probability": 0.54,
            },
        ],
        "data_quality_flags": [
            {
                "code": "LINEUP_CONFIRMED",
                "severity": "INFO",
                "message": "Official lineup captured",
                "evidence": {"source": "kbo-official"},
            }
        ],
        "baseball_input_hash": HASH_B,
    }


def minimal_postgame_payload():
    away_by_inning = (1, 0, 0, 1, 0, 0, 0, 0, 1)
    home_by_inning = (0, 2, 0, 0, 0, 1, 0, 1, None)
    return {
        "schema_version": "2.0",
        "model_version": "kbo-v2.0.0",
        "game_id": "20260714-LG-KT",
        "home_team": {"team_id": "KT", "name": "KT Wiz"},
        "away_team": {"team_id": "LG", "name": "LG Twins"},
        "official_status": "FINAL",
        "completed_at": kst_datetime(22, 15),
        "final_score": {"home": 4, "away": 3},
        "first_five_score": {"home": 2, "away": 2},
        "inning_scores": [
            {"inning": inning, "home": home, "away": away}
            for inning, (home, away) in enumerate(
                zip(home_by_inning, away_by_inning), start=1
            )
        ],
        "starter_lines": [
            {
                "player_id": "KT-SP-01",
                "team_id": "KT",
                "outs": 18,
                "batters_faced": 24,
                "pitches": 91,
                "hits": 5,
                "doubles": 1,
                "triples": 0,
                "home_runs": 1,
                "walks": 2,
                "hit_by_pitch": 0,
                "strikeouts": 7,
                "runs": 2,
            },
            {
                "player_id": "LG-SP-01",
                "team_id": "LG",
                "outs": 15,
                "batters_faced": 22,
                "pitches": 88,
                "hits": 6,
                "doubles": 2,
                "triples": 0,
                "home_runs": 0,
                "walks": 1,
                "hit_by_pitch": 1,
                "strikeouts": 5,
                "runs": 2,
            },
        ],
        "reliever_lines": [
            {
                "player_id": "KT-RP-01",
                "team_id": "KT",
                "role": "CLOSER",
                "entry_inning": 7,
                "outs": 9,
                "pitches": 32,
                "inherited_runners": 0,
                "runs": 1,
            },
            {
                "player_id": "LG-RP-01",
                "team_id": "LG",
                "role": "RELIEF",
                "entry_inning": 6,
                "outs": 9,
                "pitches": 47,
                "inherited_runners": 1,
                "runs": 2,
            },
        ],
        "team_lines": [
            {
                "team_id": "KT",
                "hits": 9,
                "walks": 3,
                "hit_by_pitch": 1,
                "extra_base_hits": 3,
                "home_runs": 1,
                "grounded_into_double_plays": 1,
                "left_on_base": 7,
                "stolen_bases": 1,
                "caught_stealing": 0,
                "errors": 0,
                "runs": 4,
            },
            {
                "team_id": "LG",
                "hits": 7,
                "walks": 2,
                "hit_by_pitch": 0,
                "extra_base_hits": 2,
                "home_runs": 1,
                "grounded_into_double_plays": 2,
                "left_on_base": 6,
                "stolen_bases": 0,
                "caught_stealing": 1,
                "errors": 1,
                "runs": 3,
            },
        ],
        "base_runs": [
            {"team_id": "KT", "value": 4.35},
            {"team_id": "LG", "value": 3.22},
        ],
        "re24": [
            {"team_id": "KT", "value": 1.12},
            {"team_id": "LG", "value": -1.12},
        ],
        "exclusion_reasons": [],
        "source_snapshots": [
            {
                "source_name": "kbo-official",
                "source_url": "https://example.test/boxscore",
                "sha256": HASH_C,
                "captured_at": kst_datetime(22, 20),
            }
        ],
        "reference_stats_revision": HASH_D,
    }


def minimal_nonfinal_postgame_payload():
    payload = minimal_postgame_payload()
    payload["official_status"] = "POSTPONED"
    payload["exclusion_reasons"] = ["RAINOUT"]
    for field in (
        "completed_at",
        "final_score",
        "first_five_score",
        "inning_scores",
        "starter_lines",
        "reliever_lines",
        "team_lines",
        "base_runs",
        "re24",
    ):
        del payload[field]
    return payload


def minimal_audit_payload():
    return {
        "schema_version": "2.0",
        "game_id": "20260714-LG-KT",
        "pregame_revision": HASH_A,
        "postgame_revision": HASH_B,
        "reference_stats_revision": HASH_D,
        "component_scores": [
            {
                "name": "STARTER_SURVIVAL",
                "score": 50.0,
                "weight": 25,
                "scorable": True,
                "evidence": {
                    "scorable": True,
                    "home_outs": 18,
                    "away_outs": 15,
                },
            },
            {
                "name": "SCORING_ENVIRONMENT",
                "score": 50.0,
                "weight": 20,
                "scorable": True,
                "evidence": {"scorable": True, "total_runs": 7},
            },
            {
                "name": "SIDE_MARGIN",
                "score": 100.0,
                "weight": 15,
                "scorable": True,
                "evidence": {"scorable": True, "home_margin": 1},
            },
            {
                "name": "TRAFFIC_CREATION",
                "score": 100.0,
                "weight": 15,
                "scorable": True,
                "evidence": {"scorable": True, "traffic": 13},
            },
            {
                "name": "RUN_CONVERSION",
                "score": 100.0,
                "weight": 15,
                "scorable": True,
                "evidence": {"scorable": True, "runs": 7},
            },
            {
                "name": "BULLPEN_TIMING_EFFECT",
                "score": 100.0,
                "weight": 10,
                "scorable": True,
                "evidence": {"scorable": True, "entry_inning": 6},
            },
        ],
        "script_score": 77.5,
        "script_grade": "A",
        "primary_cause": "starter",
        "secondary_tags": ["LOW_TRAFFIC", "LATE_HOME_RUN"],
        "market_results": [
            {
                "market_id": "full-game-handicap",
                "threshold": 1.5,
                "result": "LOSS",
                "evidence": {"home_margin": 1},
            }
        ],
        "evidence": {
            "scorable_component_count": 6,
            "scorable_original_weight": 100,
            "minimum_scorable_components": 4,
            "minimum_original_weight": 70,
            "sufficient_for_score": True,
            "primary_source_supported": True,
            "primary_source_inverted": False,
            "starter_collapse_inverted": False,
            "timing_inverted": False,
            "central_scenario_reversed": False,
            "side_supported": True,
            "scoring_environment_supported": True,
            "score_meets_a_threshold": True,
            "a_eligible": True,
            "a_ineligibility_reasons": [],
        },
        "exclusion_reasons": [],
    }


def excluded_audit_payload(*reasons):
    payload = minimal_audit_payload()
    payload.update(
        script_score=0,
        script_grade="EXCLUDED",
        primary_cause=None,
        exclusion_reasons=list(reasons),
    )
    payload["evidence"].update(
        score_meets_a_threshold=False,
        a_eligible=False,
        a_ineligibility_reasons=["script_score_below_75"],
    )
    return payload


def minimal_fitted_payload():
    return {
        "schema_version": "2.0",
        "model_version": "kbo-v2.0.0",
        "generated_at": kst_datetime(16),
        "fitted_at": kst_datetime(15, 45),
        "training_started_at": datetime(2024, 3, 1, tzinfo=KST),
        "training_ended_at": datetime(2026, 6, 18, 23, 59, tzinfo=KST),
        "feature_schema_hash": HASH_A,
        "parameter_hash": HASH_B,
        "training_data_hash": HASH_C,
        "source_hashes": [HASH_A, HASH_B],
        "reference_stats_revision": HASH_D,
        "parameters": {
            "starter": {"intercept": 0.12, "coefficients": [0.4, -0.2]},
            "bullpen": {"half_life_days": 14},
        },
        "metrics": {"mae": 1.31, "folds": [1.29, 1.33]},
    }


class ArtifactImmutabilityContractTest(unittest.TestCase):
    def test_freezer_rejects_duplicate_exact_and_normalized_mapping_keys(self):
        class HostileMapping(Mapping):
            def __init__(self, items):
                self._items = tuple(items)

            def __getitem__(self, key):
                for candidate, value in reversed(self._items):
                    if candidate == key:
                        return value
                raise KeyError(key)

            def __iter__(self):
                return (key for key, _ in self._items)

            def __len__(self):
                return len(self._items)

            def items(self):
                return self._items

        cases = (
            (("duplicate_key", 1), ("duplicate_key", 2)),
            (("Duplicate-Key", 1), ("duplicate_key", 2)),
        )
        for items in cases:
            with self.subTest(items=items):
                payload = minimal_pregame_payload()
                payload["features"] = {"hostile": HostileMapping(items)}
                with self.assertRaisesRegex(
                    ValidationError, "duplicate .*JSON object key"
                ):
                    PregameArtifact.model_validate(payload)

    def test_frozen_json_mapping_uses_indexed_lookup_and_ordered_iteration(self):
        class CountingItems(tuple):
            iterations = 0

            def __iter__(self):
                self.iterations += 1
                return super().__iter__()

        items = CountingItems((f"key-{index}", index) for index in range(1_000))
        mapping = FrozenJsonMapping(items)
        items.iterations = 0

        for _ in range(100):
            self.assertEqual(mapping["key-999"], 999)

        self.assertEqual(items.iterations, 0)
        self.assertEqual(len(mapping.items()), 1_000)
        self.assertEqual(len(mapping.keys()), 1_000)
        self.assertEqual(len(mapping.values()), 1_000)
        self.assertEqual(list(mapping.items()), list(items))
        self.assertEqual(list(mapping.keys())[:2], ["key-0", "key-1"])
        self.assertEqual(list(mapping.values())[-2:], [998, 999])
        self.assertEqual(mapping, dict(items))
        self.assertIs(deepcopy(mapping), mapping)
        with self.assertRaises(TypeError):
            hash(mapping)

    def test_all_artifacts_support_deepcopy_and_deep_model_copy(self):
        cases = (
            (PregameArtifact, minimal_pregame_payload()),
            (PostgameArtifact, minimal_postgame_payload()),
            (AuditArtifact, minimal_audit_payload()),
            (FittedArtifact, minimal_fitted_payload()),
        )

        for model, payload in cases:
            with self.subTest(model=model.__name__):
                artifact = model.model_validate(payload)
                self.assertEqual(deepcopy(artifact), artifact)
                self.assertEqual(artifact.model_copy(deep=True), artifact)

    def test_model_copy_updates_are_revalidated_and_refrozen(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())

        with self.assertRaisesRegex(ValidationError, "market"):
            artifact.model_copy(
                update={"features": {"sportsbook": {"odds": 1.55}}}
            )
        with self.assertRaisesRegex(ValidationError, "game_id"):
            artifact.model_copy(update={"game_id": "unstable/id"})

        copied = artifact.model_copy(update={"features": legitimate_baseball_json()})
        with self.assertRaises(TypeError):
            copied.features["statistics"]["total_bases"] = 13

    def test_model_copy_without_update_honors_shallow_and_deep_modes(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())

        shallow = artifact.model_copy()
        deep = artifact.model_copy(deep=True)

        self.assertIs(shallow.home_team, artifact.home_team)
        self.assertIsNot(deep.home_team, artifact.home_team)
        self.assertEqual(deep, artifact)

    def test_python_datetime_strings_are_rejected_but_json_strings_parse(self):
        cases = (
            ("generated_at",),
            ("source_snapshots", 0, "captured_at"),
        )
        for path in cases:
            with self.subTest(path=path):
                payload = minimal_pregame_payload()
                target = payload
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = target[path[-1]].isoformat()
                with self.assertRaisesRegex(ValidationError, "datetime"):
                    PregameArtifact.model_validate(payload)

        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        self.assertEqual(
            PregameArtifact.model_validate_json(artifact.model_dump_json()),
            artifact,
        )

    def test_enum_parsers_reject_unrelated_enum_instances(self):
        class ForeignPhase(str, Enum):
            FINAL = "FINAL"

        payload = minimal_pregame_payload()
        payload["phase"] = ForeignPhase.FINAL
        with self.assertRaisesRegex(ValidationError, "Phase"):
            PregameArtifact.model_validate(payload)

        payload = minimal_pregame_payload()
        payload["phase"] = Phase.FINAL
        self.assertEqual(PregameArtifact.model_validate(payload).phase, Phase.FINAL)

    def test_extensible_json_rejects_excessive_depth_and_nodes(self):
        too_deep = {"value": 1}
        for _ in range(65):
            too_deep = {"level": too_deep}
        payload = minimal_pregame_payload()
        payload["features"] = too_deep
        with self.assertRaisesRegex(ValidationError, "depth"):
            PregameArtifact.model_validate(payload)

        payload = minimal_pregame_payload()
        payload["features"] = {"values": list(range(10_001))}
        with self.assertRaisesRegex(ValidationError, "node"):
            PregameArtifact.model_validate(payload)

    def test_extensible_json_bounds_key_and_string_lengths(self):
        payload = minimal_pregame_payload()
        payload["features"] = {"k" * 513: 1}
        with self.assertRaisesRegex(ValidationError, "key length"):
            PregameArtifact.model_validate(payload)

        payload = minimal_pregame_payload()
        payload["features"] = {"note": "x" * 1_000_001}
        with self.assertRaisesRegex(ValidationError, "string length"):
            PregameArtifact.model_validate(payload)

    def test_extensible_collection_lengths_are_bounded(self):
        cases = []

        payload = minimal_pregame_payload()
        payload["phase"] = "PRELINEUP"
        payload["source_snapshots"] = [
            {"source_name": f"source-{index}"} for index in range(65)
        ]
        cases.append(("sources", PregameArtifact, payload))

        payload = minimal_pregame_payload()
        payload["segment_predictions"].append(
            deepcopy(payload["segment_predictions"][0])
        )
        cases.append(("predictions", PregameArtifact, payload))

        payload = minimal_postgame_payload()
        payload["inning_scores"].extend(
            deepcopy(payload["inning_scores"][0]) for _ in range(22)
        )
        cases.append(("innings", PostgameArtifact, payload))

        payload = minimal_postgame_payload()
        payload["reliever_lines"] = [
            {
                "player_id": f"RP-{index}",
                "team_id": "KT" if index % 2 == 0 else "LG",
                "role": "RELIEF",
                "entry_inning": 6,
                "outs": 0,
                "pitches": 0,
                "inherited_runners": 0,
                "runs": 0,
            }
            for index in range(65)
        ]
        cases.append(("relievers", PostgameArtifact, payload))

        payload = minimal_audit_payload()
        payload["component_scores"] = [
            deepcopy(payload["component_scores"][0]) for _ in range(7)
        ]
        cases.append(("components", AuditArtifact, payload))

        payload = minimal_audit_payload()
        template = payload["market_results"][0]
        payload["market_results"] = [
            {**deepcopy(template), "market_id": f"market-{index}"}
            for index in range(65)
        ]
        cases.append(("results", AuditArtifact, payload))

        payload = minimal_audit_payload()
        payload["secondary_tags"] = [f"TAG-{index}" for index in range(65)]
        cases.append(("tags", AuditArtifact, payload))

        payload = minimal_nonfinal_postgame_payload()
        payload["exclusion_reasons"] = [
            f"REASON-{index}" for index in range(33)
        ]
        cases.append(("reasons", PostgameArtifact, payload))

        for name, model, payload in cases:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValidationError, "at most"):
                    model.model_validate(payload)

    def test_combined_json_node_budget_is_artifact_wide(self):
        payload = minimal_pregame_payload()
        payload["lineups"] = {"values": list(range(5_400))}
        payload["bullpen"] = {"values": list(range(5_400))}
        payload["features"] = {"values": list(range(5_400))}
        with self.assertRaisesRegex(ValidationError, "combined JSON node budget"):
            PregameArtifact.model_validate(payload)

        payload = minimal_audit_payload()
        for component in payload["component_scores"]:
            component["evidence"] = {
                "scorable": True,
                "values": list(range(8_100)),
            }
        with self.assertRaisesRegex(ValidationError, "combined JSON node budget"):
            AuditArtifact.model_validate(payload)

        payload = minimal_fitted_payload()
        payload["parameters"] = {"values": list(range(8_100))}
        payload["metrics"] = {"values": list(range(8_100))}
        with self.assertRaisesRegex(ValidationError, "combined JSON node budget"):
            FittedArtifact.model_validate(payload)

    def test_enum_bytes_and_unordered_tuple_inputs_are_rejected(self):
        enum_cases = (
            (PregameArtifact, minimal_pregame_payload(), ("phase",), b"FINAL"),
            (
                PregameArtifact,
                minimal_pregame_payload(),
                ("segment_predictions", 0, "segment"),
                b"FULL_GAME",
            ),
            (
                PregameArtifact,
                minimal_pregame_payload(),
                ("data_quality_flags", 0, "severity"),
                b"INFO",
            ),
            (
                PostgameArtifact,
                minimal_postgame_payload(),
                ("official_status",),
                b"FINAL",
            ),
            (
                AuditArtifact,
                minimal_audit_payload(),
                ("script_grade",),
                b"A",
            ),
            (
                AuditArtifact,
                minimal_audit_payload(),
                ("component_scores", 0, "name"),
                b"STARTER_SURVIVAL",
            ),
            (
                AuditArtifact,
                minimal_audit_payload(),
                ("primary_cause",),
                b"starter",
            ),
        )
        for model, payload, path, value in enum_cases:
            with self.subTest(model=model.__name__, path=path):
                target = payload
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaises(ValidationError):
                    model.model_validate(payload)

        unordered_cases = (
            (PregameArtifact, minimal_pregame_payload(), "source_snapshots", set()),
            (PostgameArtifact, minimal_postgame_payload(), "exclusion_reasons", set()),
            (AuditArtifact, minimal_audit_payload(), "secondary_tags", {"TAG"}),
            (FittedArtifact, minimal_fitted_payload(), "source_hashes", {HASH_A}),
        )
        for model, payload, field, value in unordered_cases:
            with self.subTest(model=model.__name__, field=field):
                payload[field] = value
                with self.assertRaisesRegex(ValidationError, "ordered collection"):
                    model.model_validate(payload)


class PregameArtifactTest(unittest.TestCase):
    def test_valid_pregame_round_trip_preserves_kst_and_input_hash(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            dumped_json = artifact.model_dump_json()
            restored = PregameArtifact.model_validate_json(dumped_json)

        self.assertEqual(caught, [])
        self.assertEqual(restored, artifact)
        self.assertEqual(artifact.phase, Phase.FINAL)
        self.assertEqual(artifact.generated_at.utcoffset(), timedelta(hours=9))
        self.assertEqual(artifact.baseball_input_hash, HASH_B)
        self.assertNotEqual(
            artifact.baseball_input_hash, artifact.source_snapshots[0].sha256
        )
        self.assertIsInstance(loads(dumped_json)["features"]["starter"]["home"], dict)

    def test_final_pregame_requires_generation_before_first_pitch(self):
        payload = minimal_pregame_payload()
        payload["generated_at"] = payload["scheduled_first_pitch"]

        with self.assertRaisesRegex(
            ValidationError, "final pregame artifact must precede first pitch"
        ):
            PregameArtifact.model_validate(payload)

    def test_winner_market_selection_requires_no_numeric_threshold(self):
        payload = minimal_pregame_payload()
        payload["market_thresholds"] = None
        payload["market_selections"] = [{"kind": "winner", "team_id": "KT"}]
        try:
            artifact = PregameArtifact.model_validate(payload)
        except ValidationError as error:
            self.fail(f"threshold-free winner selection was rejected: {error}")

        self.assertIsNone(artifact.market_selections[0].value)

    def test_market_odds_are_rejected_from_features(self):
        payload = minimal_pregame_payload()
        payload["features"]["home_odds"] = 1.55

        with self.assertRaisesRegex(
            ValidationError, "market prices found in baseball features"
        ):
            PregameArtifact.model_validate(payload)

    def test_market_keys_are_rejected_case_insensitively_at_any_depth(self):
        forbidden_paths = (
            ("nested odds", {"nested": [{"DecimalOdds": 1.55}]}),
            ("payout", {"model": {"PAYOUT_RATE": 0.9}}),
            ("decimal price", {"inputs": [{"decimal_price": 1.55}]}),
            ("market price", {"marketPrice": 1.55}),
            ("moneyline price", {"moneyline_price": 1.55}),
            ("movement", {"lineMovement": {"open": 1.5}}),
            (
                "threshold container",
                {"nested": [{"market_thresholds": {"full_game": 1.5}}]},
            ),
            (
                "explicit selections",
                {"explicit_selections": [{"kind": "full_total", "value": 8.5}]},
            ),
        )

        for name, features in forbidden_paths:
            with self.subTest(name=name):
                payload = minimal_pregame_payload()
                payload["features"] = features
                with self.assertRaisesRegex(ValidationError, "market"):
                    PregameArtifact.model_validate(payload)

    def test_baseball_price_and_movement_features_are_allowed(self):
        payload = minimal_pregame_payload()
        payload["features"] = legitimate_baseball_json()

        artifact = PregameArtifact.model_validate(payload)

        self.assertEqual(
            artifact.features["physics"]["pitch_movement"]["horizontal"],
            11.2,
        )
        self.assertEqual(artifact.features["statistics"]["odds_ratio"], 1.08)

    def test_explicit_market_contexts_and_fields_are_rejected_from_features(self):
        for name, features in explicit_market_payloads():
            with self.subTest(name=name):
                payload = minimal_pregame_payload()
                payload["features"] = features
                with self.assertRaisesRegex(ValidationError, "market"):
                    PregameArtifact.model_validate(payload)

    def test_ambiguous_market_prefix_boundaries_in_features(self):
        for name, features in ambiguous_market_prefix_baseball_payloads():
            with self.subTest(kind="baseball", name=name):
                payload = minimal_pregame_payload()
                payload["features"] = features
                PregameArtifact.model_validate(payload)

        for name, features in ambiguous_market_compound_payloads():
            with self.subTest(kind="market", name=name):
                payload = minimal_pregame_payload()
                payload["features"] = features
                with self.assertRaisesRegex(ValidationError, "market"):
                    PregameArtifact.model_validate(payload)

    def test_split_market_paths_are_rejected_from_features(self):
        for name, features in split_market_payloads():
            with self.subTest(name=name):
                payload = minimal_pregame_payload()
                payload["features"] = features
                with self.assertRaisesRegex(ValidationError, "market"):
                    PregameArtifact.model_validate(payload)

    def test_market_product_thresholds_are_rejected_from_features(self):
        for name, features in market_product_payloads():
            with self.subTest(name=name):
                payload = minimal_pregame_payload()
                payload["features"] = features
                with self.assertRaisesRegex(ValidationError, "market"):
                    PregameArtifact.model_validate(payload)

    def test_final_requires_a_hashed_source_snapshot(self):
        for snapshots in ([], [{"source_name": "kbo", "sha256": None}]):
            with self.subTest(snapshots=snapshots):
                payload = minimal_pregame_payload()
                payload["source_snapshots"] = snapshots
                with self.assertRaisesRegex(
                    ValidationError, "FINAL pregame requires a hashed source snapshot"
                ):
                    PregameArtifact.model_validate(payload)

    def test_final_source_snapshots_require_causal_capture_times(self):
        cases = (
            ("missing", None),
            ("post generation", kst_datetime(17, 1)),
            ("post first pitch", kst_datetime(19)),
        )
        for name, captured_at in cases:
            with self.subTest(name=name):
                payload = minimal_pregame_payload()
                if captured_at is None:
                    del payload["source_snapshots"][0]["captured_at"]
                else:
                    payload["source_snapshots"][0]["captured_at"] = captured_at
                with self.assertRaisesRegex(
                    ValidationError, "captured_at.*generated_at"
                ):
                    PregameArtifact.model_validate(payload)

    def test_segment_predictions_require_exact_membership(self):
        cases = (
            (
                "missing first five",
                [minimal_pregame_payload()["segment_predictions"][0]],
            ),
            (
                "duplicate full game",
                [minimal_pregame_payload()["segment_predictions"][0]] * 2,
            ),
        )
        for name, predictions in cases:
            with self.subTest(name=name):
                payload = minimal_pregame_payload()
                payload["segment_predictions"] = deepcopy(predictions)
                with self.assertRaisesRegex(
                    ValidationError, "exactly one FIRST_FIVE and one FULL_GAME"
                ):
                    PregameArtifact.model_validate(payload)

        payload = minimal_pregame_payload()
        payload["segment_predictions"][0]["segment"] = "UNKNOWN"
        with self.assertRaisesRegex(ValidationError, "segment"):
            PregameArtifact.model_validate(payload)

    def test_duplicate_pregame_source_snapshot_revisions_are_rejected(self):
        payload = minimal_pregame_payload()
        duplicate = deepcopy(payload["source_snapshots"][0])
        duplicate["source_name"] = "second-source"
        payload["source_snapshots"].append(duplicate)

        with self.assertRaisesRegex(ValidationError, "source snapshot revisions"):
            PregameArtifact.model_validate(payload)

    def test_prelineup_preserves_phase_without_requiring_snapshot(self):
        payload = minimal_pregame_payload()
        payload["phase"] = "PRELINEUP"
        payload["source_snapshots"] = [{"source_name": "lineup-watch"}]
        del payload["market_thresholds"]

        artifact = PregameArtifact.model_validate(payload)

        self.assertEqual(artifact.phase, Phase.PRELINEUP)

    def test_invalid_phase_is_rejected(self):
        payload = minimal_pregame_payload()
        payload["phase"] = "POSTGAME"

        with self.assertRaises(ValidationError):
            PregameArtifact.model_validate(payload)

    def test_artifact_and_extensible_payloads_are_recursively_immutable(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())

        with self.assertRaises(ValidationError):
            artifact.game_id = "changed"
        with self.assertRaises(TypeError):
            artifact.features["starter"]["home"]["era"] = 9.99
        with self.assertRaises(AttributeError):
            artifact.features["starter"]["home"]["pitch_mix"].append(0.1)
        with self.assertRaises(TypeError):
            artifact.lineups["home"][0]["player_id"] = "changed"

    def test_unstable_or_colliding_identities_are_rejected(self):
        cases = (
            ("path separator", ("game_id",), "bad/id"),
            ("whitespace", ("game_id",), "bad id"),
            ("same teams", ("away_team", "team_id"), "KT"),
            ("same starters", ("away_starter", "player_id"), "KT-SP-01"),
            ("wrong starter team", ("home_starter", "team_id"), "LG"),
        )

        for name, path, value in cases:
            with self.subTest(name=name):
                payload = minimal_pregame_payload()
                target = payload
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaises(ValidationError):
                    PregameArtifact.model_validate(payload)

    def test_hashes_and_nested_models_are_strict(self):
        cases = (
            ("uppercase hash", ("baseball_input_hash",), "sha256:" + "A" * 64),
            ("bare hash", ("baseball_input_hash",), "a" * 64),
            ("nested extra", ("home_team", "unexpected"), True),
            ("immutable false", ("immutable",), False),
        )

        for name, path, value in cases:
            with self.subTest(name=name):
                payload = minimal_pregame_payload()
                target = payload
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaises(ValidationError):
                    PregameArtifact.model_validate(payload)

    def test_all_pregame_evidence_times_require_exact_kst_offset(self):
        cases = (
            ("naive generation", ("generated_at",), datetime(2026, 7, 14, 17)),
            (
                "utc first pitch",
                ("scheduled_first_pitch",),
                datetime(2026, 7, 14, 9, 30, tzinfo=timezone.utc),
            ),
            (
                "utc snapshot",
                ("source_snapshots", 0, "captured_at"),
                datetime(2026, 7, 14, 8, tzinfo=timezone.utc),
            ),
        )

        for name, path, value in cases:
            with self.subTest(name=name):
                payload = minimal_pregame_payload()
                target = payload
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaisesRegex(ValidationError, "KST|timezone-aware"):
                    PregameArtifact.model_validate(payload)


class PostgameArtifactTest(unittest.TestCase):
    def test_reliever_outs_are_required_and_validate_exact_team_workloads(self):
        self.assertIn("outs", RelieverLine.model_fields)

        payload = minimal_postgame_payload()
        payload["reliever_lines"][0]["outs"] = 9
        payload["reliever_lines"][1]["outs"] = 9
        artifact = PostgameArtifact.model_validate(payload)
        self.assertEqual(tuple(line.outs for line in artifact.reliever_lines), (9, 9))

        missing = deepcopy(payload)
        del missing["reliever_lines"][0]["outs"]
        with self.assertRaisesRegex(ValidationError, "outs"):
            PostgameArtifact.model_validate(missing)

        mismatched = deepcopy(payload)
        mismatched["reliever_lines"][0]["outs"] = 8
        with self.assertRaisesRegex(ValidationError, "defensive outs"):
            PostgameArtifact.model_validate(mismatched)

        walkoff = deepcopy(payload)
        walkoff["inning_scores"][-1].update(home=1, away=2)
        walkoff["final_score"] = {"home": 5, "away": 4}
        walkoff["team_lines"][0]["runs"] = 5
        walkoff["team_lines"][1]["runs"] = 4
        walkoff["reliever_lines"][0]["runs"] = 2
        walkoff["reliever_lines"][1].update(runs=3, outs=10)
        partial = PostgameArtifact.model_validate(walkoff)
        self.assertEqual(partial.reliever_lines[1].outs, 10)

    def test_reliever_outs_must_fit_outs_remaining_after_entry(self):
        impossible = minimal_postgame_payload()
        impossible["starter_lines"][0]["outs"] = 12
        impossible["reliever_lines"][0].update(entry_inning=9, outs=15)
        with self.assertRaisesRegex(ValidationError, "outs remaining after entry"):
            PostgameArtifact.model_validate(impossible)

        walkoff = minimal_postgame_payload()
        walkoff["inning_scores"][-1].update(home=1, away=2)
        walkoff["final_score"] = {"home": 5, "away": 4}
        walkoff["team_lines"][0]["runs"] = 5
        walkoff["team_lines"][1]["runs"] = 4
        walkoff["reliever_lines"][0]["runs"] = 2
        walkoff["starter_lines"][1].update(outs=24, batters_faced=29)
        walkoff["reliever_lines"][1].update(
            entry_inning=9,
            outs=1,
            runs=3,
        )

        artifact = PostgameArtifact.model_validate(walkoff)

        self.assertEqual(artifact.reliever_lines[1].outs, 1)

    def test_reliever_outs_are_cumulatively_feasible_after_entry(self):
        impossible = minimal_postgame_payload()
        impossible["starter_lines"][0]["outs"] = 23
        impossible["reliever_lines"][0].update(entry_inning=9, outs=2)
        impossible["reliever_lines"].append(
            {
                "player_id": "KT-RP-02",
                "team_id": "KT",
                "role": "RELIEF",
                "entry_inning": 9,
                "outs": 2,
                "pitches": 8,
                "inherited_runners": 0,
                "runs": 0,
            }
        )
        with self.assertRaisesRegex(
            ValidationError, "cumulative reliever outs.*after entry"
        ):
            PostgameArtifact.model_validate(impossible)

        legal = deepcopy(impossible)
        legal["starter_lines"][0]["outs"] = 24
        legal["reliever_lines"][0]["outs"] = 1

        artifact = PostgameArtifact.model_validate(legal)

        self.assertEqual(
            sum(line.outs for line in artifact.reliever_lines if line.team_id == "KT"),
            3,
        )

    def test_reliever_outs_cannot_cross_a_later_entry_handoff(self):
        walkoff = minimal_postgame_payload()
        walkoff["inning_scores"][-1].update(home=1, away=2)
        walkoff["final_score"] = {"home": 5, "away": 4}
        walkoff["team_lines"][0]["runs"] = 5
        walkoff["team_lines"][1]["runs"] = 4
        walkoff["reliever_lines"][0]["runs"] = 2
        walkoff["starter_lines"][1]["outs"] = 12
        walkoff["reliever_lines"][1].update(
            entry_inning=5,
            outs=13,
            runs=3,
        )
        walkoff["reliever_lines"].append(
            {
                "player_id": "LG-RP-02",
                "team_id": "LG",
                "role": "RELIEF",
                "entry_inning": 6,
                "outs": 0,
                "pitches": 5,
                "inherited_runners": 0,
                "runs": 0,
            }
        )

        with self.assertRaisesRegex(
            ValidationError, "pitcher outs before reliever entry.*chronological"
        ):
            PostgameArtifact.model_validate(walkoff)

    def test_same_inning_reliever_outs_require_feasible_handoff_order(self):
        impossible = minimal_postgame_payload()
        impossible["reliever_lines"][0]["outs"] = 3
        impossible["reliever_lines"].append(
            {
                "player_id": "KT-RP-02",
                "team_id": "KT",
                "role": "RELIEF",
                "entry_inning": 7,
                "outs": 6,
                "pitches": 24,
                "inherited_runners": 0,
                "runs": 0,
            }
        )

        with self.assertRaisesRegex(
            ValidationError, "same-inning reliever outs.*feasible chronological"
        ):
            PostgameArtifact.model_validate(impossible)

    def test_base_runs_values_must_be_nonnegative(self):
        payload = minimal_postgame_payload()
        payload["base_runs"][0]["value"] = -1.0

        with self.assertRaisesRegex(
            ValidationError, "BaseRuns values must be nonnegative"
        ):
            PostgameArtifact.model_validate(payload)

    def test_valid_postgame_round_trip_records_reference_revision(self):
        artifact = PostgameArtifact.model_validate(minimal_postgame_payload())

        restored = PostgameArtifact.model_validate_json(artifact.model_dump_json())

        self.assertEqual(restored, artifact)
        self.assertEqual(artifact.reference_stats_revision, HASH_D)
        self.assertEqual(artifact.completed_at.utcoffset(), timedelta(hours=9))

    def test_final_requires_complete_core_evidence_and_no_exclusions(self):
        mutations = (
            ("completed time", "completed_at", None),
            ("final score", "final_score", None),
            ("first five score", "first_five_score", None),
            ("innings", "inning_scores", []),
            ("starters", "starter_lines", []),
            ("teams", "team_lines", []),
            ("exclusion", "exclusion_reasons", ["MISSING_BOX_SCORE"]),
        )

        for name, field, value in mutations:
            with self.subTest(name=name):
                payload = minimal_postgame_payload()
                payload[field] = value
                with self.assertRaisesRegex(ValidationError, "FINAL postgame"):
                    PostgameArtifact.model_validate(payload)

    def test_final_requires_nonempty_hashed_source_snapshots(self):
        cases = (
            ("empty", []),
            (
                "unhashed",
                [{"source_name": "kbo-official", "captured_at": kst_datetime(22, 20)}],
            ),
        )
        for name, snapshots in cases:
            with self.subTest(name=name):
                payload = minimal_postgame_payload()
                payload["source_snapshots"] = snapshots
                with self.assertRaisesRegex(
                    ValidationError, "FINAL postgame requires hashed source snapshots"
                ):
                    PostgameArtifact.model_validate(payload)

    def test_nonfinal_requires_nonempty_hashed_source_snapshots(self):
        for snapshots in ([], [{"source_name": "kbo-official"}]):
            with self.subTest(snapshots=snapshots):
                payload = minimal_nonfinal_postgame_payload()
                payload["source_snapshots"] = snapshots
                with self.assertRaisesRegex(
                    ValidationError, "non-final postgame requires hashed source snapshots"
                ):
                    PostgameArtifact.model_validate(payload)

    def test_re24_requires_exactly_two_metrics_and_consistent_reason(self):
        cases = (
            ((), [], "RE24 cannot be empty"),
            ([{"team_id": "KT", "value": 1.0}], [], "RE24 requires exactly two team metrics"),
            ([{"team_id": "KT", "value": 1.0}], ["re24_incomplete"], "RE24 requires exactly two team metrics"),
            ([{"team_id": "KT", "value": 1.0}, {"team_id": "LG", "value": 1.0}], ["re24_incomplete"], "RE24 completeness reason must match"),
        )
        for re24, reasons, message in cases:
            with self.subTest(re24=re24, reasons=reasons):
                payload = minimal_postgame_payload()
                payload["re24"] = re24
                payload["exclusion_reasons"] = reasons
                with self.assertRaisesRegex(ValidationError, message):
                    PostgameArtifact.model_validate(payload)

    def test_final_pitcher_stat_lines_are_structurally_coherent(self):
        cases = (
            ("extra-base hits", {"hits": 2, "doubles": 1, "triples": 1, "home_runs": 1}),
            ("home runs", {"hits": 0, "doubles": 0, "triples": 0, "home_runs": 1}),
            ("batters faced", {"batters_faced": 7, "hits": 5, "walks": 2, "hit_by_pitch": 1}),
            (
                "strikeouts",
                {
                    "outs": 6,
                    "batters_faced": 6,
                    "strikeouts": 7,
                    "walks": 0,
                    "hit_by_pitch": 0,
                },
            ),
        )
        for error, updates in cases:
            with self.subTest(error=error):
                payload = minimal_postgame_payload()
                payload["starter_lines"][0].update(updates)
                with self.assertRaisesRegex(ValidationError, error):
                    PostgameArtifact.model_validate(payload)

    def test_starter_outs_cannot_exceed_batters_faced(self):
        payload = minimal_postgame_payload()
        payload["starter_lines"][0]["outs"] = 25

        with self.assertRaisesRegex(
            ValidationError, "outs cannot exceed batters faced"
        ):
            PostgameArtifact.model_validate(payload)

    def test_pitcher_outs_and_entries_fit_represented_game_length(self):
        payload = minimal_postgame_payload()
        payload["inning_scores"] = payload["inning_scores"][:5]
        payload["final_score"] = deepcopy(payload["first_five_score"])
        payload["team_lines"][0]["runs"] = 2
        payload["team_lines"][1]["runs"] = 2
        payload["starter_lines"][0].update(outs=16, runs=2)
        payload["starter_lines"][1].update(outs=15, runs=2)
        payload["reliever_lines"] = []
        with self.assertRaisesRegex(ValidationError, "defensive outs"):
            PostgameArtifact.model_validate(payload)

        entry_cases = (
            ("after represented game", 0, 10),
            ("unplayed away defensive half", 1, 9),
        )
        for name, reliever_index, inning in entry_cases:
            with self.subTest(name=name):
                payload = minimal_postgame_payload()
                payload["reliever_lines"][reliever_index]["entry_inning"] = inning
                with self.assertRaisesRegex(
                    ValidationError, "entry inning.*represented defensive innings"
                ):
                    PostgameArtifact.model_validate(payload)

    def test_pitcher_charged_runs_must_equal_opponent_final_score(self):
        payload = minimal_postgame_payload()
        payload["reliever_lines"][0]["runs"] = 0

        with self.assertRaisesRegex(ValidationError, "charged pitcher runs"):
            PostgameArtifact.model_validate(payload)

    def test_valid_pitcher_lines_match_game_length_and_opponent_runs(self):
        artifact = PostgameArtifact.model_validate(minimal_postgame_payload())

        charged = {
            team_id: sum(
                line.runs
                for line in (*artifact.starter_lines, *artifact.reliever_lines)
                if line.team_id == team_id
            )
            for team_id in (artifact.home_team.team_id, artifact.away_team.team_id)
        }
        self.assertEqual(charged[artifact.home_team.team_id], artifact.final_score.away)
        self.assertEqual(charged[artifact.away_team.team_id], artifact.final_score.home)

    def test_final_team_stat_lines_are_structurally_coherent(self):
        cases = (
            ("home runs", {"home_runs": 4, "extra_base_hits": 3}),
            ("extra-base hits", {"extra_base_hits": 10, "hits": 9}),
        )
        for error, updates in cases:
            with self.subTest(error=error):
                payload = minimal_postgame_payload()
                payload["team_lines"][0].update(updates)
                with self.assertRaisesRegex(ValidationError, error):
                    PostgameArtifact.model_validate(payload)

    def test_duplicate_postgame_snapshot_revisions_and_reasons_are_rejected(self):
        payload = minimal_postgame_payload()
        duplicate = deepcopy(payload["source_snapshots"][0])
        duplicate["source_name"] = "mirror"
        payload["source_snapshots"].append(duplicate)
        with self.assertRaisesRegex(ValidationError, "source snapshot revisions"):
            PostgameArtifact.model_validate(payload)

        payload = minimal_nonfinal_postgame_payload()
        payload["exclusion_reasons"] = ["RAINOUT", "RAINOUT"]
        with self.assertRaisesRegex(ValidationError, "duplicate exclusion reasons"):
            PostgameArtifact.model_validate(payload)

    def test_nonfinal_requires_reasons_and_rejects_complete_evidence(self):
        payload = minimal_nonfinal_postgame_payload()
        artifact = PostgameArtifact.model_validate(payload)
        self.assertEqual(artifact.exclusion_reasons, ("RAINOUT",))

        without_reason = deepcopy(payload)
        without_reason["exclusion_reasons"] = []
        with self.assertRaisesRegex(
            ValidationError, "non-final postgame requires exclusion reasons"
        ):
            PostgameArtifact.model_validate(without_reason)

    def test_nonfinal_rejects_every_completed_evidence_family(self):
        final_payload = minimal_postgame_payload()
        evidence_cases = (
            ("completed time", "completed_at", final_payload["completed_at"]),
            ("final score", "final_score", final_payload["final_score"]),
            (
                "first-five score",
                "first_five_score",
                final_payload["first_five_score"],
            ),
            ("inning lines", "inning_scores", final_payload["inning_scores"]),
            ("starter lines", "starter_lines", final_payload["starter_lines"]),
            (
                "reliever lines",
                "reliever_lines",
                final_payload["reliever_lines"],
            ),
            ("team lines", "team_lines", final_payload["team_lines"]),
            ("BaseRuns", "base_runs", final_payload["base_runs"]),
            ("RE24", "re24", final_payload["re24"]),
        )

        for name, field, evidence in evidence_cases:
            with self.subTest(name=name):
                payload = minimal_nonfinal_postgame_payload()
                payload[field] = deepcopy(evidence)
                with self.assertRaisesRegex(
                    ValidationError,
                    "non-final postgame cannot contain completed-game evidence",
                ):
                    PostgameArtifact.model_validate(payload)

    def test_score_innings_and_team_runs_must_cohere(self):
        payload = minimal_postgame_payload()
        payload["inning_scores"][-1].update(home=1, away=2)
        payload["final_score"] = {"home": 5, "away": 4}
        payload["team_lines"][0]["runs"] = 5
        payload["team_lines"][1]["runs"] = 4
        payload["inning_scores"][5]["away"] = 1
        with self.assertRaisesRegex(
            ValidationError, "inning scores must equal the final score"
        ):
            PostgameArtifact.model_validate(payload)

        payload = minimal_postgame_payload()
        payload["first_five_score"]["home"] = 3
        with self.assertRaisesRegex(
            ValidationError, "inning scores must equal the first-five score"
        ):
            PostgameArtifact.model_validate(payload)

        payload = minimal_postgame_payload()
        payload["team_lines"][0]["runs"] = 5
        with self.assertRaisesRegex(
            ValidationError, "team-line runs must equal the final score"
        ):
            PostgameArtifact.model_validate(payload)

        payload = minimal_postgame_payload()
        del payload["inning_scores"][6]
        with self.assertRaisesRegex(ValidationError, "contiguous"):
            PostgameArtifact.model_validate(payload)

    def test_final_rejects_missing_home_runs_outside_unplayed_last_half(self):
        cases = (
            ("first inning", 0, "complete inning runs"),
            ("middle inning", 6, "missing home runs"),
        )

        for name, inning_index, error in cases:
            with self.subTest(name=name):
                payload = minimal_postgame_payload()
                payload["inning_scores"][inning_index]["home"] = None
                with self.assertRaisesRegex(ValidationError, error):
                    PostgameArtifact.model_validate(payload)

        payload = minimal_postgame_payload()
        del payload["inning_scores"][-1]
        payload["inning_scores"][-1]["home"] = None
        payload["final_score"] = {"home": 3, "away": 2}
        payload["team_lines"][0]["runs"] = 3
        payload["team_lines"][1]["runs"] = 2
        with self.assertRaisesRegex(ValidationError, "unplayed home half"):
            PostgameArtifact.model_validate(payload)

        payload = minimal_postgame_payload()
        payload["inning_scores"][7]["home"] = 0
        payload["final_score"] = {"home": 3, "away": 3}
        payload["team_lines"][0]["runs"] = 3
        with self.assertRaisesRegex(ValidationError, "unplayed home half"):
            PostgameArtifact.model_validate(payload)

    def test_final_requires_away_runs_in_every_inning(self):
        payload = minimal_postgame_payload()
        payload["inning_scores"][6]["away"] = None

        with self.assertRaisesRegex(ValidationError, "inning_scores.6.away"):
            PostgameArtifact.model_validate(payload)

    def test_final_accepts_valid_unplayed_home_half_and_walk_off(self):
        unplayed_home_half = PostgameArtifact.model_validate(
            minimal_postgame_payload()
        )
        self.assertIsNone(unplayed_home_half.inning_scores[-1].home)

        payload = minimal_postgame_payload()
        payload["inning_scores"][-1].update(home=1, away=2)
        payload["final_score"] = {"home": 5, "away": 4}
        payload["team_lines"][0]["runs"] = 5
        payload["team_lines"][1]["runs"] = 4
        payload["reliever_lines"][0]["runs"] = 2
        payload["reliever_lines"][1].update(runs=3, outs=10)

        walk_off = PostgameArtifact.model_validate(payload)

        self.assertEqual(walk_off.inning_scores[-1].home, 1)

    def test_line_counts_innings_and_team_identity_are_validated(self):
        mutations = (
            ("negative count", ("starter_lines", 0, "hits"), -1),
            ("bad inning", ("inning_scores", 0, "inning"), 0),
            ("unknown team", ("reliever_lines", 0, "team_id"), "UNKNOWN"),
            ("duplicate starter", ("starter_lines", 1, "player_id"), "KT-SP-01"),
        )

        for name, path, value in mutations:
            with self.subTest(name=name):
                payload = minimal_postgame_payload()
                target = payload
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.assertRaises(ValidationError):
                    PostgameArtifact.model_validate(payload)

    def test_pitcher_identity_cannot_appear_for_both_teams(self):
        payload = minimal_postgame_payload()
        payload["reliever_lines"][1]["player_id"] = payload["reliever_lines"][0][
            "player_id"
        ]
        with self.assertRaisesRegex(ValidationError, "both teams"):
            PostgameArtifact.model_validate(payload)

        payload = minimal_postgame_payload()
        payload["reliever_lines"][0]["player_id"] = payload["starter_lines"][1][
            "player_id"
        ]
        with self.assertRaisesRegex(ValidationError, "both teams"):
            PostgameArtifact.model_validate(payload)

    def test_duplicate_reliever_identity_is_rejected(self):
        payload = minimal_postgame_payload()
        payload["reliever_lines"].append(deepcopy(payload["reliever_lines"][0]))
        with self.assertRaisesRegex(ValidationError, "duplicate reliever"):
            PostgameArtifact.model_validate(payload)

    def test_starter_identity_cannot_be_reused_as_reliever(self):
        payload = minimal_postgame_payload()
        payload["reliever_lines"][0]["player_id"] = payload["starter_lines"][0][
            "player_id"
        ]
        with self.assertRaisesRegex(ValidationError, "starter and reliever"):
            PostgameArtifact.model_validate(payload)

    def test_postgame_requires_reference_revision_and_kst_completion(self):
        payload = minimal_postgame_payload()
        del payload["reference_stats_revision"]
        with self.assertRaisesRegex(ValidationError, "reference_stats_revision"):
            PostgameArtifact.model_validate(payload)

        payload = minimal_postgame_payload()
        payload["completed_at"] = datetime(2026, 7, 14, 13, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValidationError, "KST"):
            PostgameArtifact.model_validate(payload)


class AuditArtifactTest(unittest.TestCase):
    def test_valid_audit_round_trip_keeps_market_result_separate(self):
        artifact = AuditArtifact.model_validate(minimal_audit_payload())

        restored = AuditArtifact.model_validate_json(artifact.model_dump_json())

        self.assertEqual(restored, artifact)
        self.assertEqual(artifact.reference_stats_revision, HASH_D)
        self.assertEqual(artifact.script_grade, ScriptGrade.A)
        self.assertEqual(artifact.market_results[0].result, "LOSS")

    def test_component_scores_use_only_rubric_anchors(self):
        for score in (25.0, 49.99, 75.0):
            with self.subTest(score=score):
                payload = minimal_audit_payload()
                payload["component_scores"][0]["score"] = score
                with self.assertRaisesRegex(
                    ValidationError, "component score must be 0, 50, or 100"
                ):
                    AuditArtifact.model_validate(payload)

    def test_audit_score_is_coherent_with_weighted_components(self):
        score_mismatch = minimal_audit_payload()
        score_mismatch["script_score"] = 78.0
        with self.assertRaisesRegex(
            ValidationError, "script score.*weighted component scores"
        ):
            AuditArtifact.model_validate(score_mismatch)

    def test_audit_grade_is_coherent_with_score_and_evidence(self):
        below_c_boundary = minimal_audit_payload()
        for component in below_c_boundary["component_scores"]:
            component.update(score=0.0, weight=0)
        below_c_boundary["component_scores"][0]["weight"] = 56
        below_c_boundary["component_scores"][1].update(score=100.0, weight=44)
        below_c_boundary.update(script_score=44.0, script_grade="B")
        below_c_boundary["evidence"].update(
            scorable_component_count=6,
            scorable_original_weight=100,
            score_meets_a_threshold=False,
            a_eligible=False,
            a_ineligibility_reasons=["script_score_below_75"],
        )
        with self.assertRaisesRegex(
            ValidationError, "script grade does not match score and evidence"
        ):
            AuditArtifact.model_validate(below_c_boundary)

    def test_high_score_b_with_explicit_inversion_remains_valid(self):
        payload = minimal_audit_payload()
        payload["script_grade"] = "B"
        payload["secondary_tags"].append("primary_source_inversion")
        payload["evidence"].update(
            primary_source_inverted=True,
            a_eligible=False,
            a_ineligibility_reasons=["primary_source_inversion"],
        )

        artifact = AuditArtifact.model_validate(payload)

        self.assertEqual(artifact.script_score, 77.5)
        self.assertEqual(artifact.script_grade, ScriptGrade.B)

    def test_projected_survivor_inversion_is_an_explicit_a_grade_gate(self):
        payload = minimal_audit_payload()
        payload["script_grade"] = "B"
        payload["evidence"].update(
            projected_survivor_inverted=True,
            a_eligible=False,
            a_ineligibility_reasons=["projected_survivor_inversion"],
        )

        artifact = AuditArtifact.model_validate(payload)

        self.assertTrue(artifact.evidence.projected_survivor_inverted)
        self.assertEqual(artifact.script_grade, ScriptGrade.B)

    def test_excluded_audit_requires_reason_codes(self):
        payload = excluded_audit_payload()

        with self.assertRaisesRegex(
            ValidationError, "EXCLUDED audit requires exclusion reasons"
        ):
            AuditArtifact.model_validate(payload)

    def test_excluded_audit_requires_zero_score_and_no_primary_cause(self):
        for field, value in (
            ("script_score", 1),
            ("primary_cause", "starter"),
        ):
            with self.subTest(field=field):
                payload = excluded_audit_payload("INCOMPLETE_DATA")
                payload[field] = value
                with self.assertRaisesRegex(
                    ValidationError, "EXCLUDED audit requires.*primary cause.*score"
                ):
                    AuditArtifact.model_validate(payload)

    def test_nonexcluded_audit_requires_cause_and_forbids_exclusions(self):
        for primary_cause, exclusion_reasons in (
            (None, []),
            ("starter", ["INCOMPLETE_DATA"]),
        ):
            with self.subTest(
                primary_cause=primary_cause, exclusion_reasons=exclusion_reasons
            ):
                payload = minimal_audit_payload()
                payload["primary_cause"] = primary_cause
                payload["exclusion_reasons"] = exclusion_reasons
                with self.assertRaisesRegex(ValidationError, "non-excluded audit"):
                    AuditArtifact.model_validate(payload)

    def test_duplicate_component_names_are_rejected(self):
        payload = minimal_audit_payload()
        payload["component_scores"][-1] = deepcopy(payload["component_scores"][0])

        with self.assertRaisesRegex(ValidationError, "duplicate component names"):
            AuditArtifact.model_validate(payload)

    def test_audit_requires_all_six_rubric_components(self):
        cases = (
            ("empty", []),
            ("missing one", minimal_audit_payload()["component_scores"][:-1]),
        )
        for name, components in cases:
            with self.subTest(name=name):
                payload = minimal_audit_payload()
                payload["component_scores"] = deepcopy(components)
                with self.assertRaisesRegex(
                    ValidationError, "all six rubric components"
                ):
                    AuditArtifact.model_validate(payload)

    def test_duplicate_audit_ids_tags_and_reasons_are_rejected(self):
        payload = minimal_audit_payload()
        payload["market_results"].append(deepcopy(payload["market_results"][0]))
        with self.assertRaisesRegex(ValidationError, "duplicate market IDs"):
            AuditArtifact.model_validate(payload)

        payload = minimal_audit_payload()
        payload["secondary_tags"] = ["LOW_TRAFFIC", "LOW_TRAFFIC"]
        with self.assertRaisesRegex(ValidationError, "duplicate secondary tags"):
            AuditArtifact.model_validate(payload)

        payload = excluded_audit_payload("INCOMPLETE_DATA", "INCOMPLETE_DATA")
        with self.assertRaisesRegex(ValidationError, "duplicate exclusion reasons"):
            AuditArtifact.model_validate(payload)

    def test_audit_revisions_are_required_hashes(self):
        for field in (
            "pregame_revision",
            "postgame_revision",
            "reference_stats_revision",
        ):
            with self.subTest(field=field):
                payload = minimal_audit_payload()
                payload[field] = "latest"
                with self.assertRaises(ValidationError):
                    AuditArtifact.model_validate(payload)


class FittedArtifactTest(unittest.TestCase):
    def test_valid_fitted_round_trip_preserves_frozen_provenance(self):
        artifact = FittedArtifact.model_validate(minimal_fitted_payload())

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            restored = FittedArtifact.model_validate_json(artifact.model_dump_json())

        self.assertEqual(caught, [])
        self.assertEqual(restored, artifact)
        self.assertEqual(artifact.reference_stats_revision, HASH_D)
        with self.assertRaises(TypeError):
            artifact.parameters["starter"]["coefficients"][0] = 0.0

    def test_fitted_parameters_reject_market_prices_at_any_depth(self):
        for key in (
            "odds",
            "PAYOUT",
            "decimal_price",
            "marketPrice",
            "moneyline_price",
            "lineMovement",
            "marketThresholds",
        ):
            with self.subTest(key=key):
                payload = minimal_fitted_payload()
                payload["parameters"]["starter"][key] = 1.55
                with self.assertRaisesRegex(ValidationError, "market"):
                    FittedArtifact.model_validate(payload)

    def test_fitted_baseball_price_and_movement_parameters_are_allowed(self):
        payload = minimal_fitted_payload()
        payload["parameters"] = legitimate_baseball_json()
        payload["metrics"] = legitimate_baseball_json()

        artifact = FittedArtifact.model_validate(payload)

        self.assertEqual(
            artifact.parameters["physics"]["pitch_movement"]["horizontal"], 11.2
        )
        self.assertEqual(artifact.metrics["statistics"]["odds_ratio"], 1.08)

    def test_explicit_market_contexts_are_rejected_from_parameters_and_metrics(self):
        for field in ("parameters", "metrics"):
            market_cases = (
                *explicit_market_payloads(),
                *split_market_payloads(),
                *market_product_payloads(),
            )
            for name, market_json in market_cases:
                with self.subTest(field=field, name=name):
                    payload = minimal_fitted_payload()
                    payload[field] = market_json
                    with self.assertRaisesRegex(ValidationError, "market"):
                        FittedArtifact.model_validate(payload)

    def test_ambiguous_market_prefix_boundaries_in_fitted_json(self):
        for field in ("parameters", "metrics"):
            for name, baseball_json in (
                ambiguous_market_prefix_baseball_payloads()
            ):
                with self.subTest(field=field, kind="baseball", name=name):
                    payload = minimal_fitted_payload()
                    payload[field] = baseball_json
                    FittedArtifact.model_validate(payload)

            for name, market_json in ambiguous_market_compound_payloads():
                with self.subTest(field=field, kind="market", name=name):
                    payload = minimal_fitted_payload()
                    payload[field] = market_json
                    with self.assertRaisesRegex(ValidationError, "market"):
                        FittedArtifact.model_validate(payload)

    def test_split_market_paths_are_rejected_from_fitted_parameters(self):
        for name, parameters in split_market_payloads():
            with self.subTest(name=name):
                payload = minimal_fitted_payload()
                payload["parameters"] = parameters
                with self.assertRaisesRegex(ValidationError, "market"):
                    FittedArtifact.model_validate(payload)

    def test_market_product_thresholds_are_rejected_from_fitted_parameters(self):
        for name, parameters in market_product_payloads():
            with self.subTest(name=name):
                payload = minimal_fitted_payload()
                payload["parameters"] = parameters
                with self.assertRaisesRegex(ValidationError, "market"):
                    FittedArtifact.model_validate(payload)

    def test_fitted_times_require_kst_and_ordered_training_bounds(self):
        payload = minimal_fitted_payload()
        payload["fitted_at"] = datetime(2026, 7, 14, 6, 45, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValidationError, "KST"):
            FittedArtifact.model_validate(payload)

        payload = minimal_fitted_payload()
        payload["training_started_at"] = payload["training_ended_at"] + timedelta(
            seconds=1
        )
        with self.assertRaisesRegex(ValidationError, "training bounds"):
            FittedArtifact.model_validate(payload)

    def test_fitted_provenance_requires_complete_chronological_order(self):
        cases = (
            (
                "training must precede fit",
                "training_ended_at",
                minimal_fitted_payload()["fitted_at"],
            ),
            (
                "fit must not follow generation",
                "fitted_at",
                minimal_fitted_payload()["generated_at"] + timedelta(seconds=1),
            ),
        )
        for error, field, value in cases:
            with self.subTest(field=field):
                payload = minimal_fitted_payload()
                payload[field] = value
                with self.assertRaisesRegex(ValidationError, error):
                    FittedArtifact.model_validate(payload)

        payload = minimal_fitted_payload()
        payload["fitted_at"] = payload["generated_at"]
        artifact = FittedArtifact.model_validate(payload)
        self.assertEqual(artifact.fitted_at, artifact.generated_at)

    def test_fitted_training_and_source_hashes_must_be_unique(self):
        payload = minimal_fitted_payload()
        payload["source_hashes"] = [HASH_A, HASH_A]
        with self.assertRaisesRegex(ValidationError, "duplicate source hashes"):
            FittedArtifact.model_validate(payload)

        payload = minimal_fitted_payload()
        payload["source_hashes"] = [HASH_A, payload["training_data_hash"]]
        with self.assertRaisesRegex(ValidationError, "training/source hashes"):
            FittedArtifact.model_validate(payload)


if __name__ == "__main__":
    unittest.main()
