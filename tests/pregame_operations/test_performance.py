from copy import deepcopy
import math
import time
import unittest

from analysis_tools.pregame_operations.runner import (
    VISUAL_REFRESH_MAX_WORKERS,
)
from tests.pregame_operations.july24_fixture import (
    DelayedProvider,
    July24Fixture,
    load_fixture_manifest,
)


class PregameOperationsPerformanceTest(unittest.TestCase):
    def test_twenty_parallel_one_second_fetches_finish_under_thirty_seconds(self):
        manifest = deepcopy(load_fixture_manifest())
        manifest["delta"]["changed_final_player_ids"].extend(
            ("T09-H2", "T10-H3", "T10-H4")
        )
        provider = DelayedProvider(delay=1.0, count=20)
        with July24Fixture.from_manifest(manifest) as fixture:
            started = time.perf_counter()
            result = fixture.run_until_awaiting_v1(
                provider_wrapper=provider.bind
            )
            elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 30.0)
        self.assertEqual(result.status, "awaiting_v1")
        self.assertEqual(result.external_fetch_count, 20)
        self.assertEqual(len(result.targeted_player_ids), 20)
        self.assertTrue(math.isfinite(VISUAL_REFRESH_MAX_WORKERS))
        self.assertGreater(VISUAL_REFRESH_MAX_WORKERS, 1)
        self.assertLess(
            VISUAL_REFRESH_MAX_WORKERS,
            len(provider.player_ids),
        )
        self.assertGreater(provider.max_in_flight, 1)
        self.assertLessEqual(
            provider.max_in_flight,
            VISUAL_REFRESH_MAX_WORKERS,
        )

    def test_warm_end_to_end_fixture_is_under_fifteen_seconds(self):
        with July24Fixture.create() as fixture:
            prepared = fixture.prepare_warm_sources()
            started = time.perf_counter()

            result = fixture.run_confirmed_operation()

            self.assertEqual(prepared.status, "prepared")
            self.assertLess(time.perf_counter() - started, 15.0)
            self.assertEqual(result.status, "complete")
            self.assertEqual(result.external_fetch_count, 17)

    def test_july24_delta_targets_only_seventeen_changed_players(self):
        with July24Fixture.create() as fixture:
            result = fixture.run_until_awaiting_v1()

            self.assertTrue(
                fixture.manifest["delta"]["reordered_only_player_ids"]
            )
            self.assertEqual(
                result.targeted_player_ids,
                tuple(
                    sorted(
                        fixture.manifest["delta"][
                            "changed_final_player_ids"
                        ]
                    )
                ),
            )
            self.assertEqual(result.reordered_player_queries, 0)

    def test_resume_is_under_five_seconds_without_external_or_v2_work(self):
        with July24Fixture.create() as fixture:
            prepared = fixture.run_until_awaiting_v1()
            rejected = fixture.resume_with_invalid_v1(prepared)
            started = time.perf_counter()

            resumed = fixture.resume_with_valid_v1(prepared)

            self.assertEqual(rejected.status, "invalid_contract")
            self.assertEqual(rejected.v2_compute_count, 0)
            self.assertLess(time.perf_counter() - started, 5.0)
            self.assertEqual(resumed.external_fetch_count, 0)
            self.assertEqual(resumed.v2_compute_count, 0)
            self.assertEqual(
                resumed.metrics["v2_recomputes_after_resume"],
                0,
            )

    def test_identical_rerun_reuses_sources_and_v2(self):
        with July24Fixture.create() as fixture:
            first = fixture.run_confirmed_operation()
            second = fixture.run_confirmed_operation(previous=first)

            self.assertEqual(second.external_fetch_count, 0)
            self.assertEqual(second.v2_compute_count, 0)


if __name__ == "__main__":
    unittest.main()
