from concurrent.futures import ThreadPoolExecutor
from collections import UserDict
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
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
    def test_shadow_start_strictly_rejects_duplicate_keys_and_nonfinite_json(self):
        payload = shadow_start_payload()
        encoded = json.dumps(payload, separators=(",", ":"))
        duplicate = encoded.replace(
            '"config_hash":"sha256:',
            '"config_hash":"sha256:' + "5" * 64 + '","config_hash":"sha256:',
            1,
        )
        invalid = [(duplicate, "duplicate")]
        invalid.extend(
            (encoded[:-1] + f',"unexpected":{constant}}}', "non-finite")
            for constant in ("NaN", "Infinity", "-Infinity")
        )
        for body, message in invalid:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "shadow-start.json"
                path.write_text(body, encoding="utf-8")
                with self.assertRaisesRegex(ShadowValidationError, message):
                    load_shadow_start(path)

    def test_shadow_start_is_immutable_and_validates_epoch_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shadow-start.json"
            write_shadow_start(path, shadow_start_payload())
            self.assertEqual(load_shadow_start(path)["shadow_start"], "2026-07-18T00:00:00+09:00")
            with self.assertRaises(FileExistsError):
                write_shadow_start(path, {**shadow_start_payload(), "parameter_hash": "sha256:" + "f" * 64})

    def test_immutable_writer_rejects_same_content_existing_file_replacement(self):
        payload = shadow_start_payload()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shadow-start.json"
            write_shadow_start(path, payload)
            attacker = b"attacker-controlled\n"
            from analysis_tools.model_v2 import v1_shadow

            real_read = v1_shadow._read_fd
            swapped = False

            def replace_after_read(descriptor):
                nonlocal swapped
                encoded = real_read(descriptor)
                if not swapped:
                    swapped = True
                    path.unlink()
                    path.write_bytes(attacker)
                return encoded

            with patch(
                "analysis_tools.model_v2.v1_shadow._read_fd",
                replace_after_read,
            ):
                with self.assertRaisesRegex(ShadowValidationError, "replaced"):
                    write_shadow_start(path, payload)

            self.assertTrue(swapped)
            self.assertEqual(path.read_bytes(), attacker)

    def test_immutable_writer_rechecks_destination_after_directory_fsync(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shadow-start.json"
            attacker = b"attacker-controlled\n"
            real_fsync = os.fsync
            swapped = False

            def swap_after_directory_fsync(descriptor):
                nonlocal swapped
                result = real_fsync(descriptor)
                if (
                    not swapped
                    and stat.S_ISDIR(os.fstat(descriptor).st_mode)
                    and path.exists()
                ):
                    swapped = True
                    path.unlink()
                    path.write_bytes(attacker)
                return result

            with patch(
                "analysis_tools.model_v2.v1_shadow.os.fsync",
                swap_after_directory_fsync,
            ):
                with self.assertRaisesRegex(OSError, "replaced"):
                    write_shadow_start(path, shadow_start_payload())

            self.assertTrue(swapped)
            self.assertEqual(path.read_bytes(), attacker)

    def test_immutable_writer_cleanup_failures_close_every_descriptor(self):
        for failure in ("stat", "unlink", "fsync"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "shadow-start.json"
                opened = []
                unlinked = False
                real_open = os.open
                real_stat = os.stat
                real_unlink = os.unlink
                real_fsync = os.fsync

                def record_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                def fail_stat(target, *args, **kwargs):
                    if failure == "stat" and str(target).endswith(".tmp"):
                        raise OSError("injected cleanup stat failure")
                    return real_stat(target, *args, **kwargs)

                def fail_unlink(target, *args, **kwargs):
                    nonlocal unlinked
                    if str(target).endswith(".tmp"):
                        if failure == "unlink":
                            raise OSError("injected cleanup unlink failure")
                        result = real_unlink(target, *args, **kwargs)
                        unlinked = True
                        return result
                    return real_unlink(target, *args, **kwargs)

                def fail_fsync(descriptor):
                    if failure == "fsync" and unlinked:
                        raise OSError("injected cleanup fsync failure")
                    return real_fsync(descriptor)

                with patch(
                    "analysis_tools.model_v2.v1_shadow.os.open", record_open
                ), patch(
                    "analysis_tools.model_v2.v1_shadow.os.stat", fail_stat
                ), patch(
                    "analysis_tools.model_v2.v1_shadow.os.unlink", fail_unlink
                ), patch(
                    "analysis_tools.model_v2.v1_shadow.os.fsync", fail_fsync
                ):
                    with self.assertRaisesRegex(OSError, "cleanup"):
                        write_shadow_start(path, shadow_start_payload())

                self.assertGreaterEqual(len(opened), 2)
                for descriptor in set(opened):
                    with self.assertRaises(OSError):
                        os.fstat(descriptor)


class V1CaptureTest(unittest.TestCase):
    def test_capture_preserves_ordered_team_identity(self):
        source = load_fixture()

        artifact = capture_v1_artifact(source, shadow_start_payload())

        self.assertEqual(artifact.get("away_team_id"), source["away_team_id"])
        self.assertEqual(artifact.get("home_team_id"), source["home_team_id"])
        self.assertEqual(artifact["categorical"], source["categorical"])
        self.assertEqual(artifact["narrative"], source["narrative"])

    def test_capture_strictly_rejects_duplicate_and_nonfinite_v1_json(self):
        source = load_fixture()
        encoded = json.dumps(source, separators=(",", ":"))
        marker = f'"game_id":"{source["game_id"]}"'
        invalid = [encoded.replace(marker, marker + "," + marker, 1)]
        invalid.extend(
            encoded[:-1] + f',"poison":{constant}}}'
            for constant in ("NaN", "Infinity", "-Infinity")
        )
        for body in invalid:
            with self.subTest(body=body[-40:]), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "v1.json"
                path.write_text(body, encoding="utf-8")
                with self.assertRaises(ShadowValidationError):
                    capture_v1_artifact(path, shadow_start_payload())

    def test_canonical_hash_rejects_every_nonfinite_value(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaisesRegex(
                ShadowValidationError, "finite"
            ):
                canonical_json_hash({"value": value})

    def test_write_and_enroll_cannot_bypass_nonfinite_v1_validation(self):
        clean = capture_v1_artifact(load_fixture(), shadow_start_payload())
        artifact = deepcopy(clean)
        artifact["numeric"]["win_probability"] = float("nan")
        unsigned = dict(artifact)
        unsigned.pop("artifact_hash")
        permissive = (
            json.dumps(
                unsigned,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        artifact["artifact_hash"] = "sha256:" + hashlib.sha256(
            permissive
        ).hexdigest()
        v2 = v2_payload(clean)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ShadowValidationError, "finite"):
                write_v1_capture(root / "capture.json", artifact)
            with self.assertRaisesRegex(ShadowValidationError, "finite"):
                enroll_shadow_game(
                    artifact,
                    v2,
                    shadow_start_payload(),
                    root / "enrollment.jsonl",
                )
            self.assertEqual(list(root.iterdir()), [])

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

    def test_capture_normalizes_json_structures_before_hashing_and_writing(self):
        source = load_fixture()
        source["categorical"]["explicit_score"] = (3, 4)
        source["categorical"]["totals"] = UserDict(
            source["categorical"]["totals"]
        )
        source["narrative"]["metadata"] = UserDict(
            {"channels": ("editorial", "feed")}
        )

        artifact = capture_v1_artifact(source, shadow_start_payload())

        self.assertIs(type(artifact["categorical"]["explicit_score"]), list)
        self.assertIs(type(artifact["categorical"]["totals"]), dict)
        self.assertIs(type(artifact["narrative"]["metadata"]), dict)
        self.assertIs(type(artifact["narrative"]["metadata"]["channels"]), list)
        strict_round_trip = json.loads(
            json.dumps(artifact, allow_nan=False, sort_keys=True)
        )
        self.assertEqual(artifact, strict_round_trip)

        source["categorical"]["explicit_score"] = (9, 9)
        source["categorical"]["totals"]["full_game"] = "over"
        source["narrative"]["metadata"]["channels"] = ("mutated",)
        self.assertEqual(artifact["categorical"]["explicit_score"], [3, 4])
        self.assertEqual(artifact["categorical"]["totals"]["full_game"], "under")
        self.assertEqual(
            artifact["narrative"]["metadata"]["channels"],
            ["editorial", "feed"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "capture.json"
            write_v1_capture(path, artifact)
            stored = json.loads(
                path.read_text(encoding="utf-8"),
                parse_constant=lambda value: self.fail(
                    f"non-finite constant in stored artifact: {value}"
                ),
            )
        self.assertEqual(stored, artifact)

    def test_capture_normalization_rejects_nonfinite_and_unsupported_values(self):
        invalid_values = (
            float("nan"),
            float("inf"),
            float("-inf"),
            {"not", "json"},
        )
        for value in invalid_values:
            with self.subTest(value=value):
                source = load_fixture()
                source["categorical"]["unsupported"] = value
                with self.assertRaises(ShadowValidationError):
                    capture_v1_artifact(source, shadow_start_payload())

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
    def test_open_helpers_close_descriptors_when_fstat_repeatedly_fails(self):
        from analysis_tools.model_v2 import v1_shadow

        for helper_name in ("regular", "ledger"):
            with self.subTest(helper=helper_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = root / f"{helper_name}.json"
                target.write_bytes(b"{}\n")
                directory_fd = os.open(
                    root,
                    os.O_RDONLY
                    | os.O_DIRECTORY
                    | getattr(os, "O_NOFOLLOW", 0),
                )
                real_open = os.open
                real_fstat = os.fstat
                opened = []

                def record_open(path, flags, *args, dir_fd=None, **kwargs):
                    descriptor = real_open(
                        path, flags, *args, dir_fd=dir_fd, **kwargs
                    )
                    if dir_fd == directory_fd and path == target.name:
                        opened.append(descriptor)
                    return descriptor

                def fail_target_fstat(descriptor):
                    if descriptor in opened:
                        raise OSError("injected fstat failure")
                    return real_fstat(descriptor)

                try:
                    with patch(
                        "analysis_tools.model_v2.v1_shadow.os.open",
                        record_open,
                    ), patch(
                        "analysis_tools.model_v2.v1_shadow.os.fstat",
                        fail_target_fstat,
                    ):
                        for _attempt in range(64):
                            with self.assertRaises(
                                (OSError, ShadowValidationError)
                            ):
                                if helper_name == "regular":
                                    v1_shadow._open_regular_file(
                                        Path(target.name),
                                        directory_fd,
                                        os.O_RDONLY,
                                        "test artifact",
                                    )
                                else:
                                    v1_shadow._open_ledger(
                                        Path(target.name),
                                        directory_fd,
                                        create=False,
                                    )

                    leaked = []
                    for descriptor in set(opened):
                        try:
                            real_fstat(descriptor)
                        except OSError:
                            continue
                        leaked.append(descriptor)
                        os.close(descriptor)
                    self.assertEqual(leaked, [])
                finally:
                    os.close(directory_fd)

    def test_identical_concurrent_enrollment_is_stable_for_one_hundred_rounds(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(
            max_workers=8
        ) as executor:
            root = Path(tmp)
            for round_index in range(100):
                ledger = root / f"round-{round_index}" / "enrollment.jsonl"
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

                rows = list(executor.map(enroll, range(8)))
                self.assertEqual(len(rows), 8)
                self.assertEqual(len(load_enrollment_ledger(ledger)), 1)

    def test_enrollment_retries_transient_create_open_race(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "enrollment.jsonl"
            real_open = os.open
            failures = 3

            def transient_missing(path, flags, *args, dir_fd=None, **kwargs):
                nonlocal failures
                if path == ledger.name and flags & os.O_CREAT and failures:
                    failures -= 1
                    raise FileNotFoundError("injected create/open race")
                return real_open(path, flags, *args, dir_fd=dir_fd, **kwargs)

            with patch(
                "analysis_tools.model_v2.v1_shadow.os.open", transient_missing
            ):
                enroll_shadow_game(
                    v1,
                    v2,
                    shadow_start_payload(),
                    ledger,
                    idempotent=True,
                )

            self.assertEqual(failures, 0)
            self.assertEqual(len(load_enrollment_ledger(ledger)), 1)

    def test_failed_append_rolls_back_before_next_enrollment(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "enrollment.jsonl"
            real_write = os.write
            writes = 0

            def partial_then_fail(descriptor, value):
                nonlocal writes
                writes += 1
                if writes == 1:
                    return real_write(descriptor, value[: len(value) // 2])
                raise OSError("injected append failure")

            with patch(
                "analysis_tools.model_v2.v1_shadow.os.write", partial_then_fail
            ):
                with self.assertRaisesRegex(ShadowValidationError, "append"):
                    enroll_shadow_game(
                        v1,
                        v2,
                        shadow_start_payload(),
                        ledger,
                        idempotent=True,
                    )

            self.assertEqual(ledger.read_bytes(), b"")
            enroll_shadow_game(
                v1,
                v2,
                shadow_start_payload(),
                ledger,
                idempotent=True,
            )
            self.assertEqual(len(load_enrollment_ledger(ledger)), 1)

    def test_post_open_ledger_replacement_never_reports_success(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "enrollment.jsonl"
            displaced = Path(tmp) / "displaced-ledger"
            attacker = b'{"attacker":true}\n'
            ledger.write_bytes(b"")
            real_flock = fcntl.flock
            swapped = False

            def swap_after_lock(descriptor, operation):
                nonlocal swapped
                result = real_flock(descriptor, operation)
                if operation == fcntl.LOCK_EX and not swapped:
                    swapped = True
                    ledger.rename(displaced)
                    ledger.write_bytes(attacker)
                return result

            with patch(
                "analysis_tools.model_v2.v1_shadow.fcntl.flock",
                swap_after_lock,
            ):
                with self.assertRaisesRegex(ShadowValidationError, "replaced"):
                    enroll_shadow_game(
                        v1,
                        v2,
                        shadow_start_payload(),
                        ledger,
                        idempotent=True,
                    )

            self.assertTrue(swapped)
            self.assertEqual(ledger.read_bytes(), attacker)
            self.assertEqual(displaced.read_bytes(), b"")

    def test_ledger_replacement_during_final_directory_fsync_fails_closed(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "enrollment.jsonl"
            displaced = Path(tmp) / "displaced-ledger"
            attacker = b'{"attacker":true}\n'
            real_fsync = os.fsync
            swapped = False

            def swap_after_directory_fsync(descriptor):
                nonlocal swapped
                result = real_fsync(descriptor)
                if (
                    not swapped
                    and stat.S_ISDIR(os.fstat(descriptor).st_mode)
                    and ledger.exists()
                ):
                    swapped = True
                    ledger.rename(displaced)
                    ledger.write_bytes(attacker)
                return result

            with patch(
                "analysis_tools.model_v2.v1_shadow.os.fsync",
                swap_after_directory_fsync,
            ):
                with self.assertRaisesRegex(ShadowValidationError, "replaced"):
                    enroll_shadow_game(
                        v1,
                        v2,
                        shadow_start_payload(),
                        ledger,
                        idempotent=True,
                    )

            self.assertTrue(swapped)
            self.assertEqual(ledger.read_bytes(), attacker)
            self.assertEqual(displaced.read_bytes(), b"")

    def test_rollback_cleanup_failure_still_closes_ledger_descriptors(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "enrollment.jsonl"
            opened = []
            rolled_back = False
            real_open = os.open
            real_ftruncate = os.ftruncate
            real_fsync = os.fsync

            def record_open(*args, **kwargs):
                descriptor = real_open(*args, **kwargs)
                opened.append(descriptor)
                return descriptor

            def fail_append(_descriptor, _value):
                raise OSError("injected append failure")

            def record_rollback(descriptor, size):
                nonlocal rolled_back
                result = real_ftruncate(descriptor, size)
                rolled_back = True
                return result

            def fail_rollback_fsync(descriptor):
                if rolled_back:
                    raise OSError("injected rollback fsync failure")
                return real_fsync(descriptor)

            with patch(
                "analysis_tools.model_v2.v1_shadow.os.open", record_open
            ), patch(
                "analysis_tools.model_v2.v1_shadow.os.write", fail_append
            ), patch(
                "analysis_tools.model_v2.v1_shadow.os.ftruncate",
                record_rollback,
            ), patch(
                "analysis_tools.model_v2.v1_shadow.os.fsync",
                fail_rollback_fsync,
            ):
                with self.assertRaisesRegex(ShadowValidationError, "rollback"):
                    enroll_shadow_game(
                        v1,
                        v2,
                        shadow_start_payload(),
                        ledger,
                        idempotent=True,
                    )

            self.assertTrue(rolled_back)
            for descriptor in set(opened):
                with self.assertRaises(OSError):
                    os.fstat(descriptor)

    def test_existing_rows_require_full_schema_hashes_and_global_unique_game(self):
        v1 = capture_v1_artifact(load_fixture(), shadow_start_payload())
        v2 = v2_payload(v1)
        corruptions = (
            {"schema_version": "shadow-enrollment.v1"},
            {
                "schema_version": "shadow-enrollment.v1",
                "game_id": "OTHER-GAME",
                "v1_artifact_hash": "not-a-hash",
            },
        )
        for row in corruptions:
            with self.subTest(row=row), tempfile.TemporaryDirectory() as tmp:
                ledger = Path(tmp) / "enrollment.jsonl"
                ledger.write_text(json.dumps(row) + "\n", encoding="utf-8")
                with self.assertRaises(ShadowValidationError):
                    enroll_shadow_game(
                        v1,
                        v2,
                        shadow_start_payload(),
                        ledger,
                        idempotent=True,
                    )

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "enrollment.jsonl"
            enroll_shadow_game(v1, v2, shadow_start_payload(), ledger)
            row = json.loads(ledger.read_text(encoding="utf-8"))
            row["game_id"] = "OTHER-GAME"
            encoded = json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
            ledger.write_text(encoded + encoded, encoding="utf-8")

            with self.assertRaisesRegex(ShadowValidationError, "duplicate game"):
                enroll_shadow_game(
                    v1,
                    v2,
                    shadow_start_payload(),
                    ledger,
                    idempotent=True,
                )

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "enrollment.jsonl"
            enroll_shadow_game(v1, v2, shadow_start_payload(), ledger)
            row = json.loads(ledger.read_text(encoding="utf-8"))
            row["game_id"] = "OTHER-GAME"
            row["epoch_pins"]["config_hash"] = "sha256:" + "f" * 64
            ledger.write_text(
                json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ShadowValidationError, "epoch pins"):
                enroll_shadow_game(
                    v1,
                    v2,
                    shadow_start_payload(),
                    ledger,
                    idempotent=True,
                )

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
