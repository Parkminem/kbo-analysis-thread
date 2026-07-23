import json
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.contracts import SourceRecord
from analysis_tools.pregame_pipeline.source_index import (
    discover_sources,
    discover_sources_with_issues,
    normalize_optional_number,
    select_fresh_source,
)


class SourceIndexTest(unittest.TestCase):
    def test_blank_numeric_fields_become_none_at_boundary(self):
        self.assertIsNone(normalize_optional_number("", cast=int))
        self.assertIsNone(normalize_optional_number(None, cast=float))
        self.assertEqual(normalize_optional_number("17", cast=int), 17)

    def test_selects_metadata_not_filename_and_rejects_post_pitch_capture(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            source_root = root / "data" / "pregame" / "2026-07-23" / "sources"
            source_root.mkdir(parents=True)
            for name, observed_at, through in (
                ("misleading-old-name.json", "2026-07-23T17:00:00+09:00", "2026-07-22"),
                ("looks-new.json", "2026-07-23T19:00:00+09:00", "2026-07-23"),
            ):
                (source_root / name).write_text(json.dumps({
                    "source_kind": "statiz_batters",
                    "observed_at": observed_at,
                    "statistics_through": through,
                    "payload": {"rows": []},
                }), encoding="utf-8")
            records = discover_sources(root, date(2026, 7, 23))
            selected = select_fresh_source(
                records,
                kind="statiz_batters",
                cutoff=datetime.fromisoformat("2026-07-23T18:30:00+09:00"),
                minimum_statistics_through=date(2026, 7, 22),
            )
            self.assertEqual(selected.path.name, "misleading-old-name.json")
            self.assertEqual(selected.freshness_status, "fresh")

    def test_invalid_and_oversized_candidates_become_issues_without_discarding_valid(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            source_root = root / "data" / "pregame" / "2026-07-23" / "sources"
            source_root.mkdir(parents=True)
            (source_root / "valid.json").write_text(json.dumps({
                "source_kind": "confirmed_lineups",
                "observed_at": "2026-07-23T17:00:00+09:00",
                "payload": {"games": []},
            }), encoding="utf-8")
            (source_root / "malformed.json").write_text("{invalid", encoding="utf-8")
            (source_root / "oversized.json").write_bytes(b"0" * (16 * 1024 * 1024 + 1))

            detailed = discover_sources_with_issues(root, date(2026, 7, 23))
            result = discover_sources(root, date(2026, 7, 23))

            self.assertIsInstance(result, tuple)
            self.assertEqual(tuple(result), result.records)
            self.assertEqual(tuple(record.path.name for record in result.records), ("valid.json",))
            self.assertEqual(len(result.issues), 2)
            issue_text = " ".join(issue.reason for issue in result.issues)
            self.assertIn("malformed.json", issue_text)
            self.assertIn("oversized.json", issue_text)
            self.assertEqual(result.issues, detailed.issues)
            with self.assertRaises(AttributeError):
                result.records = ()
            with self.assertRaises(AttributeError):
                result.issues = ()

    def test_market_requires_same_day_and_cycles_require_previous_official_day(self):
        cutoff = datetime.fromisoformat("2026-07-23T18:30:00+09:00")
        records = (
            SourceRecord(
                "market", Path("market.json"), cutoff - timedelta(days=1),
                None, "sha256:" + "a" * 64, "unverified",
            ),
            SourceRecord(
                "batting_cycle", Path("cycle.json"), cutoff - timedelta(minutes=10),
                date(2026, 7, 22), "sha256:" + "b" * 64, "unverified",
            ),
            SourceRecord(
                "visual_batter", Path("visual.json"), cutoff - timedelta(days=2),
                date(2026, 7, 22), "sha256:" + "c" * 64, "unverified",
            ),
        )
        with self.assertRaisesRegex(LookupError, "fresh source unavailable: market"):
            select_fresh_source(
                records, kind="market",
                cutoff=datetime.fromisoformat("2026-07-23T00:01:00+09:00"),
            )
        cycle = select_fresh_source(
            records, kind="batting_cycle", cutoff=cutoff,
            minimum_statistics_through=date(2026, 7, 22),
        )
        visual = select_fresh_source(
            records, kind="visual_batter", cutoff=cutoff,
            minimum_statistics_through=date(2026, 7, 22),
        )
        self.assertEqual(cycle.content_hash, "sha256:" + "b" * 64)
        self.assertEqual(visual.content_hash, "sha256:" + "c" * 64)

    def test_selects_remaining_required_source_kinds_by_freshness(self):
        cutoff = datetime.fromisoformat("2026-07-23T18:30:00+09:00")
        records = (
            SourceRecord(
                "confirmed_lineups", Path("lineups.json"), cutoff - timedelta(minutes=5),
                None, "sha256:" + "d" * 64, "unverified",
            ),
            SourceRecord(
                "statiz_batters", Path("statiz.json"), cutoff - timedelta(minutes=10),
                date(2026, 7, 22), "sha256:" + "e" * 64, "unverified",
            ),
            SourceRecord(
                "bullpen", Path("bullpen.json"), cutoff - timedelta(minutes=15),
                date(2026, 7, 22), "sha256:" + "f" * 64, "unverified",
            ),
            SourceRecord(
                "defense_catcher", Path("defense.json"), cutoff - timedelta(minutes=20),
                date(2026, 7, 23), "sha256:" + "1" * 64, "unverified",
            ),
            SourceRecord(
                "park_weather", Path("weather.json"), cutoff - timedelta(minutes=25),
                None, "sha256:" + "2" * 64, "unverified",
            ),
        )
        self.assertEqual(
            select_fresh_source(records, kind="confirmed_lineups", cutoff=cutoff).path.name,
            "lineups.json",
        )
        for kind, through in (
            ("statiz_batters", date(2026, 7, 22)),
            ("bullpen", date(2026, 7, 22)),
            ("defense_catcher", date(2026, 7, 23)),
        ):
            selected = select_fresh_source(
                records,
                kind=kind,
                cutoff=cutoff,
                minimum_statistics_through=through,
            )
            self.assertEqual(selected.source_kind, kind)
            self.assertEqual(selected.freshness_status, "fresh")
        self.assertEqual(
            select_fresh_source(records, kind="park_weather", cutoff=cutoff).path.name,
            "weather.json",
        )


if __name__ == "__main__":
    unittest.main()
