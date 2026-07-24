import json
import unittest
from dataclasses import FrozenInstanceError
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_operations import (
    OperationState,
    OperationStore,
    StageCheckpoint,
    TimeBudget,
    timing_summary,
)


KST = timezone(timedelta(hours=9))
INPUT_HASH = "sha256:" + "1" * 64
OUTPUT_HASH = "sha256:" + "2" * 64


class AdjustableClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class OperationStateTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.clock = AdjustableClock(datetime(2026, 7, 24, 17, 48, tzinfo=KST))
        self.monotonic = AdjustableClock(100.0)

    def make_store(self):
        return OperationStore(
            self.root,
            date(2026, 7, 24),
            clock=self.clock,
            monotonic_clock=self.monotonic,
        )

    def test_checkpoint_is_atomic_and_reused_only_for_same_input_hash(self):
        store = self.make_store()
        state = store.start(request_received_at=self.clock())
        self.assertEqual(state.schema_version, "pregame-operation.v1")

        store.complete(
            "prepare",
            input_hash=INPUT_HASH,
            output_hash=OUTPUT_HASH,
        )

        self.assertTrue(store.can_reuse("prepare", INPUT_HASH))
        self.assertFalse(store.can_reuse("prepare", "sha256:" + "3" * 64))
        self.assertEqual(
            json.loads(store.path.read_text(encoding="utf-8"))["checkpoints"][0][
                "output_hash"
            ],
            OUTPUT_HASH,
        )
        self.assertEqual(list(store.path.parent.glob(f".{store.path.name}.*")), [])

    def test_summary_separates_user_wait_external_operator_and_compute(self):
        checkpoint = StageCheckpoint(
            stage="analysis",
            status="complete",
            started_at="2026-07-24T17:48:00+09:00",
            ended_at="2026-07-24T17:50:52+09:00",
            input_hash=INPUT_HASH,
            output_hash=OUTPUT_HASH,
            elapsed_seconds=172.0,
            external_wait_seconds=40.0,
            operator_wait_seconds=120.0,
        )
        state = OperationState(
            schema_version="pregame-operation.v1",
            game_date="2026-07-24",
            request_received_at="2026-07-24T17:48:00+09:00",
            lineup_captured_at=None,
            prepare_ready_at=None,
            analysis_ready_at=None,
            v1_received_at=None,
            published_at="2026-07-24T17:53:00+09:00",
            resume_count=0,
            source_retry_count=0,
            checkpoints=(checkpoint,),
        )

        self.assertEqual(timing_summary(state)["user_wait_seconds"], 300.0)
        self.assertEqual(timing_summary(state)["external_wait_seconds"], 40.0)
        self.assertEqual(timing_summary(state)["operator_wait_seconds"], 120.0)
        self.assertEqual(timing_summary(state)["compute_seconds"], 12.0)

    def test_summary_rejects_invalid_checkpoint_timing_categories(self):
        invalid_timings = (
            ("negative elapsed", -1.0, 0.0, 0.0, "non-negative"),
            ("negative external", 1.0, -1.0, 0.0, "non-negative"),
            ("negative operator", 1.0, 0.0, -1.0, "non-negative"),
            ("nonfinite elapsed", float("nan"), 0.0, 0.0, "finite"),
            ("nonfinite external", 1.0, float("inf"), 0.0, "finite"),
            ("nonfinite operator", 1.0, 0.0, float("nan"), "finite"),
            ("wait exceeds elapsed", 3.0, 2.0, 2.0, "must not exceed"),
        )

        for label, elapsed, external, operator, message in invalid_timings:
            with self.subTest(label):
                checkpoint = StageCheckpoint(
                    stage="analysis",
                    status="complete",
                    started_at="2026-07-24T17:48:00+09:00",
                    ended_at="2026-07-24T17:48:03+09:00",
                    input_hash=INPUT_HASH,
                    output_hash=OUTPUT_HASH,
                    elapsed_seconds=elapsed,
                    external_wait_seconds=external,
                    operator_wait_seconds=operator,
                )
                state = OperationState(
                    schema_version="pregame-operation.v1",
                    game_date="2026-07-24",
                    request_received_at="2026-07-24T17:48:00+09:00",
                    lineup_captured_at=None,
                    prepare_ready_at=None,
                    analysis_ready_at=None,
                    v1_received_at=None,
                    published_at="2026-07-24T17:48:03+09:00",
                    resume_count=0,
                    source_retry_count=0,
                    checkpoints=(checkpoint,),
                )

                with self.assertRaisesRegex(ValueError, message):
                    timing_summary(state)

    def test_complete_rejects_wait_time_exceeding_elapsed_time(self):
        store = self.make_store()
        store.start(request_received_at=self.clock())
        store.begin("analysis", input_hash=INPUT_HASH)
        self.clock.value += timedelta(seconds=5)
        self.monotonic.value += 5.0

        with self.assertRaisesRegex(ValueError, "must not exceed"):
            store.complete(
                "analysis",
                input_hash=INPUT_HASH,
                output_hash=OUTPUT_HASH,
                external_wait_seconds=4.0,
                operator_wait_seconds=2.0,
            )

    def test_complete_fail_and_resume_preserve_completed_checkpoints_and_counters(self):
        store = self.make_store()
        store.start(request_received_at=self.clock())
        store.begin("prepare", input_hash=INPUT_HASH)
        self.clock.value += timedelta(seconds=5)
        self.monotonic.value += 5.0
        completed = store.complete(
            "prepare",
            input_hash=INPUT_HASH,
            output_hash=OUTPUT_HASH,
            external_wait_seconds=1.0,
            operator_wait_seconds=2.0,
        )
        self.assertEqual(completed.checkpoints[0].elapsed_seconds, 5.0)

        self.clock.value += timedelta(seconds=1)
        store.fail(
            "analysis",
            input_hash="sha256:" + "3" * 64,
            source_retry=True,
        )
        resumed = store.resume()

        self.assertEqual(resumed.resume_count, 1)
        self.assertEqual(resumed.source_retry_count, 1)
        self.assertEqual(resumed.checkpoints[0], completed.checkpoints[0])
        self.assertEqual(resumed.checkpoints[1].status, "failed")

    def test_same_stage_retry_preserves_all_attempt_timing_and_reuses_success(self):
        store = self.make_store()
        store.start(request_received_at=self.clock())
        store.begin("analysis", input_hash=INPUT_HASH)
        self.clock.value += timedelta(seconds=10)
        self.monotonic.value += 10.0
        store.fail(
            "analysis",
            input_hash=INPUT_HASH,
            external_wait_seconds=3.0,
            operator_wait_seconds=2.0,
            source_retry=True,
        )

        store.begin("analysis", input_hash=INPUT_HASH)
        self.clock.value += timedelta(seconds=7)
        self.monotonic.value += 7.0
        state = store.complete(
            "analysis",
            input_hash=INPUT_HASH,
            output_hash=OUTPUT_HASH,
            external_wait_seconds=1.0,
            operator_wait_seconds=1.0,
        )

        self.assertEqual(
            [checkpoint.status for checkpoint in state.checkpoints],
            ["failed", "complete"],
        )
        self.assertEqual(state.source_retry_count, 1)
        self.assertTrue(store.can_reuse("analysis", INPUT_HASH))
        self.assertEqual(
            timing_summary(state, now=self.clock()),
            {
                "user_wait_seconds": 17.0,
                "external_wait_seconds": 4.0,
                "operator_wait_seconds": 3.0,
                "compute_seconds": 10.0,
            },
        )

    def test_load_round_trips_immutable_contracts_and_default_budget(self):
        store = self.make_store()
        started = store.start(request_received_at=self.clock())

        self.assertEqual(store.load(), started)
        self.assertIsInstance(store.load().checkpoints, tuple)
        self.assertEqual(
            TimeBudget(),
            TimeBudget(
                normal_seconds=300.0,
                targeted_seconds=480.0,
                absolute_seconds=600.0,
                source_retry_limit=1,
            ),
        )
        with self.assertRaises(FrozenInstanceError):
            started.resume_count = 2

    def test_naive_wall_clock_timestamps_are_rejected(self):
        naive = datetime(2026, 7, 24, 17, 48)
        store = self.make_store()
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            store.start(request_received_at=naive)

        store.start(request_received_at=self.clock())
        self.clock.value = naive
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            store.complete(
                "prepare",
                input_hash=INPUT_HASH,
                output_hash=OUTPUT_HASH,
            )
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            store.fail("prepare", input_hash=INPUT_HASH)
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            store.resume()

        unpublished = OperationState(
            schema_version="pregame-operation.v1",
            game_date="2026-07-24",
            request_received_at="2026-07-24T17:48:00+09:00",
            lineup_captured_at=None,
            prepare_ready_at=None,
            analysis_ready_at=None,
            v1_received_at=None,
            published_at=None,
            resume_count=0,
            source_retry_count=0,
            checkpoints=(),
        )
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            timing_summary(unpublished, now=naive)
        published = OperationState(
            schema_version="pregame-operation.v1",
            game_date="2026-07-24",
            request_received_at="2026-07-24T17:48:00+09:00",
            lineup_captured_at=None,
            prepare_ready_at=None,
            analysis_ready_at=None,
            v1_received_at=None,
            published_at="2026-07-24T17:53:00+09:00",
            resume_count=0,
            source_retry_count=0,
            checkpoints=(),
        )
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            timing_summary(published, now=naive)


if __name__ == "__main__":
    unittest.main()
