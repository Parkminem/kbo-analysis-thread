import json
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from unittest.mock import patch

from analysis_tools.pregame_operations import (
    OperationState,
    OperationStore,
    StageCheckpoint,
    TimeBudget,
    timing_summary,
)
from analysis_tools.pregame_operations import state as state_module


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

    def test_concurrent_resume_updates_do_not_lose_a_generation(self):
        first = self.make_store()
        first.start(request_received_at=self.clock())
        second = self.make_store()
        barrier = threading.Barrier(2)
        errors = []

        for store in (first, second):
            real_load = store.load

            def synchronized_load(real_load=real_load):
                state = real_load()
                barrier.wait(timeout=5.0)
                return state

            store.load = synchronized_load

        def resume(store):
            try:
                store.resume()
            except BaseException as error:
                errors.append(error)

        threads = [
            threading.Thread(target=resume, args=(store,))
            for store in (first, second)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10.0)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertFalse(errors)
        state = self.make_store().load()
        self.assertEqual(state.resume_count, 2)
        self.assertEqual(state.generation, 3)

    def test_direct_write_rejects_stale_generation(self):
        store = self.make_store()
        started = store.start(request_received_at=self.clock())
        stale = store.load()

        updated = store.write(replace(started, resume_count=1))

        self.assertEqual(updated.generation, 2)
        with self.assertRaisesRegex(
            ValueError, "stale operation state generation"
        ):
            store.write(replace(stale, source_retry_count=1))
        self.assertEqual(store.load().resume_count, 1)
        self.assertEqual(store.load().source_retry_count, 0)

    def test_symlinked_operation_parent_is_rejected(self):
        store = self.make_store()
        store.start(request_received_at=self.clock())
        operations = store.path.parent
        displaced = operations.with_name("displaced-operations")
        attacker = operations.with_name("attacker-operations")
        operations.rename(displaced)
        attacker.mkdir()
        (attacker / "state.json").write_bytes(
            (displaced / "state.json").read_bytes()
        )
        operations.symlink_to(attacker, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "symlink"):
            store.resume()

        self.assertEqual(
            json.loads((attacker / "state.json").read_text())["resume_count"],
            0,
        )

    def test_parent_swap_before_state_replace_is_rejected(self):
        store = self.make_store()
        started = store.start(request_received_at=self.clock())
        operations = store.path.parent
        displaced = operations.with_name("owned-operations")
        swapped = False

        def swap_parent(*_args):
            nonlocal swapped
            if swapped:
                return
            swapped = True
            operations.rename(displaced)
            operations.mkdir()

        with (
            patch.object(
                state_module,
                "_before_state_replace",
                side_effect=swap_parent,
            ),
            self.assertRaisesRegex(
                ValueError, "parent directory changed"
            ),
        ):
            store.resume()

        self.assertTrue(swapped)
        self.assertFalse((operations / "state.json").exists())
        displaced_payload = json.loads(
            (displaced / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(displaced_payload["generation"], started.generation)
        self.assertEqual(displaced_payload["resume_count"], 0)

    def test_lock_name_substitution_cannot_create_a_second_commit_domain(self):
        first = self.make_store()
        first.start(request_received_at=self.clock())
        second = self.make_store()
        operation_root = first.path.parent
        replacement_started = threading.Event()
        replacement_errors = []
        replacement_thread = None
        substituted = False

        def replace_named_lock(*_args):
            nonlocal replacement_thread, substituted
            if substituted:
                return
            substituted = True
            lock_path = operation_root / ".operation.lock"
            if lock_path.exists():
                lock_path.unlink()
            lock_path.write_bytes(b"replacement")

            def resume_on_replacement():
                replacement_started.set()
                try:
                    second.resume()
                except BaseException as error:
                    replacement_errors.append(error)

            replacement_thread = threading.Thread(
                target=resume_on_replacement
            )
            replacement_thread.start()
            self.assertTrue(replacement_started.wait(timeout=1.0))
            replacement_thread.join(timeout=0.2)
            self.assertTrue(
                replacement_thread.is_alive(),
                "replacement lock created a concurrent commit domain",
            )

        with patch.object(
            state_module,
            "_before_state_replace",
            side_effect=replace_named_lock,
        ):
            first.resume()

        replacement_thread.join(timeout=5.0)
        self.assertFalse(replacement_thread.is_alive())
        self.assertFalse(replacement_errors)
        state = self.make_store().load()
        self.assertEqual(state.resume_count, 2)
        self.assertEqual(state.generation, 3)

    def test_artifact_parent_swap_is_rejected_before_publication(self):
        store = self.make_store()
        store.start(request_received_at=self.clock())
        operations = store.path.parent
        displaced = operations.with_name("artifact-owned-operations")
        swapped = False

        def swap_parent(*_args):
            nonlocal swapped
            if swapped:
                return
            swapped = True
            operations.rename(displaced)
            operations.mkdir()

        with (
            patch.object(
                state_module,
                "_before_artifact_replace",
                side_effect=swap_parent,
                create=True,
            ),
            self.assertRaisesRegex(
                ValueError, "parent directory changed"
            ),
        ):
            store.write_artifact("visual-progress.json", b'{"ok":true}\n')

        self.assertTrue(swapped)
        self.assertFalse((operations / "visual-progress.json").exists())
        self.assertFalse((displaced / "visual-progress.json").exists())

    def test_interrupted_state_write_preserves_previous_generation(self):
        store = self.make_store()
        started = store.start(request_received_at=self.clock())
        before = store.path.read_bytes()

        with (
            patch.object(
                state_module,
                "_before_state_replace",
                side_effect=OSError("injected state write interruption"),
                create=True,
            ),
            self.assertRaisesRegex(
                OSError, "injected state write interruption"
            ),
        ):
            store.resume()

        self.assertEqual(store.path.read_bytes(), before)
        self.assertEqual(store.load(), started)
        self.assertEqual(
            [
                path.name
                for path in store.path.parent.iterdir()
                if path.name.startswith(".state.")
            ],
            [],
        )

    def test_legacy_state_without_generation_migrates_on_next_write(self):
        store = self.make_store()
        store.start(request_received_at=self.clock())
        payload = json.loads(store.path.read_text(encoding="utf-8"))
        payload.pop("generation")
        store.path.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

        legacy = store.load()
        migrated = store.resume()

        self.assertEqual(legacy.generation, 0)
        self.assertEqual(migrated.generation, 1)
        self.assertEqual(store.load().resume_count, 1)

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
            request_received_at="2026-07-24T15:00:00+09:00",
            lineup_captured_at=None,
            prepare_ready_at=None,
            analysis_ready_at=None,
            v1_received_at=None,
            published_at="2026-07-24T17:53:00+09:00",
            resume_count=0,
            source_retry_count=0,
            checkpoints=(checkpoint,),
            final_request_received_at="2026-07-24T17:48:00+09:00",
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
