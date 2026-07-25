import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone

from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.pregame_operations.visual import (
    assess_visual_readiness,
    build_visual_manifest,
    build_visual_work_queue,
)


OBSERVED_AT = "2026-07-24T16:00:00+09:00"
FIRST_PITCHES = {
    "G1": "2026-07-24T18:30:00+09:00",
    "G2": "2026-07-24T19:00:00+09:00",
}
PLAYER_GAME_IDS = {
    "P1": ("G1",),
    "P2": ("G2",),
    "P3": ("G2", "G1", "G2"),
}


def raw_profile(player_id="P1", *, observed_at=OBSERVED_AT):
    return {
        "player_id": player_id,
        "name": "Fixture Player",
        "season": 2026,
        "observed_at": observed_at,
        "stuffStats": [
            {"stuff": "fastball", "total": 12, "avg": 0.300},
            {"stuff": "slider", "total": 4, "avg": 0.250},
        ],
        "velocityAvg": [
            {"label": "~120", "abs": 1, "avg": 0.000},
            {"label": "120~135", "abs": 3, "avg": 0.333},
            {"label": "135~150", "abs": 10, "avg": 0.300},
            {"label": "150+", "abs": 2, "avg": 0.500},
        ],
    }


def weighted_profile(player_id="P1", *, observed_at=OBSERVED_AT):
    return {
        "player_id": player_id,
        "season": 2026,
        "observed_at": observed_at,
        "pitch_avg": 0.300,
        "velocity_avg": 0.280,
    }


def approved_exclusion(player_id="P1", *, game_ids=None):
    if game_ids is None:
        game_ids = PLAYER_GAME_IDS[player_id]
    return {
        "player_id": player_id,
        "reason": "approved_frozen_sample_exclusion",
        "game_ids": sorted(set(game_ids)),
    }


def build_manifest(players=None, *, exclusions=None):
    return build_visual_manifest(
        players=players or {},
        player_game_ids=PLAYER_GAME_IDS,
        game_first_pitches=FIRST_PITCHES,
        approved_exclusions=exclusions,
    )


def rehash_manifest(manifest):
    body = {key: value for key, value in manifest.items() if key != "manifest_hash"}
    manifest["manifest_hash"] = canonical_json_hash(body)


