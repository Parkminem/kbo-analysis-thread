from copy import deepcopy
import unittest

from analysis_tools.model_v2.handoff_residual import (
    HandoffEvidenceError,
    compile_handoff_evidence,
)


FIRST_PITCH = "2026-07-21T18:30:00+09:00"


def starter(expected_outs=14.5):
    return {
        "team_id": "HOME",
        "expected_outs": expected_outs,
        "scheduled_first_pitch": FIRST_PITCH,
    }


def reliever(
    player_id,
    *,
    role="trusted_bridge",
    tier="B",
    quality=0.7,
    availability=0.8,
    entry=5.2,
    recent=None,
    season_inherited=20,
    season_scored=5,
    observed=True,
):
    if recent is None:
        recent = [
            {
                "days_ago": 1,
                "pitches": 18,
                "entered_with_runners": 2 if observed else None,
                "inherited_runners_scored": 1 if observed else None,
            }
        ]
    return {
        "player_id": player_id,
        "role": role,
        "tier": tier,
        "component_quality": quality,
        "availability_probability": availability,
        "average_entry_inning": entry,
        "recent_appearances": recent,
        "season_inherited_runners": season_inherited if observed else None,
        "season_inherited_runners_scored": season_scored if observed else None,
        "inherited_runner_fields_observed": observed,
    }


def source(*relievers):
    return {
        "schema_version": "bullpen-handoff-source.v1",
        "team_id": "HOME",
        "as_of": "2026-07-21T08:00:00+09:00",
        "relievers": list(relievers),
    }


def priors():
    return {
        "tier_appearance_probability": {
            inning: {"A": 0.1, "B": 0.7, "C": 0.15, "D": 0.05}
            for inning in range(5, 10)
        },
        "league_inherited_runner_score_rate": 0.3,
        "inherited_runner_prior_strength": 10.0,
        "prior_candidate_availability": 0.65,
        "prior_candidate_quality": 0.5,
    }


