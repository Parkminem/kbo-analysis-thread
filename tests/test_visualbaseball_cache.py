import json
import math
import os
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
            cache = VisualBaseballCache(Path(tmp))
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
            cache = VisualBaseballCache(tmp)
            with self.assertRaises(ValueError):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload=invalid, fetched_at="2026-06-25T17:00:00+09:00")
            self.assertEqual([path for path in Path(tmp).rglob("*") if path.is_file()], [])

            paths = cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Fixture"}]}, fetched_at="2026-06-25T17:00:00+09:00")

            self.assertTrue(paths.raw_path.exists())
            self.assertTrue(paths.normalized_path.exists())
            self.assertEqual(len(cache.manifest_records(game_date="2026-06-25")), 1)

    def test_publication_failure_cleans_uncommitted_files_and_retry_succeeds(self):
        payload = {"batters": [{"hitter": "Fixture"}]}
        real_replace = os.replace
        replace_count = 0

        def fail_second_replace(source, destination):
            nonlocal replace_count
            replace_count += 1
            if replace_count == 2:
                raise OSError("injected normalized publication failure")
            return real_replace(source, destination)

        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(tmp)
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

        def fail_second_temp(destination, data):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise OSError("injected temp staging failure")
            return real_write_temp(destination, data)

        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(tmp)
            with patch("analysis_tools.visualbaseball_cache._write_temp", side_effect=fail_second_temp):
                with self.assertRaisesRegex(OSError, "staging"):
                    cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload=payload, fetched_at="2026-06-25T17:00:00+09:00")

            artifacts = [path for path in Path(tmp).rglob("*") if path.is_file() and not path.name.endswith(".lock")]
            self.assertEqual(artifacts, [])

    def test_uncommitted_orphan_is_recovered_but_committed_snapshot_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(tmp)
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            paths.raw_path.parent.mkdir(parents=True)
            paths.raw_path.write_text("orphan", encoding="utf-8")

            cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Recovered"}]}, fetched_at="2026-06-25T17:00:00+09:00")
            committed = paths.raw_path.read_bytes()
            with self.assertRaises(FileExistsError):
                cache.save_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH", payload={"batters": [{"hitter": "Other"}]}, fetched_at="2026-06-25T17:01:00+09:00")
            self.assertEqual(paths.raw_path.read_bytes(), committed)
            self.assertEqual(len(cache.manifest_records(game_date="2026-06-25")), 1)

    def test_concurrent_visual_writers_publish_one_complete_commit(self):
        original_normalize = VisualBaseballCache.normalize_payload
        barrier = threading.Barrier(2)

        def synchronized_normalize(payload, metadata):
            rows = original_normalize(payload, metadata)
            barrier.wait(timeout=5)
            return rows

        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(tmp)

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
            cache = VisualBaseballCache(tmp)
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

            def pause_after_raw(source, destination):
                result = real_replace(source, destination)
                if Path(destination) == paths.raw_path:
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
            cache = VisualBaseballCache(tmp)
            paths = cache._paths(game_date="2026-06-25", phase="final", game_key="LG @ HH")
            paths.raw_path.parent.mkdir(parents=True)
            paths.raw_path.write_text('{"payload": {}}\n', encoding="utf-8")
            with self.assertRaises(integrity_error):
                cache.load_snapshot(game_date="2026-06-25", phase="final", game_key="LG @ HH")

        for damage in ("normalized_missing", "raw_tampered", "manifest_hash_tampered"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as tmp:
                cache = VisualBaseballCache(tmp)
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
            cache = VisualBaseballCache(tmp)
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

    def test_final_snapshot_is_immutable_unless_overwrite_is_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = VisualBaseballCache(Path(tmp))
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
            cache = VisualBaseballCache(Path(tmp))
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
            payload_path = Path(tmp) / "payload.json"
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
                            tmp,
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
                        tmp,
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
