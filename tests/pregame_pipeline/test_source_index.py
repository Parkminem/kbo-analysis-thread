import json
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.contracts import SourceRecord
from analysis_tools.pregame_pipeline.source_index import (
    discover_sources,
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


if __name__ == "__main__":
    unittest.main()