class HandoffSourceSchemaTest(unittest.TestCase):
    def test_accepts_exact_schema_and_rejects_unknown_fields(self):
        result = compile_handoff_evidence(
            starter(), source(reliever("rp-a"), reliever("rp-b")), priors()
        )
        self.assertEqual(result["evidence"]["eligible_bridge_relief_count"], 2)

        invalid = source(reliever("rp-a"), reliever("rp-b"))
        invalid["relievers"][0]["unexpected"] = True
        with self.assertRaisesRegex(HandoffEvidenceError, "unknown.*unexpected"):
            compile_handoff_evidence(starter(), invalid, priors())

    def test_validates_finite_ranges_and_count_coherence(self):
        cases = []
        bad_quality = reliever("rp-a")
        bad_quality["component_quality"] = float("nan")
        cases.append(bad_quality)
        bad_entry = reliever("rp-a")
        bad_entry["average_entry_inning"] = 9.1
        cases.append(bad_entry)
        bad_counts = reliever("rp-a")
        bad_counts["recent_appearances"][0]["inherited_runners_scored"] = 3
        cases.append(bad_counts)
        for invalid in cases:
            with self.subTest(invalid=invalid):
                with self.assertRaises(HandoffEvidenceError):
                    compile_handoff_evidence(starter(), source(invalid), priors())

    def test_only_an_absent_schema_key_uses_historical_fallback(self):
        historical = source(reliever("rp-a"))
        historical.pop("schema_version")
        self.assertEqual(
            compile_handoff_evidence(starter(), historical, priors())["status"],
            "prior_only",
        )

        for invalid_schema in (None, "bullpen-handoff-source.v2"):
            explicit = deepcopy(historical)
            explicit["schema_version"] = invalid_schema
            with self.subTest(schema_version=invalid_schema):
                with self.assertRaisesRegex(HandoffEvidenceError, "schema_version"):
                    compile_handoff_evidence(starter(), explicit, priors())

        unknown = source(reliever("rp-a"))
        unknown["unexpected"] = True
        with self.assertRaisesRegex(HandoffEvidenceError, "unknown.*unexpected"):
            compile_handoff_evidence(starter(), unknown, priors())

    def test_historical_fallback_requires_minimum_legacy_structure(self):
        valid = source(reliever("rp-a"))
        valid.pop("schema_version")
        without_team_starter = starter()
        without_team_starter.pop("team_id")
        self.assertEqual(
            compile_handoff_evidence(without_team_starter, valid, priors())["status"],
            "prior_only",
        )

        compatible = (
            {
                "team_id": "HOME",
                "relievers": [
                    {
                        "player_id": "rp-role-alias",
                        "role": "closer_setup",
                        "historical_metadata": "preserved",
                    }
                ],
                "historical_metadata": {"provider": "legacy"},
            },
            {
                "team_id": "HOME",
                "relievers": [{"player_id": "rp-tier", "role_tier": "a"}],
            },
            {
                "team_id": "HOME",
                "relievers": [
                    {"player_id": "rp-legacy-tier", "role_tier": "core"}
                ],
            },
        )
        for historical in compatible:
            with self.subTest(historical=historical):
                self.assertEqual(
                    compile_handoff_evidence(starter(), historical, priors())["status"],
                    "prior_only",
                )

        for damaged in (
            {"unexpected": 1},
            {"team_id": "", "relievers": [{"player_id": "rp-a", "role": "middle"}]},
            {"team_id": "HOME", "relievers": []},
            {"team_id": "HOME", "relievers": "not-a-sequence"},
            {"team_id": "HOME", "relievers": ["not-a-row"]},
            {"team_id": "HOME", "relievers": [{}]},
            {"team_id": "HOME", "relievers": [{"player_id": ""}]},
            {
                "team_id": "HOME",
                "relievers": [{"player_id": "rp-a", "role": "unknown-role"}],
            },
            {
                "team_id": "HOME",
                "relievers": [{"player_id": "rp-a", "role_tier": "E"}],
            },
            {
                "team_id": "HOME",
                "relievers": [
                    {"player_id": "rp-a", "role": "middle"},
                    {"player_id": "rp-a", "role_tier": "core"},
                ],
            },
        ):
            with self.subTest(damaged=damaged):
                with self.assertRaises(HandoffEvidenceError):
                    compile_handoff_evidence(starter(), damaged, priors())

    def test_huge_integer_uses_handoff_domain_error(self):
        for invalid in (True, float("inf"), 10**10000):
            invalid_starter = starter()
            invalid_starter["expected_outs"] = invalid
            with self.subTest(invalid_type=type(invalid).__name__):
                with self.assertRaises(HandoffEvidenceError):
                    compile_handoff_evidence(invalid_starter, {}, priors())

    def test_source_backed_counts_have_a_conservative_upper_bound(self):
        above_limit = 1_000_001

        at_limit = reliever(
            "rp-limit",
            recent=[
                {
                    "days_ago": 1,
                    "pitches": 1_000_000,
                    "entered_with_runners": 1_000_000,
                    "inherited_runners_scored": 0,
                }
            ],
            season_inherited=1_000_000,
            season_scored=0,
        )
        bounded = compile_handoff_evidence(
            starter(), source(at_limit), priors()
        )
        self.assertEqual(
            bounded["evidence"]["candidate_pair"][0][
                "workload_pitches_previous_3_days"
            ],
            1_000_000,
        )

        def days_ago(row):
            row["recent_appearances"][0]["days_ago"] = above_limit

        def pitches(row):
            row["recent_appearances"][0]["pitches"] = 10**10000

        def recent_inherited(row):
            row["recent_appearances"][0]["entered_with_runners"] = above_limit
            row["season_inherited_runners"] = above_limit

        def recent_scored(row):
            row["recent_appearances"][0]["entered_with_runners"] = above_limit
            row["recent_appearances"][0]["inherited_runners_scored"] = above_limit
            row["season_inherited_runners"] = above_limit
            row["season_inherited_runners_scored"] = above_limit

        def season_inherited(row):
            row["season_inherited_runners"] = above_limit

        def season_scored(row):
            row["season_inherited_runners"] = above_limit
            row["season_inherited_runners_scored"] = above_limit

        for label, mutate in (
            ("days_ago", days_ago),
            ("pitches", pitches),
            ("recent_inherited", recent_inherited),
            ("recent_scored", recent_scored),
            ("season_inherited", season_inherited),
            ("season_scored", season_scored),
        ):
            invalid = reliever("rp-a")
            mutate(invalid)
            with self.subTest(field=label):
                with self.assertRaises(HandoffEvidenceError):
                    compile_handoff_evidence(starter(), source(invalid), priors())

    def test_source_backed_role_and_tier_must_be_consistent(self):
        valid_roles = {
            "closer": "A",
            "fireman": "A",
            "high_leverage": "A",
            "primary_setup": "A",
            "setup": "A",
            "trusted_bridge": "B",
            "middle": "C",
            "long": "C",
            "bulk": "C",
            "conditional": "C",
            "mop_up": "D",
            "low_leverage": "D",
        }
        for role, tier in valid_roles.items():
            with self.subTest(role=role, tier=tier):
                result = compile_handoff_evidence(
                    starter(), source(reliever("rp-a", role=role, tier=tier)), priors()
                )
                self.assertEqual(result["status"], "source_backed")

        for role, tier in (
            ("closer", "D"),
            ("middle", "B"),
            ("trusted_bridge", "A"),
            ("mop_up", "C"),
        ):
            with self.subTest(role=role, tier=tier):
                with self.assertRaisesRegex(HandoffEvidenceError, "role.*tier"):
                    compile_handoff_evidence(
                        starter(),
                        source(reliever("rp-a", role=role, tier=tier)),
                        priors(),
                    )

    def test_non_string_unknown_keys_use_domain_error(self):
        invalid = source(reliever("rp-a"))
        invalid[7] = "unexpected"
        with self.assertRaisesRegex(HandoffEvidenceError, "unknown"):
            compile_handoff_evidence(starter(), invalid, priors())

    def test_missing_inherited_fields_remain_missing_and_use_nonzero_league_prior(self):
        missing = reliever("rp-a", observed=False)
        result = compile_handoff_evidence(starter(), source(missing), priors())
        evidence = result["evidence"]

        self.assertFalse(evidence["inherited_runner_fields_observed"])
        self.assertEqual(evidence["inherited_runner_sample"], 0)
        self.assertEqual(evidence["inherited_runner_rate"], 0.3)
        self.assertEqual(evidence["inherited_runner_prior_source"], "training_league")
        candidate = evidence["candidate_pair"][0]
        self.assertIsNone(candidate["season_inherited_runners"])
        self.assertIsNone(candidate["season_inherited_runners_scored"])
        self.assertIsNone(candidate["recent_entered_with_runners"])
        self.assertIsNone(candidate["recent_inherited_runners_scored"])

    def test_recent_form_shrinks_to_season_before_league_prior(self):
        hot = reliever(
            "rp-a",
            recent=[
                {
                    "days_ago": 2,
                    "pitches": 15,
                    "entered_with_runners": 4,
                    "inherited_runners_scored": 4,
                }
            ],
            season_inherited=20,
            season_scored=4,
        )
        result = compile_handoff_evidence(starter(), source(hot), priors())
        candidate = result["evidence"]["candidate_pair"][0]

        self.assertEqual(candidate["inherited_runner_prior_source"], "season_to_date")
        self.assertGreater(candidate["shrunk_inherited_runner_rate"], 0.2)
        self.assertLess(candidate["shrunk_inherited_runner_rate"], 1.0)


