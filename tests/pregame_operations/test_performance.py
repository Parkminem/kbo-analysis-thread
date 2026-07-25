from copy import deepcopy
import math
import threading
import time
import unittest

from analysis_tools.pregame_operations.runner import (
    VISUAL_REFRESH_MAX_WORKERS,
    _fetch_visual_profiles,
)
from tests.pregame_operations.july24_fixture import (
    DelayedProvider,
    July24Fixture,
    load_fixture_manifest,
)


class SharedDeadlineProvider:
    def __init__(self, *, delay):
        self.delay = float(delay)
        self.completed = 0
        self.timeouts = []
        self._lock = threading.Lock()

    def fetch_one(self, player_id, *, timeout_seconds):
        timeout = max(0.0, float(timeout_seconds))
        with self._lock:
            self.timeouts.append(timeout)
        time.sleep(self.delay)
        if timeout < self.delay:
            raise TimeoutError(player_id)
        with self._lock:
            self.completed += 1
        return {"player_id": player_id}

    def fetch_many(self, player_ids, *, timeout_seconds):
        return {
            player_id: self.fetch_one(
                player_id,
                timeout_seconds=timeout_seconds,
            )
            for player_id in player_ids
        }


class PregameOperationsPerformanceTest(unittest.TestCase):
    def test_multi_wave_refresh_uses_one_shared_deadline(self):
        player_ids = tuple(f"P{index:02d}" for index in range(11))
        provider = SharedDeadlineProvider(delay=0.20)
        started = time.perf_counter()

        fetched = _fetch_visual_profiles(
            provider,
            player_ids,
            timeout_seconds=0.25,
        )
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 0.33)
        self.assertEqual(len(fetched), VISUAL_REFRESH_MAX_WORKERS)
        self.assertEqual(provider.completed, VISUAL_REFRESH_MAX_WORKERS)
        self.assertLess(len(provider.timeouts), len(player_ids))
        self.assertLess(min(provider.timeouts), 0.10)
        self.assertLessEqual(max(provider.timeouts), 0.25)

    def test_parallel_one_second_fetches_finish_under_thirty_seconds(self):
        manifest = deepcopy(load_fixture_manifest())
        manifest["delta"]["changed_final_player_ids"].extend(
            ("T09-H2", "T10-H3", "T10-H4")
        )
        provider = DelayedProvider(delay=1.0, count=20)
        with July24Fixture.from_manifest(manifest) as fixture:
            started = time.perf_counter()
            result = fixture.run_until_partial(
                provider_wrapper=provider.bind
            )
            elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 30.0)
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.external_fetch_count, 24)
        self.assertEqual(len(result.targeted_player_ids), 22)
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

            self.assertEqual(prepared.status, "partial")
            self.assertEqual(
                prepared.counts,
                {"completed": 3, "partial": 2, "blocked": 0},
            )
            self.assertLess(time.perf_counter() - started, 15.0)
            self.assertEqual(result.status, "partial")
            self.assertEqual(result.external_fetch_count, 21)

    def test_july24_delta_and_weighted_only_targets_are_exact(self):
        with July24Fixture.create() as fixture:
            result = fixture.run_until_partial()

            self.assertTrue(
                fixture.manifest["delta"]["reordered_only_player_ids"]
            )
            self.assertEqual(
                result.targeted_player_ids,
                tuple(
                    sorted(
                        set(
                            fixture.manifest["delta"][
                                "changed_final_player_ids"
                            ]
                        )
                        | set(fixture.weighted_only_player_ids)
                    )
                ),
            )
            self.assertEqual(result.reordered_player_queries, 0)
            self.assertEqual(result.external_fetch_count, 21)

    def test_partial_rerun_is_under_five_seconds_without_external_or_v2_work(self):
        with July24Fixture.create() as fixture:
            fixture.run_until_partial()
            started = time.perf_counter()

            rerun = fixture.run_confirmed_operation()

            self.assertLess(time.perf_counter() - started, 5.0)
            self.assertEqual(rerun.status, "partial")
            self.assertEqual(rerun.external_fetch_count, 0)
            self.assertEqual(rerun.v2_compute_count, 0)

    def test_identical_rerun_reuses_sources_and_v2(self):
        with July24Fixture.create() as fixture:
            first = fixture.run_confirmed_operation()
            second = fixture.run_confirmed_operation(previous=first)

            self.assertEqual(second.external_fetch_count, 0)
            self.assertEqual(second.v2_compute_count, 0)


if __name__ == "__main__":
    unittest.main()
