import json
import math
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import analysis_tools.visualbaseball_cache as visualbaseball_cache
from analysis_tools.visualbaseball_cache import VisualBaseballCache, main


def _resolved_tmp(path):
    return Path(path).resolve(strict=True)


def _descriptor_path(descriptor):
    if hasattr(visualbaseball_cache.fcntl, "F_GETPATH"):
        raw = visualbaseball_cache.fcntl.fcntl(
            descriptor, visualbaseball_cache.fcntl.F_GETPATH, b"\0" * 1024
        )
        return Path(raw.split(b"\0", 1)[0].decode())
    for root in (Path("/dev/fd"), Path("/proc/self/fd")):
        link = root / str(descriptor)
        try:
            return Path(os.readlink(link))
        except OSError:
            continue
    raise RuntimeError("descriptor paths are unavailable")


class VisualBaseballCacheTest(unittest.TestCase):
    def test_full_response_arrays_preserve_measured_labels_and_actual_opportunities(self):
        fixture_path = Path(__file__).parent / "fixtures" / "model_v2" / "visual_full_responses.json"
        payload = json.loads(fixture_path.read_text(encoding="utf-8"))
        metadata = {
            "game_date": "2026-07-09",
            "phase": "confirmed",
            "game_key": "LG @ HH",
            "fetched_at": "2026-07-09T17:20:00+09:00",
            "source_url": "https://visualbaseball.com/fixture",
            "lineup_version": "fixture-v1",
        }

        row = VisualBaseballCache.normalize_payload(payload, metadata)[0]

        self.assertEqual([item["label"] for item in row["pitch_responses"]], ["forkball", "sweeper", "unknown-spin"])
        self.assertEqual([item["opportunities"] for item in row["pitch_responses"]], [12, 8, 3])
        self.assertEqual([item["label"] for item in row["velocity_responses"]], ["130-139", "140-149", "150+"])
        self.assertEqual([item["opportunities"] for item in row["velocity_responses"]], [10, 14, 5])
        self.assertTrue(all(item["profile_url"].endswith("fixture-batter-01") for item in row["pitch_responses"]))
        self.assertTrue(all(item["fetched_at"] == metadata["fetched_at"] for item in row["velocity_responses"]))
        self.assertEqual(row["pitch_sample"], 23)
        self.assertEqual(row["velocity_sample"], 29)
        self.assertAlmostEqual(row["pitch_type_avg"], (12 * .333 + 8 * .250 + 3 * .667) / 23)

    def test_full_response_arrays_reject_fake_opportunities_or_insane_avg(self):
        metadata = {"game_date": "2026-07-09", "phase": "confirmed", "game_key": "LG @ HH", "fetched_at": "2026-07-09T17:20:00+09:00", "source_url": "https://visualbaseball.com/fixture"}
        invalid_rows = [
            {"hitter": "Fixture", "stuffStats": [{"stuff": "forkball", "total": 12.5, "avg": .300}]},
            {"hitter": "Fixture", "stuffStats": [{"stuff": "forkball", "total": -1, "avg": .300}]},
            {"hitter": "Fixture", "stuffStats": [{"stuff": "forkball", "total": 10, "avg": 1.2}]},
            {"hitter": "Fixture", "velocityAvg": [{"label": "140-149", "abs": "season PA", "avg": .300}]},
        ]
        for raw in invalid_rows:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                VisualBaseballCache.normalize_payload({"batters": [raw]}, metadata)

    def test_falsey_explicit_response_arrays_are_malformed_but_none_is_empty(self):
        metadata = {"game_date": "2026-07-09", "phase": "confirmed", "game_key": "LG @ HH", "fetched_at": "2026-07-09T17:20:00+09:00", "source_url": "https://visualbaseball.com/fixture"}
        for field in ("pitch_responses", "stuffStats", "velocity_responses", "velocityAvg"):
            for value in ({}, "", 0, False):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "array"):
                    VisualBaseballCache.normalize_payload({"batters": [{"hitter": "Fixture", field: value}]}, metadata)

        row = VisualBaseballCache.normalize_payload({"batters": [{"hitter": "Fixture", "pitch_responses": None, "stuffStats": None, "velocity_responses": None, "velocityAvg": None}]}, metadata)[0]
        self.assertEqual(row["pitch_responses"], [])
        self.assertEqual(row["velocity_responses"], [])

    def test_legacy_scalars_and_samples_are_strict_actual_opportunity_values(self):
        metadata = {"game_date": "2026-07-09", "phase": "confirmed", "game_key": "LG @ HH", "fetched_at": "2026-07-09T17:20:00+09:00", "source_url": "https://visualbaseball.com/fixture"}
        invalid_scalars = [True, "0.300", -0.01, 1.01, math.nan, math.inf, -math.inf]
        invalid_samples = [True, "12", -1, 1.5]
        for field in ("pitch_type_avg", "velocity_avg"):
            for value in invalid_scalars:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    VisualBaseballCache.normalize_payload({"batters": [{"hitter": "Fixture", field: value}]}, metadata)
        for field in ("pitch_sample", "velocity_sample"):
            for value in invalid_samples:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    VisualBaseballCache.normalize_payload({"batters": [{"hitter": "Fixture", field: value}]}, metadata)

        row = VisualBaseballCache.normalize_payload({"batters": [{"hitter": "Fixture", "pitch_type_avg": None, "velocity_avg": None, "pitch_sample": None, "velocity_sample": None, "pitch_pa": 999, "velocity_pa": 888}]}, metadata)[0]
        self.assertIsNone(row["pitch_type_avg"])
        self.assertIsNone(row["velocity_avg"])
        self.assertIsNone(row["pitch_sample"])
        self.assertIsNone(row["velocity_sample"])

    def test_save_snapshot_writes_raw_normalized_and_manifest(self):
        payload = {
            "batters": [
                {
                    "team": "KT",
                    "lineup_slot": 1,
                    "hitter": "최원준",
                    "pitcher": "김민준",
                    "pitch_type_avg": 0.324,
                    "velocity_avg": 0.296,
                    "pitch_sample": 83,
                    "velocity_sample": 79,
                },
                {
                    "team": "SSG",
                    "lineup_slot": 3,
                    "hitter": "최정",
                    "pitcher": "사우어",
                    "pitch_type_avg": 0.281,
                    "velocity_avg": 0.274,
                    "pitch_sample": 101,
                    "velocity_sample": 95,
                },
            ]
        }

        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            paths = cache.save_snapshot(
                game_date="2026-06-25",
                phase="final",
                game_key="SSG @ KT",
                payload=payload,
                fetched_at="2026-06-25T17:18:00+09:00",
                source_url="https://visualbaseball.com/",
                lineup_version="confirmed-lineup",
            )

            self.assertTrue(paths.raw_path.exists())
            self.assertTrue(paths.normalized_path.exists())
            self.assertTrue(paths.manifest_path.exists())

            raw = json.loads(paths.raw_path.read_text(encoding="utf-8"))
            self.assertEqual(raw["metadata"]["game_date"], "2026-06-25")
            self.assertEqual(raw["metadata"]["phase"], "final")
            self.assertEqual(raw["metadata"]["game_key"], "SSG @ KT")
            self.assertEqual(raw["payload"], payload)

            rows = [
                json.loads(line)
                for line in paths.normalized_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["hitter"], "최원준")
            self.assertEqual(rows[0]["pitch_type_avg"], 0.324)
            self.assertEqual(rows[0]["snapshot_phase"], "final")

            manifest_rows = [
                json.loads(line)
                for line in paths.manifest_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(manifest_rows), 1)
            self.assertEqual(manifest_rows[0]["raw_path"], str(paths.raw_path))

    def test_validation_failure_leaves_no_partial_snapshot_and_retry_succeeds(self):
        invalid = {"batters": [{"hitter": "Fixture", "stuffStats": [{"stuff": "forkball", "total": -1, "avg": 0.3}]}]}
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            with self.assertRaises(ValueError):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload=invalid, fetched_at="2026-06-25T17:00:00+09:00")
            self.assertEqual([path for path in _resolved_tmp(tmp).rglob("*") if path.is_file()], [])

            paths = cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")

            self.assertTrue(paths.raw_path.exists())
            self.assertTrue(paths.normalized_path.exists())
            self.assertEqual(len(cache.manifest_records(game_date="2026-06-25")), 1)

    def test_publication_failure_cleans_uncommitted_files_and_retry_succeeds(self):
        payload = {"batters": [{"hitter": "Fixture"}]}
        real_replace = os.replace
        replace_count = 0

        def fail_second_replace(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
            nonlocal replace_count
            replace_count += 1
            if replace_count == 2:
                raise OSError("injected normalized publication failure")
            return real_replace(
                source,
                destination,
                src_dir_fd=src_dir_fd,
                dst_dir_fd=dst_dir_fd,
            )

        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            with patch("analysis_tools.visualbaseball_cache.os.replace", side_effect=fail_second_replace):
                with self.assertRaisesRegex(OSError, "injected"):
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload=payload, fetched_at="2026-06-25T17:00:00+09:00")
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            self.assertFalse(paths.raw_path.exists())
            self.assertFalse(paths.normalized_path.exists())
            self.assertEqual(cache.manifest_records(game_date="2026-06-25"), [])

            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload=payload, fetched_at="2026-06-25T17:00:00+09:00")
            self.assertEqual(len(cache.manifest_records(game_date="2026-06-25")), 1)

    def test_temp_staging_failure_removes_earlier_temp_file(self):
        payload = {"batters": [{"hitter": "Fixture"}]}
        real_write_temp = visualbaseball_cache._write_temp
        call_count = 0

        def fail_second_temp(directory_fd, destination_leaf, data):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise OSError("injected temp staging failure")
            return real_write_temp(directory_fd, destination_leaf, data)

        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            with patch("analysis_tools.visualbaseball_cache._write_temp", side_effect=fail_second_temp):
                with self.assertRaisesRegex(OSError, "staging"):
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload=payload, fetched_at="2026-06-25T17:00:00+09:00")

            artifacts = [path for path in _resolved_tmp(tmp).rglob("*") if path.is_file() and not path.name.endswith(".lock")]
            self.assertEqual(artifacts, [])

    def test_uncommitted_orphan_is_recovered_but_committed_snapshot_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            paths.raw_path.parent.mkdir(parents=True)
            paths.raw_path.write_text("orphan", encoding="utf-8")

            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Recovered"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            committed = paths.raw_path.read_bytes()
            with self.assertRaises(FileExistsError):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Other"}]}, fetched_at="2026-06-25T17:01:00+09:00")
            self.assertEqual(paths.raw_path.read_bytes(), committed)
            self.assertEqual(len(cache.manifest_records(game_date="2026-06-25")), 1)

    def test_save_rejects_damaged_committed_snapshot_as_integrity_failure(self):
        damage_cases = (
            "raw_missing",
            "normalized_missing",
            "raw_hash_mismatch",
            "row_count_mismatch",
            "raw_identity_mismatch",
            "normalized_identity_mismatch",
            "duplicate_logical_commit",
        )
        for damage in damage_cases:
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                cache = VisualBaseballCache(_resolved_tmp(tmp))
                paths = cache.save_snapshot(
                    game_date="2026-06-25",
                    phase="final",
                    game_key="LG @ HH",
                    payload={"batters": [{"hitter": "Original"}]},
                    fetched_at="2026-06-25T17:00:00+09:00",
                )
                if damage == "raw_missing":
                    paths.raw_path.unlink()
                elif damage == "normalized_missing":
                    paths.normalized_path.unlink()
                elif damage == "raw_hash_mismatch":
                    paths.raw_path.write_bytes(b'{"tampered": true}\n')
                elif damage in ("row_count_mismatch", "duplicate_logical_commit"):
                    records = cache.manifest_records(game_date="2026-06-25")
                    if damage == "row_count_mismatch":
                        records[0]["row_count"] += 1
                    else:
                        records.append(dict(records[0]))
                    paths.manifest_path.write_text(
                        "".join(
                            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
                            for record in records
                        ),
                        encoding="utf-8",
                    )
                elif damage == "raw_identity_mismatch":
                    raw = json.loads(paths.raw_path.read_text(encoding="utf-8"))
                    raw["metadata"]["game_key"] = "KT @ LT"
                    raw_bytes = (
                        json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
                    ).encode("utf-8")
                    paths.raw_path.write_bytes(raw_bytes)
                    records = cache.manifest_records(game_date="2026-06-25")
                    records[0]["raw_sha256"] = visualbaseball_cache.hashlib.sha256(
                        raw_bytes
                    ).hexdigest()
                    paths.manifest_path.write_text(
                        "".join(json.dumps(record, sort_keys=True) + "\n" for record in records),
                        encoding="utf-8",
                    )
                else:
                    normalized = json.loads(paths.normalized_path.read_text(encoding="utf-8"))
                    normalized["game_key"] = "KT @ LT"
                    normalized_bytes = (
                        json.dumps(normalized, ensure_ascii=False, sort_keys=True) + "\n"
                    ).encode("utf-8")
                    paths.normalized_path.write_bytes(normalized_bytes)
                    records = cache.manifest_records(game_date="2026-06-25")
                    records[0]["normalized_sha256"] = visualbaseball_cache.hashlib.sha256(
                        normalized_bytes
                    ).hexdigest()
                    paths.manifest_path.write_text(
                        "".join(json.dumps(record, sort_keys=True) + "\n" for record in records),
                        encoding="utf-8",
                    )

                with self.assertRaises(
                    visualbaseball_cache.VisualBaseballCacheIntegrityError
                ) as caught:
                    cache.save_snapshot(
                        game_date="2026-06-25",
                        phase="final",
                        game_key="LG @ HH",
                        payload={"batters": [{"hitter": "Replacement"}]},
                        fetched_at="2026-06-25T17:01:00+09:00",
                    )
                self.assertNotIsInstance(caught.exception, FileExistsError)

    def test_overwrite_repairs_damaged_commit_and_preserves_unrelated_commit(self):
        damage_cases = (
            "raw_missing",
            "normalized_missing",
            "raw_hash_mismatch",
            "row_count_mismatch",
            "raw_identity_mismatch",
            "normalized_identity_mismatch",
            "duplicate_logical_commit",
        )
        for damage in damage_cases:
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                cache = VisualBaseballCache(_resolved_tmp(tmp))
                target = cache.save_snapshot(
                    game_date="2026-06-25",
                    phase="final",
                    game_key="LG @ HH",
                    payload={"batters": [{"hitter": "Original"}]},
                    fetched_at="2026-06-25T17:00:00+09:00",
                )
                unrelated = cache.save_snapshot(
                    game_date="2026-06-25",
                    phase="final",
                    game_key="KT @ LT",
                    payload={"batters": [{"hitter": "Unrelated"}]},
                    fetched_at="2026-06-25T17:00:00+09:00",
                )
                unrelated_raw = unrelated.raw_path.read_bytes()
                unrelated_normalized = unrelated.normalized_path.read_bytes()
                records = cache.manifest_records(game_date="2026-06-25")
                target_record = next(
                    record for record in records if record["raw_path"] == str(target.raw_path)
                )
                if damage == "raw_missing":
                    target.raw_path.unlink()
                elif damage == "normalized_missing":
                    target.normalized_path.unlink()
                elif damage == "raw_hash_mismatch":
                    target.raw_path.write_bytes(b'{"tampered": true}\n')
                elif damage == "row_count_mismatch":
                    target_record["row_count"] += 1
                    target.manifest_path.write_text(
                        "".join(
                            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
                            for record in records
                        ),
                        encoding="utf-8",
                    )
                elif damage == "raw_identity_mismatch":
                    raw = json.loads(target.raw_path.read_text(encoding="utf-8"))
                    raw["metadata"]["game_key"] = "KT @ LT"
                    raw_bytes = (
                        json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
                    ).encode("utf-8")
                    target.raw_path.write_bytes(raw_bytes)
                    target_record["raw_sha256"] = visualbaseball_cache.hashlib.sha256(
                        raw_bytes
                    ).hexdigest()
                    target.manifest_path.write_text(
                        "".join(json.dumps(record, sort_keys=True) + "\n" for record in records),
                        encoding="utf-8",
                    )
                elif damage == "normalized_identity_mismatch":
                    normalized = json.loads(target.normalized_path.read_text(encoding="utf-8"))
                    normalized["game_key"] = "KT @ LT"
                    normalized_bytes = (
                        json.dumps(normalized, ensure_ascii=False, sort_keys=True) + "\n"
                    ).encode("utf-8")
                    target.normalized_path.write_bytes(normalized_bytes)
                    target_record["normalized_sha256"] = visualbaseball_cache.hashlib.sha256(
                        normalized_bytes
                    ).hexdigest()
                    target.manifest_path.write_text(
                        "".join(json.dumps(record, sort_keys=True) + "\n" for record in records),
                        encoding="utf-8",
                    )
                else:
                    target.manifest_path.write_text(
                        "".join(
                            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
                            for record in (*records, dict(target_record))
                        ),
                        encoding="utf-8",
                    )

                repaired = cache.save_snapshot(
                    game_date="2026-06-25",
                    phase="final",
                    game_key="LG @ HH",
                    payload={"batters": [{"hitter": "Repaired"}]},
                    fetched_at="2026-06-25T17:02:00+09:00",
                    overwrite=True,
                )

                snapshot = cache.load_snapshot(
                    game_date="2026-06-25", phase="final", game_key="LG @ HH"
                )
                repaired_records = cache.manifest_records(game_date="2026-06-25")
                self.assertEqual(snapshot["payload"]["batters"][0]["hitter"], "Repaired")
                self.assertEqual(len(repaired_records), 2)
                self.assertEqual(
                    sum(record["raw_path"] == str(repaired.raw_path) for record in repaired_records),
                    1,
                )
                self.assertEqual(unrelated.raw_path.read_bytes(), unrelated_raw)
                self.assertEqual(unrelated.normalized_path.read_bytes(), unrelated_normalized)

    def test_concurrent_visual_writers_publish_one_complete_commit(self):
        original_normalize = VisualBaseballCache.normalize_payload
        barrier = threading.Barrier(2)

        def synchronized_normalize(payload, metadata):
            rows = original_normalize(payload, metadata)
            barrier.wait(timeout=5)
            return rows

        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))

            def save():
                try:
                    return cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
                except Exception as error:
                    return error

            with patch.object(VisualBaseballCache, "normalize_payload", side_effect=synchronized_normalize):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(lambda _: save(), range(2)))

            self.assertEqual(sum(not isinstance(result, Exception) for result in results), 1)
            self.assertEqual(sum(isinstance(result, FileExistsError) for result in results), 1)
            self.assertEqual(len(cache.manifest_records(game_date="2026-06-25")), 1)
            snapshot = cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            self.assertEqual(snapshot["payload"]["batters"][0]["hitter"], "Fixture")

    def test_reader_blocks_until_manifest_commits_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            paths = cache.save_snapshot(
                game_date="2026-06-25",
                phase="final",
                game_key="LG @ HH",
                payload={"batters": [{"hitter": "Old"}]},
                fetched_at="2026-06-25T17:00:00+09:00",
            )
            raw_published = threading.Event()
            release_writer = threading.Event()
            reader_finished = threading.Event()
            real_replace = os.replace

            def pause_after_raw(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
                result = real_replace(
                    source,
                    destination,
                    src_dir_fd=src_dir_fd,
                    dst_dir_fd=dst_dir_fd,
                )
                if destination == paths.raw_path.name and _descriptor_path(dst_dir_fd) == paths.raw_path.parent:
                    raw_published.set()
                    if not release_writer.wait(timeout=5):
                        raise TimeoutError("reader/writer synchronization timed out")
                return result

            def load():
                try:
                    return cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")
                finally:
                    reader_finished.set()

            with patch("analysis_tools.visualbaseball_cache.os.replace", side_effect=pause_after_raw):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    writer = pool.submit(
                        cache.save_snapshot,
                        game_date="2026-06-25",
                        phase="final",
                        game_key="LG @ HH",
                        payload={"batters": [{"hitter": "New"}]},
                        fetched_at="2026-06-25T17:01:00+09:00",
                        overwrite=True,
                    )
                    self.assertTrue(raw_published.wait(timeout=5))
                    reader = pool.submit(load)
                    try:
                        self.assertFalse(reader_finished.wait(timeout=0.1))
                    finally:
                        release_writer.set()
                    writer.result(timeout=5)
                    snapshot = reader.result(timeout=5)

            self.assertEqual(snapshot["payload"]["batters"][0]["hitter"], "New")

    def test_load_snapshot_rejects_uncommitted_missing_and_hash_tampered_artifacts(self):
        integrity_error = getattr(visualbaseball_cache, "VisualBaseballCacheIntegrityError", RuntimeError)
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            paths.raw_path.parent.mkdir(parents=True)
            paths.raw_path.write_text('{"payload": {}}\n', encoding="utf-8")
            with self.assertRaises(integrity_error):
                cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")

        for damage in ("normalized_missing", "raw_tampered", "manifest_hash_tampered"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                cache = VisualBaseballCache(_resolved_tmp(tmp))
                paths = cache.save_snapshot(
                    game_date="2026-06-25",
                    phase="final",
                    game_key="LG @ HH",
                    payload={"batters": [{"hitter": "Fixture"}]},
                    fetched_at="2026-06-25T17:00:00+09:00",
                )
                if damage == "normalized_missing":
                    paths.normalized_path.unlink()
                elif damage == "raw_tampered":
                    paths.raw_path.write_text('{"payload": {"tampered": true}}\n', encoding="utf-8")
                else:
                    records = cache.manifest_records(game_date="2026-06-25")
                    records[0]["raw_sha256"] = "0" * 64
                    paths.manifest_path.write_text(
                        "".join(json.dumps(record, sort_keys=True) + "\n" for record in records),
                        encoding="utf-8",
                    )
                with self.assertRaises(integrity_error):
                    cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")

    def test_overwrite_replaces_unique_manifest_entry_and_preserves_unrelated_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "First"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="KT @ LT", payload={"batters": [{"hitter": "Unrelated"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Second"}]}, fetched_at="2026-06-25T17:01:00+09:00", overwrite=True)
            paths = cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Latest"}]}, fetched_at="2026-06-25T17:02:00+09:00", overwrite=True)

            records = cache.manifest_records(game_date="2026-06-25")
            matching = [record for record in records if record["raw_path"] == str(paths.raw_path)]
            snapshot = cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")

            self.assertEqual(len(records), 2)
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0]["raw_sha256"], visualbaseball_cache.hashlib.sha256(paths.raw_path.read_bytes()).hexdigest())
            self.assertEqual(matching[0]["normalized_sha256"], visualbaseball_cache.hashlib.sha256(paths.normalized_path.read_bytes()).hexdigest())
            self.assertEqual(snapshot["payload"]["batters"][0]["hitter"], "Latest")

    def test_manifest_parser_enforces_total_line_and_row_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            paths = cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            manifest_size = paths.manifest_path.stat().st_size
            with patch.object(visualbaseball_cache, "MAX_MANIFEST_BYTES", manifest_size - 1, create=True):
                with self.assertRaisesRegex(visualbaseball_cache.VisualBaseballCacheIntegrityError, "total"):
                    cache.manifest_records(game_date="2026-06-25")
            with patch.object(visualbaseball_cache, "MAX_MANIFEST_LINE_BYTES", manifest_size - 1, create=True):
                with self.assertRaisesRegex(visualbaseball_cache.VisualBaseballCacheIntegrityError, "line"):
                    cache.manifest_records(game_date="2026-06-25")

            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="KT @ LT", payload={"batters": [{"hitter": "Other"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            with patch.object(visualbaseball_cache, "MAX_MANIFEST_ROWS", 1, create=True):
                with self.assertRaisesRegex(visualbaseball_cache.VisualBaseballCacheIntegrityError, "rows"):
                    cache.manifest_records(game_date="2026-06-25")

    def test_save_captures_rollback_manifest_through_bounded_stream_parser(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            cache.save_snapshot(
                game_date="2026-06-25",
                phase="final",
                game_key="LG @ HH",
                payload={"batters": [{"hitter": "Fixture"}]},
                fetched_at="2026-06-25T17:00:00+09:00",
            )
            real_read = visualbaseball_cache._read_bytes_at

            def reject_unbounded_manifest_read(directory_fd, leaf, label):
                if leaf == "manifest.jsonl":
                    raise AssertionError("manifest bypassed bounded streaming parser")
                return real_read(directory_fd, leaf, label)

            with patch.object(
                visualbaseball_cache,
                "_read_bytes_at",
                side_effect=reject_unbounded_manifest_read,
            ):
                with self.assertRaises(FileExistsError):
                    cache.save_snapshot(
                        game_date="2026-06-25",
                        phase="final",
                        game_key="LG @ HH",
                        payload={"batters": [{"hitter": "Other"}]},
                        fetched_at="2026-06-25T17:01:00+09:00",
                    )

    def test_manifest_parser_rejects_ambiguous_or_malformed_rows_in_readers_and_writer(self):
        corruptions = {}
        with tempfile.TemporaryDirectory() as seed_tmp:
            seed = VisualBaseballCache(_resolved_tmp(seed_tmp))
            seed_paths = seed.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            valid_line = seed_paths.manifest_path.read_bytes()
            record = json.loads(valid_line)
        duplicate_key = b'{"game_date":"1900-01-01",' + valid_line.lstrip()[1:]
        unknown_field = {**record, "unexpected": True}
        invalid_type = {**record, "row_count": True}
        corruptions.update({
            "duplicate key": duplicate_key,
            "duplicate logical": valid_line + valid_line,
            "malformed UTF-8": b"\xff\n",
            "malformed JSON": b"not-json\n",
            "blank row": valid_line + b"\n",
            "unknown fields": (json.dumps(unknown_field, sort_keys=True) + "\n").encode(),
            "invalid types": (json.dumps(invalid_type, sort_keys=True) + "\n").encode(),
        })

        for name, corrupt_bytes in corruptions.items():
            with self.subTest(corruption=name), tempfile.TemporaryDirectory() as tmp:
                cache = VisualBaseballCache(_resolved_tmp(tmp))
                paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
                paths.manifest_path.parent.mkdir(parents=True)
                paths.manifest_path.write_bytes(corrupt_bytes)
                with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                    cache.manifest_records(game_date="2026-06-25")
                with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="KT @ LT", payload={"batters": [{"hitter": "Other"}]}, fetched_at="2026-06-25T17:00:00+09:00")

    def test_manifest_parser_accepts_large_bounded_manifest_and_preserves_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            paths = cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="Seed", payload={"batters": []}, fetched_at="2026-06-25T17:00:00+09:00")
            seed = cache.manifest_records(game_date="2026-06-25")[0]
            records = []
            for index in range(200):
                game_key = f"Fixture {index:03d}"
                safe_key = cache.safe_game_key(game_key)
                records.append({
                    **seed,
                    "game_key": game_key,
                    "safe_game_key": safe_key,
                    "raw_path": str(_resolved_tmp(tmp) / "2026-06-25" / "final" / "raw" / f"{safe_key}.json"),
                    "normalized_path": str(_resolved_tmp(tmp) / "2026-06-25" / "final" / "normalized" / f"{safe_key}.jsonl"),
                })
            paths.manifest_path.write_text("".join(json.dumps(record, sort_keys=True) + "\n" for record in records), encoding="utf-8")

            parsed = cache.manifest_records(game_date="2026-06-25")

            self.assertEqual(len(parsed), 200)
            self.assertEqual([record["game_key"] for record in parsed], [record["game_key"] for record in records])

    def test_snapshot_publication_fsyncs_data_directories_before_manifest_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            paths.raw_path.parent.mkdir(parents=True)
            paths.normalized_path.parent.mkdir(parents=True)
            paths.manifest_path.with_name(".manifest.jsonl.lock").write_bytes(b"")
            events = []
            real_replace = os.replace

            def tracked_replace(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
                directory = _descriptor_path(dst_dir_fd)
                if directory == paths.raw_path.parent and destination == paths.raw_path.name:
                    events.append("replace:raw")
                elif directory == paths.normalized_path.parent and destination == paths.normalized_path.name:
                    events.append("replace:normalized")
                elif directory == paths.manifest_path.parent and destination == paths.manifest_path.name:
                    events.append("replace:manifest")
                return real_replace(
                    source,
                    destination,
                    src_dir_fd=src_dir_fd,
                    dst_dir_fd=dst_dir_fd,
                )

            def tracked_directory_fsync(descriptor):
                path = _descriptor_path(descriptor)
                if path == paths.raw_path.parent:
                    events.append("dir_fsync:raw")
                elif path == paths.normalized_path.parent:
                    events.append("dir_fsync:normalized")
                elif path == paths.manifest_path.parent:
                    events.append("dir_fsync:manifest")

            with patch("analysis_tools.visualbaseball_cache.os.fsync", side_effect=lambda descriptor: events.append("file_fsync")), patch("analysis_tools.visualbaseball_cache.os.replace", side_effect=tracked_replace), patch.object(visualbaseball_cache, "_fsync_fd", side_effect=tracked_directory_fsync):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")

            self.assertEqual(events, [
                "file_fsync",
                "file_fsync",
                "replace:raw",
                "replace:normalized",
                "dir_fsync:raw",
                "dir_fsync:normalized",
                "file_fsync",
                "replace:manifest",
                "dir_fsync:manifest",
            ])

    def test_fresh_hierarchy_creation_is_parent_fsynced_before_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = _resolved_tmp(tmp)
            root = parent / "visual-cache"
            cache = VisualBaseballCache(root)
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            events = []
            real_mkdir = os.mkdir
            real_replace = os.replace

            def tracked_mkdir(path, mode=0o777, *, dir_fd=None):
                result = real_mkdir(path, mode, dir_fd=dir_fd)
                events.append(f"mkdir:{_descriptor_path(dir_fd) / path}")
                return result

            def tracked_replace(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
                directory = _descriptor_path(dst_dir_fd)
                if directory == paths.raw_path.parent and destination == paths.raw_path.name:
                    events.append("replace:raw")
                elif directory == paths.normalized_path.parent and destination == paths.normalized_path.name:
                    events.append("replace:normalized")
                elif directory == paths.manifest_path.parent and destination == paths.manifest_path.name:
                    events.append("replace:manifest")
                return real_replace(
                    source,
                    destination,
                    src_dir_fd=src_dir_fd,
                    dst_dir_fd=dst_dir_fd,
                )

            with patch("analysis_tools.visualbaseball_cache.os.mkdir", side_effect=tracked_mkdir), patch("analysis_tools.visualbaseball_cache.os.replace", side_effect=tracked_replace), patch.object(visualbaseball_cache, "_fsync_fd", side_effect=lambda descriptor: events.append(f"fsync:{_descriptor_path(descriptor)}")):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")

            self.assertEqual(events, [
                f"mkdir:{root}",
                f"fsync:{parent}",
                f"mkdir:{root / '2026-06-25'}",
                f"fsync:{root}",
                f"fsync:{root / '2026-06-25'}",
                f"mkdir:{root / '2026-06-25' / 'final'}",
                f"fsync:{root / '2026-06-25'}",
                f"mkdir:{paths.raw_path.parent}",
                f"fsync:{root / '2026-06-25' / 'final'}",
                f"mkdir:{paths.normalized_path.parent}",
                f"fsync:{root / '2026-06-25' / 'final'}",
                "replace:raw",
                "replace:normalized",
                f"fsync:{paths.raw_path.parent}",
                f"fsync:{paths.normalized_path.parent}",
                "replace:manifest",
                f"fsync:{paths.manifest_path.parent}",
            ])

    def test_partial_hierarchy_syncs_only_new_directory_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _resolved_tmp(tmp) / "visual-cache"
            game_date_root = root / "2026-06-25"
            game_date_root.mkdir(parents=True)
            (game_date_root / ".manifest.jsonl.lock").write_bytes(b"")
            cache = VisualBaseballCache(root)
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            events = []
            real_mkdir = os.mkdir

            def tracked_mkdir(path, mode=0o777, *, dir_fd=None):
                result = real_mkdir(path, mode, dir_fd=dir_fd)
                events.append(f"mkdir:{_descriptor_path(dir_fd) / path}")
                return result

            with patch("analysis_tools.visualbaseball_cache.os.mkdir", side_effect=tracked_mkdir), patch.object(visualbaseball_cache, "_fsync_fd", side_effect=lambda descriptor: events.append(f"fsync:{_descriptor_path(descriptor)}")):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")

            phase_root = game_date_root / "final"
            self.assertEqual(events[:6], [
                f"mkdir:{phase_root}",
                f"fsync:{game_date_root}",
                f"mkdir:{paths.raw_path.parent}",
                f"fsync:{phase_root}",
                f"mkdir:{paths.normalized_path.parent}",
                f"fsync:{phase_root}",
            ])

            mkdir_calls = []
            with patch("analysis_tools.visualbaseball_cache.os.mkdir", side_effect=lambda path, mode=0o777, dir_fd=None: mkdir_calls.append(_descriptor_path(dir_fd) / path) or real_mkdir(path, mode, dir_fd=dir_fd)):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="KT @ LT", payload={"batters": [{"hitter": "Other"}]}, fetched_at="2026-06-25T17:01:00+09:00")
            self.assertEqual(mkdir_calls, [])

    def test_directory_fsync_failure_prevents_manifest_commit_and_retry_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = _resolved_tmp(tmp)
            root = parent / "visual-cache"
            cache = VisualBaseballCache(root)
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            real_sync = visualbaseball_cache._fsync_fd
            failed = False

            def fail_first_parent_sync(descriptor):
                nonlocal failed
                if _descriptor_path(descriptor) == parent and not failed:
                    failed = True
                    raise visualbaseball_cache.VisualBaseballCacheDurabilityError(
                        "injected directory creation fsync failure"
                    )
                return real_sync(descriptor)

            with patch.object(visualbaseball_cache, "_fsync_fd", side_effect=fail_first_parent_sync):
                with self.assertRaisesRegex(visualbaseball_cache.VisualBaseballCacheDurabilityError, "injected"):
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "First"}]}, fetched_at="2026-06-25T17:00:00+09:00")

            self.assertFalse(paths.manifest_path.exists())
            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Recovered"}]}, fetched_at="2026-06-25T17:01:00+09:00")
            snapshot = cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            self.assertEqual(snapshot["payload"]["batters"][0]["hitter"], "Recovered")

    def test_directory_creation_race_accepts_real_directory_and_rejects_impostors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _resolved_tmp(tmp) / "raced-cache"
            cache = VisualBaseballCache(root)
            real_mkdir = os.mkdir
            raced = False

            def race_root_creation(path, mode=0o777, *, dir_fd=None):
                nonlocal raced
                if _descriptor_path(dir_fd) / path == root and not raced:
                    raced = True
                    real_mkdir(path, mode, dir_fd=dir_fd)
                    raise FileExistsError(path)
                return real_mkdir(path, mode, dir_fd=dir_fd)

            with patch("analysis_tools.visualbaseball_cache.os.mkdir", side_effect=race_root_creation):
                paths = cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            self.assertTrue(paths.manifest_path.is_file())

        for kind in ("symlink", "file"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = _resolved_tmp(tmp) / "visual-cache"
                if kind == "symlink":
                    target = _resolved_tmp(tmp) / "target"
                    target.mkdir()
                    root.symlink_to(target, target_is_directory=True)
                else:
                    root.write_text("not a directory", encoding="utf-8")
                cache = VisualBaseballCache(root)
                caught = None
                try:
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
                except Exception as error:
                    caught = error
                self.assertIsInstance(caught, visualbaseball_cache.VisualBaseballCacheIntegrityError)
                self.assertIn("real directory", str(caught))

    def test_raced_directory_fsync_failure_persists_retained_entry_before_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = _resolved_tmp(tmp)
            root = parent / "raced-cache"
            cache = VisualBaseballCache(root)
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            real_mkdir = os.mkdir
            real_sync = visualbaseball_cache._fsync_fd
            raced = False
            parent_syncs = 0

            def race_root_creation(path, mode=0o777, *, dir_fd=None):
                nonlocal raced
                if _descriptor_path(dir_fd) / path == root and not raced:
                    raced = True
                    real_mkdir(path, mode, dir_fd=dir_fd)
                    raise FileExistsError(path)
                return real_mkdir(path, mode, dir_fd=dir_fd)

            def fail_first_parent_sync(descriptor):
                nonlocal parent_syncs
                if _descriptor_path(descriptor) == parent:
                    parent_syncs += 1
                    if parent_syncs == 1:
                        raise visualbaseball_cache.VisualBaseballCacheDurabilityError(
                            "injected raced-directory fsync failure"
                        )
                return real_sync(descriptor)

            with patch("analysis_tools.visualbaseball_cache.os.mkdir", side_effect=race_root_creation), patch.object(visualbaseball_cache, "_fsync_fd", side_effect=fail_first_parent_sync):
                with self.assertRaisesRegex(visualbaseball_cache.VisualBaseballCacheDurabilityError, "injected"):
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "First"}]}, fetched_at="2026-06-25T17:00:00+09:00")

            self.assertGreaterEqual(parent_syncs, 2)
            self.assertFalse(paths.manifest_path.exists())
            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Recovered"}]}, fetched_at="2026-06-25T17:01:00+09:00")
            self.assertTrue(paths.manifest_path.is_file())

    def test_unsafe_cache_path_components_are_rejected(self):
        cases = (
            ("root dot-dot", lambda base: (base / "cache" / ".." / "escape", "2026-06-25", "final")),
            ("root repeated separator", lambda base: (f"{base}/cache//nested", "2026-06-25", "final")),
            ("root trailing separator", lambda base: (f"{base}/cache/", "2026-06-25", "final")),
            ("date dot-dot", lambda base: (base / "cache", "../escape", "final")),
            ("date empty", lambda base: (base / "cache", "", "final")),
            ("phase dot-dot", lambda base: (base / "cache", "2026-06-25", "../escape")),
            ("phase dot", lambda base: (base / "cache", "2026-06-25", ".")),
            ("phase empty", lambda base: (base / "cache", "2026-06-25", "")),
        )
        for name, make_case in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root, game_date, phase = make_case(_resolved_tmp(tmp))
                cache = VisualBaseballCache(root)
                caught = None
                try:
                    cache.save_snapshot(game_date=game_date, phase=phase, game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
                except Exception as error:
                    caught = error
                self.assertIsInstance(caught, visualbaseball_cache.VisualBaseballCacheIntegrityError)
                self.assertEqual(
                    [path for path in _resolved_tmp(tmp).rglob("manifest.jsonl")],
                    [],
                )

    def test_symlink_at_any_managed_directory_level_is_rejected_without_target_writes(self):
        for level in ("root", "date", "phase", "raw", "normalized"):
            with self.subTest(level=level), tempfile.TemporaryDirectory() as tmp:
                base = _resolved_tmp(tmp)
                outside = base / "outside"
                outside.mkdir()
                root = base / "cache"
                if level == "root":
                    (outside / "cache").mkdir()
                    link = base / "root-link"
                    link.symlink_to(outside, target_is_directory=True)
                    root = link / "cache"
                else:
                    root.mkdir()
                    date_root = root / "2026-06-25"
                    if level == "date":
                        date_root.symlink_to(outside, target_is_directory=True)
                    else:
                        date_root.mkdir()
                        phase_root = date_root / "final"
                        if level == "phase":
                            (outside / "raw").mkdir()
                            (outside / "normalized").mkdir()
                            phase_root.symlink_to(outside, target_is_directory=True)
                        else:
                            phase_root.mkdir()
                            (phase_root / ("normalized" if level == "raw" else "raw")).mkdir()
                            (phase_root / level).symlink_to(outside, target_is_directory=True)

                cache = VisualBaseballCache(root)
                with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")

                self.assertEqual(
                    [path for path in outside.rglob("*") if path.is_file()],
                    [],
                )

    def test_symlinked_lock_and_manifest_leaves_are_rejected_without_target_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _resolved_tmp(tmp) / "cache"
            date_root = root / "2026-06-25"
            date_root.mkdir(parents=True)
            lock_target = _resolved_tmp(tmp) / "lock-target"
            lock_target.write_bytes(b"lock sentinel")
            (date_root / ".manifest.jsonl.lock").symlink_to(lock_target)
            cache = VisualBaseballCache(root)

            with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                cache.manifest_records(game_date="2026-06-25")
            with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            self.assertEqual(lock_target.read_bytes(), b"lock sentinel")

        with tempfile.TemporaryDirectory() as tmp:
            root = _resolved_tmp(tmp) / "cache"
            cache = VisualBaseballCache(root)
            paths = cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "First"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            manifest_target = _resolved_tmp(tmp) / "manifest-target"
            os.replace(paths.manifest_path, manifest_target)
            paths.manifest_path.symlink_to(manifest_target)
            before = manifest_target.read_bytes()

            with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                cache.manifest_records(game_date="2026-06-25")
            with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="KT @ LT", payload={"batters": [{"hitter": "Second"}]}, fetched_at="2026-06-25T17:01:00+09:00")
            self.assertEqual(manifest_target.read_bytes(), before)

    def test_fifo_cache_leaves_reject_promptly_without_descriptor_leaks(self):
        probe = """
import os
import sys
from pathlib import Path

from analysis_tools.visualbaseball_cache import (
    VisualBaseballCache,
    VisualBaseballCacheIntegrityError,
)

cache = VisualBaseballCache(Path(sys.argv[1]))
kind = sys.argv[2]
fd_root = Path('/dev/fd')
before = len(list(fd_root.iterdir())) if fd_root.is_dir() else None
for _ in range(20):
    try:
        if kind in ('manifest', 'lock'):
            cache.manifest_records(game_date='2026-06-25')
        else:
            cache.load_snapshot(
                game_date='2026-06-25', phase='final', game_key='LG @ HH'
            )
    except VisualBaseballCacheIntegrityError:
        pass
    else:
        raise SystemExit(f'{kind} FIFO was accepted')
after = len(list(fd_root.iterdir())) if before is not None else None
if before is not None and after > before + 1:
    raise SystemExit(f'descriptor leak: {before} -> {after}')
"""
        for kind in ("manifest", "raw", "normalized", "lock"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = _resolved_tmp(tmp) / "cache"
                cache = VisualBaseballCache(root)
                if kind in ("raw", "normalized"):
                    paths = cache.save_snapshot(
                        game_date="2026-06-25",
                        phase="final",
                        game_key="LG @ HH",
                        payload={"batters": [{"hitter": "Fixture"}]},
                        fetched_at="2026-06-25T17:00:00+09:00",
                    )
                    leaf = paths.raw_path if kind == "raw" else paths.normalized_path
                    leaf.unlink()
                    os.mkfifo(leaf)
                else:
                    date_root = root / "2026-06-25"
                    date_root.mkdir(parents=True)
                    if kind == "manifest":
                        (date_root / ".manifest.jsonl.lock").write_bytes(b"")
                        os.mkfifo(date_root / "manifest.jsonl")
                    else:
                        os.mkfifo(date_root / ".manifest.jsonl.lock")

                try:
                    result = subprocess.run(
                        [sys.executable, "-c", probe, str(root), kind],
                        cwd=Path(__file__).resolve().parents[1],
                        capture_output=True,
                        text=True,
                        timeout=3,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    self.fail(f"{kind} FIFO blocked a cache operation")
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_existing_cache_leaf_opens_always_request_nonblocking_mode(self):
        if not hasattr(os, "O_NONBLOCK"):
            self.skipTest("O_NONBLOCK is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            directory = _resolved_tmp(tmp)
            (directory / "snapshot.json").write_bytes(b"{}")
            (directory / ".manifest.jsonl.lock").write_bytes(b"")
            directory_fd = os.open(directory, os.O_RDONLY)
            opened_flags = []
            real_open = os.open

            def record_open(path, flags, *args, **kwargs):
                if path in ("snapshot.json", ".manifest.jsonl.lock"):
                    opened_flags.append(flags)
                return real_open(path, flags, *args, **kwargs)

            try:
                with patch.object(visualbaseball_cache.os, "open", side_effect=record_open):
                    descriptor = visualbaseball_cache._open_regular_at(
                        directory_fd, "snapshot.json", os.O_RDONLY
                    )
                    os.close(descriptor)
                    descriptor = visualbaseball_cache._open_lock_at(directory_fd)
                    os.close(descriptor)
            finally:
                os.close(directory_fd)

            self.assertEqual(len(opened_flags), 2)
            self.assertTrue(all(flags & os.O_NONBLOCK for flags in opened_flags))

    def test_directory_cache_leaves_are_typed_integrity_failures(self):
        for kind in ("manifest", "raw", "normalized", "lock"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = _resolved_tmp(tmp) / "cache"
                cache = VisualBaseballCache(root)
                if kind in ("raw", "normalized"):
                    paths = cache.save_snapshot(
                        game_date="2026-06-25",
                        phase="final",
                        game_key="LG @ HH",
                        payload={"batters": [{"hitter": "Fixture"}]},
                        fetched_at="2026-06-25T17:00:00+09:00",
                    )
                    leaf = paths.raw_path if kind == "raw" else paths.normalized_path
                    leaf.unlink()
                    leaf.mkdir()
                    operation = lambda: cache.load_snapshot(
                        game_date="2026-06-25", phase="final", game_key="LG @ HH"
                    )
                else:
                    date_root = root / "2026-06-25"
                    date_root.mkdir(parents=True)
                    leaf = date_root / (
                        "manifest.jsonl" if kind == "manifest" else ".manifest.jsonl.lock"
                    )
                    if kind == "manifest":
                        (date_root / ".manifest.jsonl.lock").write_bytes(b"")
                    leaf.mkdir()
                    operation = lambda: cache.manifest_records(game_date="2026-06-25")

                with self.assertRaises(
                    visualbaseball_cache.VisualBaseballCacheIntegrityError
                ):
                    operation()

    def test_missing_secure_filesystem_primitives_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp) / "cache")
            with patch.object(visualbaseball_cache.os, "O_NOFOLLOW", None):
                with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")

    def test_relative_root_uses_opened_cwd_anchor_and_rejects_intermediate_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = _resolved_tmp(tmp)
            previous_cwd = Path.cwd()
            os.chdir(base)
            try:
                cache = VisualBaseballCache("cache/visual")
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
                self.assertEqual(cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")["payload"]["batters"][0]["hitter"], "Fixture")

                outside = base / "outside"
                (outside / "cache").mkdir(parents=True)
                (base / "link").symlink_to(outside, target_is_directory=True)
                linked = VisualBaseballCache("link/cache")
                with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                    linked.save_snapshot(game_date="2026-06-25", phase="final", game_key="KT @ LT", payload={"batters": [{"hitter": "Other"}]}, fetched_at="2026-06-25T17:01:00+09:00")
            finally:
                os.chdir(previous_cwd)

    def test_component_swap_after_validation_never_redirects_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _resolved_tmp(tmp) / "cache"
            date_root = root / "2026-06-25"
            (date_root / "final" / "raw").mkdir(parents=True)
            (date_root / "final" / "normalized").mkdir()
            displaced = root / "original-date"
            attacker = _resolved_tmp(tmp) / "attacker"
            attacker.mkdir()
            cache = VisualBaseballCache(root)
            real_write_temp = visualbaseball_cache._write_temp
            swapped = False

            def swap_then_write(*args, **kwargs):
                nonlocal swapped
                if not swapped:
                    swapped = True
                    os.rename(date_root, displaced)
                    date_root.symlink_to(attacker, target_is_directory=True)
                return real_write_temp(*args, **kwargs)

            caught = None
            with patch.object(visualbaseball_cache, "_write_temp", side_effect=swap_then_write):
                try:
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
                except Exception as error:
                    caught = error

            self.assertEqual([path for path in attacker.rglob("*") if path.is_file()], [])
            if caught is None:
                self.assertTrue((displaced / "manifest.jsonl").is_file())
                self.assertTrue((displaced / "final" / "raw" / "LG_HH.json").is_file())
            else:
                self.assertIsInstance(caught, visualbaseball_cache.VisualBaseballCacheIntegrityError)

    def test_symlinked_temp_and_final_leaves_never_redirect_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _resolved_tmp(tmp) / "cache"
            raw_root = root / "2026-06-25" / "final" / "raw"
            normalized_root = root / "2026-06-25" / "final" / "normalized"
            raw_root.mkdir(parents=True)
            normalized_root.mkdir()
            target = _resolved_tmp(tmp) / "target"
            target.write_bytes(b"sentinel")
            malicious_temp = raw_root / ".LG_HH.json.attack.tmp"
            malicious_temp.symlink_to(target)
            cache = VisualBaseballCache(root)

            def malicious_mkstemp(*, prefix, dir):
                return os.open(malicious_temp, os.O_WRONLY), str(malicious_temp)

            caught = None
            with patch.object(tempfile, "mkstemp", side_effect=malicious_mkstemp), patch.object(secrets, "token_hex", side_effect=["attack", "safe-raw", "safe-normalized", "safe-manifest"]):
                try:
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
                except Exception as error:
                    caught = error

            self.assertEqual(target.read_bytes(), b"sentinel")
            if caught is not None:
                self.assertIsInstance(caught, visualbaseball_cache.VisualBaseballCacheIntegrityError)

        for kind in ("raw", "normalized"):
            with self.subTest(final_leaf=kind), tempfile.TemporaryDirectory() as tmp:
                root = _resolved_tmp(tmp) / "cache"
                raw_root = root / "2026-06-25" / "final" / "raw"
                normalized_root = root / "2026-06-25" / "final" / "normalized"
                raw_root.mkdir(parents=True)
                normalized_root.mkdir()
                target = _resolved_tmp(tmp) / "final-target"
                target.write_bytes(b"final sentinel")
                final_leaf = (
                    raw_root / "LG_HH.json"
                    if kind == "raw"
                    else normalized_root / "LG_HH.jsonl"
                )
                final_leaf.symlink_to(target)
                cache = VisualBaseballCache(root)

                paths = cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")

                published = paths.raw_path if kind == "raw" else paths.normalized_path
                self.assertEqual(target.read_bytes(), b"final sentinel")
                self.assertTrue(published.is_file())
                self.assertFalse(published.is_symlink())

    def test_descriptor_count_is_stable_across_repeated_successes_and_failures(self):
        fd_root = Path("/dev/fd")
        if not fd_root.is_dir():
            self.skipTest("descriptor inventory is unavailable on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp) / "cache")
            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            baseline = len(list(fd_root.iterdir()))
            for _ in range(50):
                cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")
                with self.assertRaises(FileNotFoundError):
                    cache.load_snapshot(game_date="2026-06-26", phase="final", game_key="LG @ HH")

            corrupt_date = cache.root / "2026-06-27"
            corrupt_date.mkdir()
            (corrupt_date / ".manifest.jsonl.lock").write_bytes(b"")
            target = _resolved_tmp(tmp) / "manifest-symlink-target"
            target.write_bytes(b"sentinel")
            (corrupt_date / "manifest.jsonl").symlink_to(target)
            for _ in range(50):
                with self.assertRaises(visualbaseball_cache.VisualBaseballCacheIntegrityError):
                    cache.manifest_records(game_date="2026-06-27")
            self.assertLessEqual(len(list(fd_root.iterdir())), baseline + 1)

    def test_manifest_directory_fsync_failure_rolls_back_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            paths.raw_path.parent.mkdir(parents=True)
            paths.normalized_path.parent.mkdir(parents=True)
            paths.manifest_path.with_name(".manifest.jsonl.lock").write_bytes(b"")
            durability_error = getattr(visualbaseball_cache, "VisualBaseballCacheDurabilityError", OSError)
            failed = False
            real_sync = visualbaseball_cache._fsync_fd

            def fail_manifest_sync_once(descriptor):
                nonlocal failed
                if _descriptor_path(descriptor) == paths.manifest_path.parent and not failed:
                    failed = True
                    raise durability_error("injected manifest directory fsync failure")
                return real_sync(descriptor)

            with patch.object(visualbaseball_cache, "_fsync_fd", side_effect=fail_manifest_sync_once):
                with self.assertRaisesRegex(durability_error, "injected"):
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "First"}]}, fetched_at="2026-06-25T17:00:00+09:00")

            self.assertFalse(paths.raw_path.exists())
            self.assertFalse(paths.normalized_path.exists())
            self.assertFalse(paths.manifest_path.exists())

            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Recovered"}]}, fetched_at="2026-06-25T17:01:00+09:00")
            snapshot = cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            self.assertEqual(snapshot["payload"]["batters"][0]["hitter"], "Recovered")

    def test_final_snapshot_is_immutable_unless_overwrite_is_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            cache.save_snapshot(
                game_date="2026-06-25",
                phase="final",
                game_key="KIA-KIWOOM",
                payload={"batters": [{"hitter": "김도영"}]},
                fetched_at="2026-06-25T17:20:00+09:00",
            )

            with self.assertRaises(FileExistsError):
                cache.save_snapshot(
                    game_date="2026-06-25",
                    phase="final",
                    game_key="KIA-KIWOOM",
                    payload={"batters": [{"hitter": "나성범"}]},
                    fetched_at="2026-06-25T17:21:00+09:00",
                )

            paths = cache.save_snapshot(
                game_date="2026-06-25",
                phase="final",
                game_key="KIA-KIWOOM",
                payload={"batters": [{"hitter": "나성범"}]},
                fetched_at="2026-06-25T17:21:00+09:00",
                overwrite=True,
            )
            raw = json.loads(paths.raw_path.read_text(encoding="utf-8"))
            self.assertEqual(raw["payload"]["batters"][0]["hitter"], "나성범")

    def test_load_snapshot_returns_the_stored_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(_resolved_tmp(tmp))
            original_payload = {"batters": [{"team": "LG", "hitter": "홍창기"}]}
            cache.save_snapshot(
                game_date="2026-06-25",
                phase="final",
                game_key="SAMSUNG-LG",
                payload=original_payload,
                fetched_at="2026-06-25T17:22:00+09:00",
            )

            snapshot = cache.load_snapshot(
                game_date="2026-06-25",
                phase="final",
                game_key="SAMSUNG-LG",
            )

            self.assertEqual(snapshot["payload"], original_payload)
            self.assertEqual(snapshot["metadata"]["phase"], "final")

    def test_cli_save_and_show_snapshot_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload_path = _resolved_tmp(tmp) / "payload.json"
            payload_path.write_text(
                json.dumps({"batters": [{"team": "NC", "hitter": "김주원"}]}, ensure_ascii=False),
                encoding="utf-8",
            )

            save_stdout = StringIO()
            with redirect_stdout(save_stdout):
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(_resolved_tmp(tmp)),
                            "save",
                            "--date",
                            "2026-06-25",
                            "--phase",
                            "final",
                            "--game-key",
                            "NC-LT",
                            "--payload",
                            str(payload_path),
                            "--fetched-at",
                            "2026-06-25T17:23:00+09:00",
                        ]
                    ),
                    0,
                )

            stdout = StringIO()
            with redirect_stdout(stdout):
                exit_code = main(
                    [
                        "--root",
                        str(_resolved_tmp(tmp)),
                        "show",
                        "--date",
                        "2026-06-25",
                        "--phase",
                        "final",
                        "--game-key",
                        "NC-LT",
                    ]
                )

            self.assertEqual(exit_code, 0)
            metadata = json.loads(stdout.getvalue())
            self.assertEqual(metadata["game_key"], "NC-LT")
            self.assertEqual(metadata["phase"], "final")


if __name__ == "__main__":
    unittest.main()