class HandoffTemporalWindowTest(unittest.TestCase):
    def test_windows_are_kst_calendar_days_before_first_pitch(self):
        appearances = [
            {
                "days_ago": day,
                "pitches": day,
                "entered_with_runners": 1,
                "inherited_runners_scored": 0,
            }
            for day in (1, 3, 4, 30, 31)
        ]
        result = compile_handoff_evidence(
            starter(), source(reliever("rp-a", recent=appearances)), priors()
        )
        candidate = result["evidence"]["candidate_pair"][0]

        self.assertEqual(candidate["workload_pitches_previous_3_days"], 4)
        self.assertEqual(candidate["inherited_runner_appearances_previous_30_days"], 4)
        self.assertEqual(
            result["evidence"]["workload_window"],
            {"start": "2026-07-18", "end": "2026-07-20", "as_of": FIRST_PITCH},
        )
        self.assertEqual(
            result["evidence"]["inherited_runner_window"],
            {"start": "2026-06-21", "end": "2026-07-20", "as_of": FIRST_PITCH},
        )

    def test_rejects_same_day_future_and_source_at_or_after_first_pitch(self):
        future_appearance = reliever(
            "rp-a",
            recent=[
                {
                    "days_ago": 0,
                    "pitches": 10,
                    "entered_with_runners": 1,
                    "inherited_runners_scored": 0,
                }
            ],
        )
        with self.assertRaisesRegex(HandoffEvidenceError, "days_ago"):
            compile_handoff_evidence(starter(), source(future_appearance), priors())

        for timestamp in (FIRST_PITCH, "2026-07-21T19:00:00+09:00"):
            invalid = source(reliever("rp-a"))
            invalid["as_of"] = timestamp
            with self.subTest(timestamp=timestamp):
                with self.assertRaisesRegex(HandoffEvidenceError, "before first pitch"):
                    compile_handoff_evidence(starter(), invalid, priors())

    def test_rejects_non_kst_or_future_first_pitch_evidence(self):
        invalid = source(reliever("rp-a"))
        invalid["as_of"] = "2026-07-20T14:00:00+00:00"
        with self.assertRaisesRegex(HandoffEvidenceError, "KST"):
            compile_handoff_evidence(starter(), invalid, priors())

    def test_rejects_same_date_appearance_as_source_but_accepts_game_day_snapshot(self):
        forged = source(reliever("rp-a"))
        forged["as_of"] = "2026-07-20T00:00:00+09:00"
        with self.assertRaisesRegex(HandoffEvidenceError, "appearance.*source as_of"):
            compile_handoff_evidence(starter(), forged, priors())

        same_game_day = source(reliever("rp-a"))
        same_game_day["as_of"] = "2026-07-21T08:00:00+09:00"
        result = compile_handoff_evidence(starter(), same_game_day, priors())
        self.assertEqual(result["status"], "source_backed")
        self.assertEqual(
            result["evidence"]["season_role_quality_as_of"],
            "2026-07-21T08:00:00+09:00",
        )


