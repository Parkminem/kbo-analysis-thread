from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from analysis_tools.model_v2.fit import load_training_rows, validate_fit_inputs
from analysis_tools.model_v2.cli import main
from analysis_tools.model_v2.v1_shadow import (
    ShadowValidationError,
    canonical_json_hash,
    capture_v1_artifact,
    enroll_shadow_game,
    load_enrollment_ledger,
    load_shadow_start,
    write_shadow_start,
    write_v1_capture,
)


KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parents[1]
V1_FIXTURE = ROOT / "fixtures" / "model_v2" / "v1_categorical_output.json"
TRAINING_FIXTURE = ROOT / "fixtures" / "model_v2" / "training_rows.jsonl"
HASHES = {
    "implementation_commit": "a" * 40,
    "config_hash": "sha256:" + "5" * 64,
    "feature_schema_hash": "sha256:" + "6" * 64,
    "fitted_artifact_revision": "sha256:" + "7" * 64,
    "parameter_hash": "sha256:" + "8" * 64,
    "v1_freeze_hash": "sha256:" + "2" * 64,
    "artifact_store_revision": "sha256:" + "9" * 64,
    "threshold_snapshot_hash": "sha256:" + "3" * 64,
}


def shadow_start_payload():
    return {
        "schema_version": "shadow-start.v1",
        "shadow_start": "2026-07-18T00:00:00+09:00",
        "created_at": "2026-07-17T23:50:00+09:00",
        "implementation_commit": HASHES["implementation_commit"],
        "config_hash": HASHES["config_hash"],
        "feature_schema_hash": HASHES["feature_schema_hash"],
        "fitted_artifact_revision": HASHES["fitted_artifact_revision"],
        "parameter_hash": HASHES["parameter_hash"],
        "v1_freeze_hash": HASHES["v1_freeze_hash"],
        "artifact_store_revision": HASHES["artifact_store_revision"],
    }


def load_fixture():
    return json.loads(V1_FIXTURE.read_text(encoding="utf-8"))


def v2_payload(v1, **changes):
    payload = {
        "schema_version": "v2-shadow-artifact.v1",
        "game_id": v1["game_id"],
        "scheduled_first_pitch": v1["scheduled_first_pitch"],
        "generated_at": "2026-07-18T16:05:00+09:00",
        "artifact_store": {
            "revision": HASHES["artifact_store_revision"],
            "stored_at": "2026-07-18T16:05:05+09:00",
        },
        "threshold_snapshot_hash": HASHES["threshold_snapshot_hash"],
        "fitted_artifact_revision": HASHES["fitted_artifact_revision"],
        "parameter_hash": HASHES["parameter_hash"],
        "config_hash": HASHES["config_hash"],
        "feature_schema_hash": HASHES["feature_schema_hash"],
        "implementation_commit": HASHES["implementation_commit"],
        "status": "final",
        "final_lineup": True,
    }
    payload.update(changes)
    unsigned = dict(payload)
    payload["artifact_hash"] = canonical_json_hash(unsigned)
    return payload


class ShadowStartTest(unittest.TestCase):
    def test_shadow_start_is_immutable_and_validates_epoch_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shadow-start.json"
            write_shadow_start(path, shadow_start_payload())
            self.assertEqual(load_shadow_start(path)["shadow_start"], "2026-07-18T00:00:00+09:00")
            with self.assertRaises(FileExistsError):
                write_shadow_start(path, {**shadow_start_payload(), "parameter_hash": "sha256:" + "f" * 64})


