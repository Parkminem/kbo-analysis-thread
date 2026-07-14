import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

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