class HandoffInningAndRankingTest(unittest.TestCase):
    def test_discrete_handoff_boundaries(self):
        expected = {
            14.5: (4, 5, 0.5),
            15.0: (5, 6, 3.0),
            18.0: (6, 7, 3.0),
            27.0: (9, 9, 0.0),
        }
        for outs, values in expected.items():
            with self.subTest(outs=outs):
                evidence = compile_handoff_evidence(
                    starter(outs), source(reliever("rp-a")), priors()
                )["evidence"]
                self.assertEqual(evidence["completed_innings"], values[0])
                self.assertEqual(evidence["projected_handoff_inning"], values[1])
                self.assertEqual(evidence["expected_outs_remaining"], values[2])

    def test_source_backed_team_lineage_must_match(self):
        matching = compile_handoff_evidence(
            starter(), source(reliever("rp-a")), priors()
        )
        self.assertEqual(matching["evidence"]["team_id"], "HOME")

        mismatched = starter()
        mismatched["team_id"] = "AWAY"
        with self.assertRaisesRegex(HandoffEvidenceError, "team_id.*match"):
            compile_handoff_evidence(
                mismatched, source(reliever("rp-a")), priors()
            )

        missing = starter()
        missing.pop("team_id")
        with self.assertRaisesRegex(HandoffEvidenceError, "team_id"):
            compile_handoff_evidence(missing, source(reliever("rp-a")), priors())

    def test_full_game_completion_has_no_remaining_handoff_outs_or_activation(self):
        cluster = compile_handoff_evidence(
            starter(27.0), source(reliever("rp-a")), priors()
        )
        self.assertEqual(cluster["evidence"]["expected_outs_remaining"], 0.0)
        for field in (
            "residual_mean_delta_runs",
            "residual_sigma_delta",
            "residual_upper_tail_probability",
            "residual_cluster_increment_runs",
        ):
            self.assertEqual(cluster[field], 0.0)

    def test_early_handoff_uses_inning_five_mixture(self):
        evidence = compile_handoff_evidence(
            starter(9.0), source(reliever("rp-a")), priors()
        )["evidence"]
        self.assertEqual(evidence["projected_handoff_inning"], 4)
        self.assertEqual(evidence["tier_mixture_inning"], 5)
        self.assertTrue(evidence["early_entry"])

    def test_candidate_ranking_uses_declared_lexicographic_order(self):
        custom_priors = priors()
        custom_priors["tier_appearance_probability"][5] = {
            "A": 0.1,
            "B": 0.8,
            "C": 0.8,
            "D": 0.05,
        }
        arms = [
            reliever(
                "tier-low",
                role="closer",
                tier="A",
                entry=5.0,
                quality=1.0,
                availability=1.0,
            ),
            reliever("far", tier="B", entry=7.0, quality=1.0, availability=1.0),
            reliever(
                "z-quality",
                role="middle",
                tier="C",
                entry=5.5,
                quality=0.7,
                availability=0.8,
            ),
            reliever(
                "a-quality",
                role="middle",
                tier="C",
                entry=5.5,
                quality=0.7,
                availability=0.8,
            ),
            reliever("best", tier="B", entry=5.1, quality=0.6, availability=0.7),
            reliever("unavailable", tier="B", entry=5.0, quality=1.0, availability=0.0),
        ]
        evidence = compile_handoff_evidence(
            starter(14.5), source(*arms), custom_priors
        )["evidence"]

        self.assertEqual(
            [row["player_id"] for row in evidence["candidate_pair"]],
            ["best", "a-quality"],
        )
        self.assertNotIn("unavailable", evidence["eligible_player_ids"])

    def test_fewer_than_two_candidates_use_prior_only_and_lower_confidence(self):
        one = compile_handoff_evidence(
            starter(), source(reliever("only")), priors()
        )
        two = compile_handoff_evidence(
            starter(), source(reliever("one"), reliever("two")), priors()
        )

        self.assertTrue(one["evidence"]["candidate_pair"][1]["prior_only"])
        self.assertLess(one["confidence"], two["confidence"])

    def test_partial_candidate_missingness_contributes_its_league_prior(self):
        custom_priors = priors()
        custom_priors["league_inherited_runner_score_rate"] = 0.8
        observed = reliever(
            "a-observed",
            quality=1.0,
            availability=1.0,
            recent=[
                {
                    "days_ago": 1,
                    "pitches": 10,
                    "entered_with_runners": 2,
                    "inherited_runners_scored": 0,
                }
            ],
            season_inherited=10,
            season_scored=0,
        )
        missing = reliever(
            "z-missing",
            quality=1.0,
            availability=1.0,
            observed=False,
        )
        evidence = compile_handoff_evidence(
            starter(), source(observed, missing), custom_priors
        )["evidence"]

        observed_rate = evidence["candidate_pair"][0][
            "shrunk_inherited_runner_rate"
        ]
        self.assertEqual(
            evidence["candidate_pair"][1]["shrunk_inherited_runner_rate"], 0.8
        )
        self.assertAlmostEqual(
            evidence["inherited_runner_rate"], (observed_rate + 0.8) / 2
        )

    def test_output_is_deterministic_for_source_order(self):
        a = reliever("a")
        b = reliever("b")
        first = compile_handoff_evidence(starter(), source(a, b), priors())
        second = compile_handoff_evidence(starter(), source(b, a), priors())
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