class V1CaptureTest(unittest.TestCase):
    def test_artifact_writer_uses_pinned_root_for_nested_destination(self):
        artifact = capture_v1_artifact(load_fixture(), shadow_start_payload())
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            root = parent / "captures"
            pinned = parent / "pinned-captures"
            outside = parent / "outside-captures"
            root.mkdir()
            root_fd = os.open(
                root,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                root.rename(pinned)
                outside.mkdir()
                root.symlink_to(outside, target_is_directory=True)

                write_v1_capture(
                    "2026-07-18/game.json",
                    artifact,
                    root_fd=root_fd,
                )
            finally:
                os.close(root_fd)

            self.assertTrue((pinned / "2026-07-18" / "game.json").is_file())
            self.assertFalse((outside / "2026-07-18").exists())

    def test_capture_round_trips_categorical_narrative_and_absent_numeric_fields(self):
        artifact = capture_v1_artifact(load_fixture(), shadow_start_payload())

        self.assertEqual(artifact["categorical"]["run_line"]["line"], -1.5)
        self.assertEqual(artifact["categorical"]["first_five"], "DOO")
        self.assertEqual(artifact["categorical"]["totals"]["full_game"], "under")
        self.assertEqual(artifact["categorical"]["explicit_score"], [3, 4])
        self.assertEqual(artifact["categorical"]["score_range"]["away"], [3, 6])
        self.assertEqual(artifact["narrative"], load_fixture()["narrative"])
        self.assertIsNone(artifact["numeric"]["win_probability"])
        self.assertIsNone(artifact["numeric"]["starter_ip"])
        self.assertIsNone(artifact["numeric"]["run_interval"])
        self.assertIsNone(artifact["numeric"]["score"])

    def test_capture_at_or_after_first_pitch_is_rejected(self):
        fixture = load_fixture()
        first_pitch = datetime.fromisoformat(fixture["scheduled_first_pitch"])
        for timestamp in (first_pitch, first_pitch + timedelta(seconds=1)):
            with self.subTest(timestamp=timestamp):
                changed = dict(fixture)
                changed["generated_at"] = timestamp.isoformat()
                changed["artifact_store"] = {
                    **fixture["artifact_store"],
                    "stored_at": timestamp.isoformat(),
                }
                with self.assertRaises(ShadowValidationError):
                    capture_v1_artifact(changed, shadow_start_payload())

    def test_past_game_stored_after_shadow_start_is_retrospective_even_with_old_payload_time(self):
        changed = load_fixture()
        changed["generated_at"] = "2026-07-17T23:55:00+09:00"
        changed["artifact_store"] = {
            **changed["artifact_store"],
            "stored_at": "2026-07-18T00:00:01+09:00",
        }
        with self.assertRaisesRegex(ShadowValidationError, "retrospective"):
            capture_v1_artifact(changed, shadow_start_payload())


class EnrollmentTest(unittest.TestCase):
    def test_pinned_api_closes_internal_duplicates_on_success_and_error(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root_fd = os.open(
                root,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            )
            duplicates = []
            real_dup = os.dup

            def record_duplicate(descriptor):
                duplicate = real_dup(descriptor)
                duplicates.append(duplicate)
                return duplicate

            try:
                with patch(
                    "analysis_tools.model_v2.v1_shadow.os.dup",
                    record_duplicate,
                ):
                    enroll_shadow_game(
                        v1,
                        v2,
                        shadow_start_payload(),
                        "enrollment.jsonl",
                        root_fd=root_fd,
                    )
                    (root / "linked").symlink_to(root, target_is_directory=True)
                    with self.assertRaises(ShadowValidationError):
                        write_v1_capture(
                            "linked/game.json",
                            v1,
                            root_fd=root_fd,
                        )

                os.fstat(root_fd)
                self.assertGreaterEqual(len(duplicates), 2)
                for descriptor in duplicates:
                    with self.assertRaises(OSError):
                        os.fstat(descriptor)
            finally:
                os.close(root_fd)

    def test_enrollment_uses_caller_pinned_root_after_path_replacement(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            root = parent / "shadow"
            pinned = parent / "pinned-shadow"
            outside = parent / "outside-shadow"
            root.mkdir()
            root_fd = os.open(
                root,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                root.rename(pinned)
                outside.mkdir()
                root.symlink_to(outside, target_is_directory=True)

                enroll_shadow_game(
                    v1,
                    v2,
                    shadow_start_payload(),
                    "enrollment.jsonl",
                    idempotent=True,
                    root_fd=root_fd,
                )
            finally:
                os.close(root_fd)

            self.assertTrue((pinned / "enrollment.jsonl").is_file())
            self.assertFalse((outside / "enrollment.jsonl").exists())

    def test_ledger_reader_rejects_duplicate_keys_and_nonfinite_values(self):
        corruptions = (
            '{"schema_version":"shadow-enrollment.v1",'
            '"schema_version":"shadow-enrollment.v1"}\n',
            '{"schema_version":"shadow-enrollment.v1","value":NaN}\n',
        )
        for index, body in enumerate(corruptions):
            with self.subTest(index=index), tempfile.TemporaryDirectory() as tmp:
                ledger = Path(tmp) / "enrollment.jsonl"
                ledger.write_text(body, encoding="utf-8")
                with self.assertRaises(ShadowValidationError):
                    load_enrollment_ledger(ledger)

    def test_idempotent_enrollment_is_concurrency_safe(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "enrollment.jsonl"
            barrier = threading.Barrier(8)

            def enroll(_index):
                barrier.wait()
                return enroll_shadow_game(
                    v1,
                    v2,
                    shadow_start_payload(),
                    ledger,
                    idempotent=True,
                )

            with ThreadPoolExecutor(max_workers=8) as executor:
                rows = list(executor.map(enroll, range(8)))

            self.assertEqual({row["v2_artifact_hash"] for row in rows}, {v2["artifact_hash"]})
            self.assertEqual(len(load_enrollment_ledger(ledger)), 1)

    def test_enrollment_rejects_ledger_symlink_swap_without_touching_target(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "enrollment.jsonl"
            outside = root / "outside-sentinel"
            ledger.write_bytes(b"")
            sentinel = b"outside-must-not-change\n"
            outside.write_bytes(sentinel)
            real_open = __import__("os").open
            swapped = False

            def swap_before_open(path, flags, *args, dir_fd=None, **kwargs):
                nonlocal swapped
                if path == ledger.name and dir_fd is not None and not swapped:
                    swapped = True
                    ledger.unlink()
                    ledger.symlink_to(outside)
                return real_open(path, flags, *args, dir_fd=dir_fd, **kwargs)

            with patch("os.open", swap_before_open):
                with self.assertRaises(ShadowValidationError):
                    enroll_shadow_game(v1, v2, shadow_start_payload(), ledger)

            self.assertTrue(swapped)
            self.assertEqual(outside.read_bytes(), sentinel)

    def test_shadow_cli_commands_write_capture_and_append_enrollment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_path = root / "shadow-start.json"
            v1_root = root / "v1"
            ledger = root / "enrollment.jsonl"
            v2_path = root / "v2.json"
            start_args = ["start-shadow", "--shadow-start", shadow_start_payload()["shadow_start"], "--created-at", shadow_start_payload()["created_at"], "--implementation-commit", HASHES["implementation_commit"], "--config-hash", HASHES["config_hash"], "--feature-schema-hash", HASHES["feature_schema_hash"], "--fitted-artifact-revision", HASHES["fitted_artifact_revision"], "--parameter-hash", HASHES["parameter_hash"], "--v1-freeze-hash", HASHES["v1_freeze_hash"], "--artifact-store-revision", HASHES["artifact_store_revision"], "--output", str(start_path)]
            with redirect_stdout(StringIO()):
                self.assertEqual(main(start_args), 0)
                self.assertEqual(main(["capture-v1", "--shadow-start", str(start_path), "--input", str(V1_FIXTURE), "--output-root", str(v1_root)]), 0)
            v1_path = v1_root / "2026-07-18" / "20260718-LG-DOO.json"
            v1 = json.loads(v1_path.read_text(encoding="utf-8"))
            v2 = v2_payload(v1)
            v2_path.write_text(json.dumps(v2), encoding="utf-8")
            with redirect_stdout(StringIO()):
                self.assertEqual(main(["enroll-shadow", "--shadow-start", str(start_path), "--v1", str(v1_path), "--v2", str(v2_path), "--ledger", str(ledger)]), 0)
            self.assertEqual(len(load_enrollment_ledger(ledger)), 1)

    def test_enrollment_requires_matching_immutable_store_and_epoch_identity(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "enrollment.jsonl"
            record = enroll_shadow_game(v1, v2, shadow_start_payload(), ledger)
            self.assertEqual(record["game_id"], v1["game_id"])
            self.assertEqual(record["v1_artifact_hash"], v1["artifact_hash"])
            self.assertEqual(record["v2_artifact_hash"], v2["artifact_hash"])
            self.assertNotIn("enrolled_at", record)
            self.assertEqual(len(load_enrollment_ledger(ledger)), 1)

            with self.assertRaisesRegex(ShadowValidationError, "append-only"):
                enroll_shadow_game(v1, v2, shadow_start_payload(), ledger)

    def test_enrollment_rejects_each_v2_epoch_pin_mismatch(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        for key in (
            "fitted_artifact_revision",
            "parameter_hash",
            "config_hash",
            "feature_schema_hash",
            "implementation_commit",
        ):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                changed = v2_payload(v1, **{key: ("b" * 40 if key == "implementation_commit" else "sha256:" + "f" * 64)})
                with self.assertRaisesRegex(ShadowValidationError, key):
                    enroll_shadow_game(v1, changed, shadow_start_payload(), Path(tmp) / "ledger.jsonl")

    def test_enrollment_rejects_mismatched_threshold_and_post_pitch_store(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        bad_threshold = v2_payload(v1, threshold_snapshot_hash="sha256:" + "e" * 64)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ShadowValidationError, "threshold"):
                enroll_shadow_game(v1, bad_threshold, shadow_start_payload(), Path(tmp) / "threshold.jsonl")
            late = v2_payload(
                v1,
                artifact_store={
                    "revision": HASHES["artifact_store_revision"],
                    "stored_at": "2026-07-18T18:30:00+09:00",
                },
            )
            with self.assertRaisesRegex(ShadowValidationError, "first pitch"):
                enroll_shadow_game(v1, late, shadow_start_payload(), Path(tmp) / "late.jsonl")

    def test_enrollment_rechecks_v1_freeze_pin_after_capture(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v1["v1_freeze_hash"] = "sha256:" + "f" * 64
        v1["artifact_hash"] = canonical_json_hash({key: value for key, value in v1.items() if key != "artifact_hash"})
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ShadowValidationError, "v1_freeze_hash"):
                enroll_shadow_game(v1, v2, shadow_start_payload(), Path(tmp) / "ledger.jsonl")


class FitShadowExclusionTest(unittest.TestCase):
    def test_rows_at_or_after_shadow_start_are_excluded_even_when_not_enrolled(self):
        rows = load_training_rows(TRAINING_FIXTURE)
        first = rows[0]
        before = replace(
            first,
            game_id="20260717-LG-DOO",
            natural_key=f"20260717-LG-DOO:{first.natural_key.split(':', 1)[1]}",
            game_date=date(2026, 7, 17),
            scheduled_first_pitch=datetime(2026, 7, 17, 18, 30, tzinfo=KST),
            feature_as_of=datetime(2026, 7, 17, 16, 30, tzinfo=KST),
            label_available_at=datetime(2026, 7, 17, 22, 30, tzinfo=KST),
        )
        after = replace(
            first,
            game_id="20260718-LG-DOO",
            natural_key=f"20260718-LG-DOO:{first.natural_key.split(':', 1)[1]}",
            game_date=date(2026, 7, 18),
            scheduled_first_pitch=datetime(2026, 7, 18, 18, 30, tzinfo=KST),
            feature_as_of=datetime(2026, 7, 18, 16, 30, tzinfo=KST),
            label_available_at=datetime(2026, 7, 18, 22, 30, tzinfo=KST),
        )
        validated = validate_fit_inputs(
            [before, after],
            known_source_hashes=set(before.source_hashes),
            shadow_start=shadow_start_payload(),
            prospective_ids=(),
            audit_window=None,
        )
        self.assertEqual({row.game_id for row in validated}, {before.game_id})


if __name__ == "__main__":
    unittest.main()
