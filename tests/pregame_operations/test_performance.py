import time
import unittest

from tests.pregame_operations.july24_fixture import (
    DelayedProvider,
    July24Fixture,
    run_targeted_refresh,
)


class PregameOperationsPerformanceTest(unittest.TestCase):
    def test_twenty_parallel_one_second_fetches_finish_under_thirty_seconds(self):
        provider = DelayedProvider(delay=1.0, count=20)
        started = time.perf_counter()

        result = run_targeted_refresh(provider, max_workers=5)

        self.assertLess(time.perf_counter() - started, 30.0)
        self.assertEqual(result.completed, 20)
        self.assertGreater(result.max_in_flight, 1)
        self.assertLessEqual(result.max_in_flight, 5)

    def test_warm_end_to_end_fixture_is_under_fifteen_seconds(self):
        with July24Fixture.create() as fixture:
            fixture.warm()
            started = time.perf_counter()

            result = fixture.run_confirmed_operation()

            self.assertLess(time.perf_counter() - started, 15.0)
            self.assertEqual(result.status, "complete")

    def test_july24_delta_targets_only_seventeen_changed_players(self):
        with July24Fixture.create() as fixture:
            result = fixture.run_delta()

            self.assertEqual(len(result.targeted_player_ids), 17)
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
