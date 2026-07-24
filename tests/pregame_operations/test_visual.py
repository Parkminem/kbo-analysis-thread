import re
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError

from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.pregame_operations.visual import (
    assess_visual_readiness,
    build_visual_manifest,
    build_visual_work_queue,
)


OBSERVED_AT = "2026-07-24T16:00:00+09:00"
FIRST_PITCH = "2026-07-24T18:30:00+09:00"


def raw_profile(player_id="P1"):
    return {
        "player_id": player_id,
        "name": "Fixture Player",
        "season": 2026,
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


class VisualReadinessTest(unittest.TestCase):
    def test_weighted_only_player_is_not_raw_ready(self):
        manifest = build_visual_manifest(
            players={"P1": {"pitch_avg": 0.300, "velocity_avg": 0.280}},
            observed_at=OBSERVED_AT,
        )

        self.assertEqual(manifest["players"]["P1"]["status"], "weighted_only")
        readiness = assess_visual_readiness(manifest, ("P1",))
        self.assertFalse(readiness.ready)
        self.assertEqual(readiness.weighted_only_ids, ("P1",))

    def test_valid_raw_profile_is_ready_and_hashes_the_full_source_document(self):
        profile = raw_profile()
        manifest = build_visual_manifest(
            players={"P1": profile},
            observed_at=OBSERVED_AT,
            first_pitch=FIRST_PITCH,
        )

        row = manifest["players"]["P1"]
        self.assertEqual(row["status"], "raw_ready")
        self.assertEqual(row["content_hash"], canonical_json_hash(profile))
        self.assertRegex(row["content_hash"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(row["stuffStats"], profile["stuffStats"])
        self.assertEqual(row["velocityAvg"], profile["velocityAvg"])
        self.assertTrue(assess_visual_readiness(manifest, ("P1",)).ready)

        changed = deepcopy(profile)
        changed["stuffStats"][0]["avg"] = 0.301
        changed_manifest = build_visual_manifest(
            players={"P1": changed},
            observed_at=OBSERVED_AT,
        )
        self.assertNotEqual(
            changed_manifest["players"]["P1"]["content_hash"],
            row["content_hash"],
        )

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
                    build_visual_manifest(
                        players={"P1": profile},
                        observed_at=OBSERVED_AT,
                    )

    def test_raw_profile_rejects_identity_mismatch_and_duplicate_labels(self):
        mismatch = raw_profile("OTHER")
        duplicate_pitch = raw_profile()
        duplicate_pitch["stuffStats"][1]["stuff"] = "fastball"
        duplicate_velocity = raw_profile()
        duplicate_velocity["velocityAvg"][1]["label"] = "~120"

        cases = (
            ("identity", mismatch),
            ("duplicate pitch label", duplicate_pitch),
            ("duplicate velocity band", duplicate_velocity),
        )
        for message, profile in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    build_visual_manifest(
                        players={"P1": profile},
                        observed_at=OBSERVED_AT,
                    )

    def test_raw_profile_requires_every_velocity_band(self):
        profile = raw_profile()
        profile["velocityAvg"].pop()

        with self.assertRaisesRegex(ValueError, "required velocity bands"):
            build_visual_manifest(
                players={"P1": profile},
                observed_at=OBSERVED_AT,
            )

    def test_observed_time_must_be_aware_and_strictly_before_first_pitch(self):
        for observed_at, first_pitch, message in (
            ("2026-07-24T16:00:00", FIRST_PITCH, "timezone-aware"),
            (OBSERVED_AT, "2026-07-24T18:30:00", "timezone-aware"),
            (FIRST_PITCH, FIRST_PITCH, "strictly before first pitch"),
        ):
            with self.subTest(observed_at=observed_at, first_pitch=first_pitch):
                with self.assertRaisesRegex(ValueError, message):
                    build_visual_manifest(
                        players={"P1": raw_profile()},
                        observed_at=observed_at,
                        first_pitch=first_pitch,
                    )

    def test_approved_exclusion_satisfies_readiness_without_raw_evidence(self):
        manifest = build_visual_manifest(
            players={},
            observed_at=OBSERVED_AT,
            approved_exclusions={
                "P1": "approved_frozen_sample_exclusion",
            },
        )

        row = manifest["players"]["P1"]
        self.assertEqual(row["status"], "approved_exclusion")
        self.assertEqual(
            row["approved_exclusion_reason"],
            "approved_frozen_sample_exclusion",
        )
        self.assertNotIn("stuffStats", row)
        readiness = assess_visual_readiness(manifest, ("P1",))
        self.assertTrue(readiness.ready)
        self.assertEqual(readiness.approved_exclusion_ids, ("P1",))

    def test_only_added_uncached_player_enters_final_queue(self):
        queue = build_visual_work_queue(
            final_player_ids=("P1", "P2"),
            added_player_ids=("P2",),
            starter_changed=False,
            raw_ready_ids=("P1",),
        )

        self.assertEqual([row.player_id for row in queue], ["P2"])
        self.assertEqual(queue[0].source_kind, "visual_batter")
        self.assertEqual(queue[0].game_ids, ())
        self.assertEqual(queue[0].reason, "raw_profile_missing")
        self.assertEqual(queue[0].attempt, 0)
        with self.assertRaises(FrozenInstanceError):
            queue[0].attempt = 1

    def test_starter_change_queues_every_uncached_final_player(self):
        queue = build_visual_work_queue(
            final_player_ids=("P3", "P1", "P2", "P2"),
            added_player_ids=(),
            starter_changed=True,
            raw_ready_ids=("P2",),
        )

        self.assertEqual([row.player_id for row in queue], ["P1", "P3"])

    def test_prepare_queue_unions_expected_and_candidates_and_deduplicates(self):
        queue = build_visual_work_queue(
            expected_player_ids=("P2", "P1", "P1"),
            candidate_player_ids=("P3", "P2"),
            raw_ready_ids=("P2",),
        )

        self.assertEqual([row.player_id for row in queue], ["P1", "P3"])
        self.assertTrue(
            all(re.fullmatch(r"P[13]", row.player_id) for row in queue)
        )


if __name__ == "__main__":
    unittest.main()