class VisualReadinessTest(unittest.TestCase):
    def test_weighted_only_player_is_not_raw_ready(self):
        manifest = build_manifest({"P1": weighted_profile()})

        self.assertEqual(manifest["players"]["P1"]["status"], "weighted_only")
        readiness = assess_visual_readiness(manifest, ("P1",))
        self.assertFalse(readiness.ready)
        self.assertEqual(readiness.weighted_only_ids, ("P1",))

    def test_valid_raw_profile_is_ready_and_hashes_full_source_document(self):
        profile = raw_profile()
        manifest = build_manifest({"P1": profile})

        row = manifest["players"]["P1"]
        self.assertEqual(row["status"], "raw_ready")
        self.assertEqual(row["content_hash"], canonical_json_hash(profile))
        self.assertRegex(row["content_hash"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(row["observed_at"], OBSERVED_AT)
        self.assertEqual(row["stuffStats"], profile["stuffStats"])
        self.assertEqual(row["velocityAvg"], profile["velocityAvg"])
        self.assertTrue(assess_visual_readiness(manifest, ("P1",)).ready)

    def test_source_documents_require_strict_recursive_json_shape(self):
        invalid_values = []

        colliding_keys = raw_profile()
        colliding_keys["metadata"] = {1: "numeric", "1": "string"}
        invalid_values.append(("string mapping keys", colliding_keys))

        tuple_value = raw_profile()
        tuple_value["metadata"] = ("not", "a", "JSON array")
        invalid_values.append(("JSON value", tuple_value))

        datetime_value = raw_profile()
        datetime_value["metadata"] = datetime(
            2026,
            7,
            24,
            tzinfo=timezone.utc,
        )
        invalid_values.append(("JSON value", datetime_value))

        nonfinite_value = raw_profile()
        nonfinite_value["metadata"] = {"score": float("inf")}
        invalid_values.append(("finite JSON number", nonfinite_value))

        for message, profile in invalid_values:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    build_manifest({"P1": profile})

    def test_readiness_rejects_non_json_shape_before_manifest_hashing(self):
        manifest = build_manifest({"P1": raw_profile()})
        manifest["players"]["P1"]["metadata"] = {
            1: "numeric",
            "1": "string",
        }
        rehash_manifest(manifest)

        with self.assertRaisesRegex(ValueError, "string mapping keys"):
            assess_visual_readiness(manifest, ("P1",))

    def test_source_observed_at_is_required_aware_and_never_overwritten(self):
        missing = raw_profile()
        del missing["observed_at"]
        naive = raw_profile(observed_at="2026-07-24T16:00:00")
        historical = raw_profile(observed_at="2026-07-23T16:00:00+09:00")

        for profile, message in (
            (missing, "observed_at"),
            (naive, "timezone-aware"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    build_manifest({"P1": profile})

        manifest = build_manifest({"P1": historical})
        self.assertEqual(
            manifest["players"]["P1"]["observed_at"],
            historical["observed_at"],
        )
        self.assertEqual(
            manifest["players"]["P1"]["content_hash"],
            canonical_json_hash(historical),
        )

    def test_source_must_precede_every_associated_game_first_pitch(self):
        with self.assertRaisesRegex(
            ValueError,
            "P3 observed_at must be strictly before first pitch for G1",
        ):
            build_visual_manifest(
                players={
                    "P3": raw_profile(
                        "P3",
                        observed_at="2026-07-24T18:45:00+09:00",
                    )
                },
                player_game_ids=PLAYER_GAME_IDS,
                game_first_pitches=FIRST_PITCHES,
            )

        naive_first_pitch = dict(FIRST_PITCHES, G1="2026-07-24T18:30:00")
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            build_visual_manifest(
                players={"P1": raw_profile()},
                player_game_ids=PLAYER_GAME_IDS,
                game_first_pitches=naive_first_pitch,
            )

    def test_season_cumulative_freshness_accepts_fifteen_calendar_days(self):
        manifest = build_manifest(
            {
                "P1": raw_profile(
                    observed_at="2026-07-09T00:00:00+09:00"
                )
            }
        )

        self.assertTrue(assess_visual_readiness(manifest, ("P1",)).ready)

    def test_season_cumulative_freshness_rejects_stale_and_future_rows(self):
        for message, observed_at in (
            ("stale", "2026-07-08T23:59:59+09:00"),
            ("strictly before first pitch", "2026-07-24T18:30:00+09:00"),
            ("strictly before first pitch", "2026-07-25T00:00:00+09:00"),
        ):
            with self.subTest(message=message, observed_at=observed_at):
                with self.assertRaisesRegex(ValueError, message):
                    build_manifest(
                        {"P1": raw_profile(observed_at=observed_at)}
                    )

    def test_profile_season_must_match_game_season(self):
        profile = raw_profile()
        profile["season"] = 2025

        with self.assertRaisesRegex(ValueError, "season.*2026"):
            build_manifest({"P1": profile})

    def test_legacy_seasonless_rows_are_preserved_but_require_refresh(self):
        profile = raw_profile()
        del profile["season"]

        manifest = build_manifest({"P1": profile})

        self.assertEqual(manifest["players"]["P1"]["status"], "missing")
        self.assertEqual(
            manifest["players"]["P1"]["stuffStats"],
            profile["stuffStats"],
        )
        readiness = assess_visual_readiness(manifest, ("P1",))
        self.assertFalse(readiness.ready)
        self.assertEqual(readiness.missing_ids, ("P1",))
        queue = build_visual_work_queue(
            mode="prepare",
            manifest=manifest,
            player_game_ids=PLAYER_GAME_IDS,
            expected_player_ids=("P1",),
        )
        self.assertEqual([row.player_id for row in queue], ["P1"])

    def test_raw_profile_rejects_invalid_averages_and_opportunities(self):
        invalid_profiles = []

        nonfinite = raw_profile()
        nonfinite["stuffStats"][0]["avg"] = float("nan")
        invalid_profiles.append(("finite", nonfinite))

        out_of_range = raw_profile()
        out_of_range["velocityAvg"][0]["avg"] = 1.001
        invalid_profiles.append(("between 0 and 1", out_of_range))

        negative = raw_profile()
        negative["stuffStats"][0]["total"] = -1
        invalid_profiles.append(("nonnegative integer", negative))

        boolean = raw_profile()
        boolean["velocityAvg"][0]["abs"] = True
        invalid_profiles.append(("nonnegative integer", boolean))

        for message, profile in invalid_profiles:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    build_manifest({"P1": profile})

    def test_raw_profile_rejects_identity_mismatch_and_duplicate_labels(self):
        mismatch = raw_profile("OTHER")
        duplicate_pitch = raw_profile()
        duplicate_pitch["stuffStats"][1]["stuff"] = "fastball"
        duplicate_velocity = raw_profile()
        duplicate_velocity["velocityAvg"][1]["label"] = "~120"

        for message, profile in (
            ("identity", mismatch),
            ("duplicate pitch label", duplicate_pitch),
            ("duplicate velocity band", duplicate_velocity),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    build_manifest({"P1": profile})

    def test_raw_profile_requires_every_velocity_band(self):
        profile = raw_profile()
        profile["velocityAvg"].pop()

        with self.assertRaisesRegex(ValueError, "required velocity bands"):
            build_manifest({"P1": profile})

    def test_readiness_rejects_tampered_manifest_hash(self):
        manifest = build_manifest({"P1": raw_profile()})
        manifest["players"]["P1"]["stuffStats"][0]["avg"] = 0.301

        with self.assertRaisesRegex(ValueError, "manifest hash mismatch"):
            assess_visual_readiness(manifest, ("P1",))

    def test_readiness_revalidates_content_hash_status_and_player_identity(self):
        cases = []

        bad_hash = build_manifest({"P1": raw_profile()})
        bad_hash["players"]["P1"]["content_hash"] = "sha256:" + "0" * 64
        cases.append(("content hash mismatch", bad_hash))

        bad_status = build_manifest({"P1": raw_profile()})
        bad_status["players"]["P1"]["status"] = "weighted_only"
        cases.append(("status mismatch", bad_status))

        bad_identity = build_manifest({"P1": raw_profile()})
        bad_identity["players"]["P1"]["player_id"] = "OTHER"
        cases.append(("identity mismatch", bad_identity))

        for message, manifest in cases:
            rehash_manifest(manifest)
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    assess_visual_readiness(manifest, ("P1",))

    def test_readiness_rejects_manifest_that_becomes_post_first_pitch(self):
        manifest = build_manifest({"P1": raw_profile()})
        manifest["game_first_pitches"]["G1"] = (
            "2026-07-24T15:59:00+09:00"
        )
        rehash_manifest(manifest)

        with self.assertRaisesRegex(ValueError, "strictly before first pitch"):
            assess_visual_readiness(manifest, ("P1",))

    def test_approved_exclusion_is_validated_and_is_not_raw_evidence(self):
        manifest = build_manifest(
            exclusions={"P1": approved_exclusion()}
        )

        self.assertNotIn("P1", manifest["players"])
        self.assertEqual(
            manifest["approved_exclusions"]["P1"],
            approved_exclusion(),
        )
        readiness = assess_visual_readiness(manifest, ("P1",))
        self.assertTrue(readiness.ready)
        self.assertEqual(readiness.raw_ready_ids, ())
        self.assertEqual(readiness.approved_exclusion_ids, ("P1",))

        queue = build_visual_work_queue(
            mode="prepare",
            manifest=manifest,
            player_game_ids=PLAYER_GAME_IDS,
            expected_player_ids=("P1",),
        )
        self.assertEqual(queue, ())

    def test_invalid_approved_exclusion_reason_is_rejected(self):
        exclusion = approved_exclusion()
        exclusion["reason"] = "operator_says_skip"
        with self.assertRaisesRegex(ValueError, "approved exclusion reason"):
            build_manifest(exclusions={"P1": exclusion})

    def test_approved_exclusion_schema_binds_identity_and_game_scope(self):
        unknown_field = approved_exclusion()
        unknown_field["ticket"] = "OPS-123"
        conflicting_identity = approved_exclusion()
        conflicting_identity["player_id"] = "P2"
        unsorted_scope = approved_exclusion("P3")
        unsorted_scope["game_ids"] = ["G2", "G1"]
        mismatched_scope = approved_exclusion()
        mismatched_scope["game_ids"] = ["G2"]

        for message, exclusions in (
            ("invalid fields", {"P1": unknown_field}),
            ("identity mismatch", {"P1": conflicting_identity}),
            ("sorted and unique", {"P3": unsorted_scope}),
            ("game relationship mismatch", {"P1": mismatched_scope}),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    build_manifest(exclusions=exclusions)

    def test_queue_rejects_exclusion_relationship_change_outside_target_scope(self):
        manifest = build_manifest(
            exclusions={"P1": approved_exclusion()}
        )

        with self.assertRaisesRegex(ValueError, "game relationship mismatch"):
            build_visual_work_queue(
                mode="final",
                manifest=manifest,
                player_game_ids={"P1": ("G2",), "P2": ("G2",)},
                final_player_ids=("P2",),
                added_player_ids=("P2",),
            )

    def test_final_mode_targets_only_added_players_without_starter_change(self):
        manifest = build_manifest({"P1": raw_profile()})

        queue = build_visual_work_queue(
            mode="final",
            manifest=manifest,
            player_game_ids=PLAYER_GAME_IDS,
            final_player_ids=("P1", "P2", "P3"),
            added_player_ids=("P2",),
            starter_changed=False,
        )

        self.assertEqual([row.player_id for row in queue], ["P2"])
        self.assertEqual(queue[0].game_ids, ("G2",))
        self.assertEqual(queue[0].source_kind, "visual_batter")
        self.assertEqual(queue[0].reason, "raw_profile_missing")
        self.assertEqual(queue[0].attempt, 0)
        with self.assertRaises(FrozenInstanceError):
            queue[0].attempt = 1

    def test_final_mode_rejects_inconsistent_delta_inputs(self):
        manifest = build_manifest()

        for message, kwargs in (
            (
                "exactly bool",
                {
                    "final_player_ids": ("P1",),
                    "starter_changed": 1,
                },
            ),
            (
                "subset",
                {
                    "final_player_ids": ("P1",),
                    "added_player_ids": ("P2",),
                },
            ),
            (
                "delta-only",
                {
                    "final_player_ids": ("P1",),
                    "expected_player_ids": ("P1",),
                },
            ),
            (
                "delta-only",
                {
                    "final_player_ids": ("P1",),
                    "candidate_player_ids": ("P1",),
                },
            ),
        ):
            with self.subTest(message=message, kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, message):
                    build_visual_work_queue(
                        mode="final",
                        manifest=manifest,
                        player_game_ids=PLAYER_GAME_IDS,
                        **kwargs,
                    )

    def test_final_starter_change_queues_all_uncached_final_players(self):
        manifest = build_manifest({"P2": raw_profile("P2")})

        queue = build_visual_work_queue(
            mode="final",
            manifest=manifest,
            player_game_ids=PLAYER_GAME_IDS,
            final_player_ids=("P3", "P1", "P2", "P2"),
            starter_changed=True,
        )

        self.assertEqual([row.player_id for row in queue], ["P1", "P3"])

    def test_prepare_queue_unions_candidates_and_player_game_ids(self):
        manifest = build_manifest({"P2": raw_profile("P2")})

        queue = build_visual_work_queue(
            mode="prepare",
            manifest=manifest,
            player_game_ids=PLAYER_GAME_IDS,
            expected_player_ids=("P2", "P1", "P1"),
            candidate_player_ids=("P3", "P2"),
        )

        self.assertEqual([row.player_id for row in queue], ["P1", "P3"])
        self.assertEqual(queue[0].game_ids, ("G1",))
        self.assertEqual(queue[1].game_ids, ("G1", "G2"))

    def test_queue_rejects_ready_evidence_bound_to_different_games(self):
        manifest = build_manifest({"P1": raw_profile()})

        with self.assertRaisesRegex(ValueError, "game relationship mismatch"):
            build_visual_work_queue(
                mode="final",
                manifest=manifest,
                player_game_ids={"P1": ("G2",)},
                final_player_ids=("P1",),
                added_player_ids=("P1",),
            )

    def test_queue_rejects_invalid_mode_and_unknown_game_relationship(self):
        manifest = build_manifest()
        with self.assertRaisesRegex(ValueError, "mode"):
            build_visual_work_queue(
                mode="automatic",
                manifest=manifest,
                player_game_ids=PLAYER_GAME_IDS,
            )

        with self.assertRaisesRegex(ValueError, "unknown game ID"):
            build_visual_work_queue(
                mode="prepare",
                manifest=manifest,
                player_game_ids={"P1": ("UNKNOWN",)},
                expected_player_ids=("P1",),
            )


if __name__ == "__main__":
    unittest.main()
