import json
import hashlib
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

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

    def test_recognizes_approved_local_envelopes_and_keeps_old_issues(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            source_root = (
                root / "data" / "pregame" / "2026-07-23" / "sources"
            )
            source_root.mkdir(parents=True)
            self._write_json(
                source_root / "market-lines.json",
                {
                    "metadata": {
                        "date": "2026-07-23",
                        "fetched_at": "2026-07-23T15:14:14+09:00",
                    },
                    "games": {},
                },
            )
            self._write_json(
                source_root / "statiz-batters-through-2026-07-22.json",
                {
                    "schema_version": "statiz-batter-source.v1",
                    "captured_at": "2026-07-23T18:03:36+09:00",
                    "statistics_through": (
                        "mixed: base through 2026-07-21; newly required "
                        "current rows through 2026-07-22"
                    ),
                    "statistics_through_basis": "frozen source merge",
                    "rows": [],
                },
            )
            self._write_json(
                source_root / "team-batting-cycle.json",
                {
                    "schema_version": "kbo-team-batting-cycle.statiz.v1",
                    "captured_at": "2026-07-23T05:40:38.755Z",
                    "as_of": "2026-07-22 final",
                    "windows": {},
                },
            )
            bullpen_path = source_root / "team-bullpen.json"
            self._write_json(
                bullpen_path,
                {
                    "schema_version": "kbo-bullpen-pregame.v2",
                    "game_date": "2026-07-23",
                    "observed_at": "2026-07-23T18:03:36+09:00",
                    "through": "2026-07-22",
                    "teams": {},
                },
            )
            expected_response_path = (
                root
                / "cache"
                / "visualbaseball"
                / "2026-07-23"
                / "prelineup"
                / "expected_response.json"
            )
            self._write_json(
                expected_response_path,
                {
                    "schema_version": "visual-response-expected.v3",
                    "game_date": "2026-07-23",
                    "phase": "EXPECTED",
                    "observed_at": "2026-07-23T14:43:37+09:00",
                    "teams": {},
                },
            )
            self._write_json(
                root / "cache" / "team_bullpen_2026-07-17_pregame.json",
                {"teams": {}},
            )

            result = discover_sources_with_issues(
                root,
                date(2026, 7, 23),
                first_pitch_cutoff=datetime.fromisoformat(
                    "2026-07-23T18:30:00+09:00"
                ),
            )
            records = {row.path: row for row in result.records}

            self.assertEqual(
                records[source_root / "market-lines.json"].source_kind,
                "market",
            )
            self.assertEqual(
                records[source_root / "market-lines.json"].observed_at,
                datetime.fromisoformat("2026-07-23T15:14:14+09:00"),
            )
            self.assertEqual(
                records[
                    source_root
                    / "statiz-batters-through-2026-07-22.json"
                ].statistics_through,
                date(2026, 7, 21),
            )
            self.assertEqual(
                records[
                    source_root / "team-batting-cycle.json"
                ].statistics_through,
                date(2026, 7, 22),
            )
            self.assertEqual(
                records[bullpen_path].observed_at,
                datetime.fromisoformat("2026-07-23T18:03:36+09:00"),
            )
            self.assertEqual(
                records[bullpen_path].statistics_through,
                date(2026, 7, 22),
            )
            self.assertEqual(
                records[expected_response_path].observed_at,
                datetime.fromisoformat("2026-07-23T14:43:37+09:00"),
            )
            self.assertIn(
                "team_bullpen_2026-07-17_pregame.json",
                " ".join(issue.reason for issue in result.issues),
            )

    def test_frozen_manifest_records_require_exact_hashes_and_paths(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            bundle_root = (
                root / "data" / "pregame" / "2026-07-23" / "v2-input"
            )
            bundle_root.mkdir(parents=True)
            payloads = {
                "final-snapshot.json": {
                    "schema_version": "kbo-pregame-snapshot.v1",
                    "game_date": "2026-07-23",
                    "phase": "FINAL",
                    "games": [
                        {
                            "game_id": "G1",
                            "scheduled_first_pitch": (
                                "2026-07-23T18:30:00+09:00"
                            ),
                        }
                    ],
                },
                "baseball-evidence.json": {
                    "schema_version": "baseball-evidence-bundle.v1",
                    "game_date": "2026-07-23",
                    "games": [],
                },
                "visual-response.json": {
                    "schema_version": "visual-response-bundle.v1",
                    "game_date": "2026-07-23",
                    "games": [],
                },
                "game-context.json": {
                    "schema_version": "game-context-bundle.v1",
                    "game_date": "2026-07-23",
                    "games": [],
                },
                "thresholds.json": {
                    "schema_version": "market-thresholds-bundle.v1",
                    "game_date": "2026-07-23",
                    "games": [],
                },
            }
            kinds = {
                "final-snapshot.json": "final_snapshot",
                "baseball-evidence.json": "baseball_evidence",
                "visual-response.json": "visual_response",
                "game-context.json": "game_context",
                "thresholds.json": "market_thresholds",
            }
            sources = []
            for filename, payload in payloads.items():
                path = bundle_root / filename
                self._write_json(path, payload)
                digest = (
                    "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
                )
                if filename == "game-context.json":
                    digest = "sha256:" + "0" * 64
                sources.append(
                    {
                        "source_id": filename,
                        "kind": kinds[filename],
                        "path": filename,
                        "sha256": digest,
                        "captured_at": "2026-07-23T18:04:46+09:00",
                        "game_id": None,
                    }
                )
            self._write_json(
                bundle_root / "manifest.json",
                {
                    "schema_version": "live-source-manifest.v1",
                    "game_date": "2026-07-23",
                    "phase": "FINAL",
                    "generated_at": "2026-07-23T18:04:46+09:00",
                    "final_snapshot_source_id": "final-snapshot.json",
                    "sources": sources,
                },
            )

            result = discover_sources_with_issues(
                root, date(2026, 7, 23)
            )
            by_name = {row.path.name: row for row in result.records}

            self.assertEqual(
                by_name["baseball-evidence.json"].source_kind,
                "frozen_baseball_evidence",
            )
            self.assertEqual(
                by_name["visual-response.json"].source_kind,
                "visual_batter",
            )
            self.assertEqual(
                by_name["thresholds.json"].source_kind,
                "market",
            )
            self.assertNotIn("game-context.json", by_name)
            self.assertIn(
                "frozen source hash mismatch: game-context.json",
                " ".join(issue.reason for issue in result.issues),
            )

    def test_frozen_sources_require_exact_schema_date_and_phase(self):
        cases = (
            (
                "baseball_evidence",
                {
                    "schema_version": "wrong.v1",
                    "game_date": "2026-07-23",
                    "games": [],
                },
                "schema mismatch",
            ),
            (
                "visual_response",
                {
                    "schema_version": "visual-response-bundle.v1",
                    "game_date": "2026-07-22",
                    "games": [],
                },
                "game_date mismatch",
            ),
            (
                "final_snapshot",
                {
                    "schema_version": "kbo-pregame-snapshot.v1",
                    "game_date": "2026-07-23",
                    "phase": "EXPECTED",
                    "games": [],
                },
                "phase mismatch",
            ),
        )
        for kind, payload, expected_reason in cases:
            with self.subTest(kind=kind), TemporaryDirectory() as raw:
                result = self._discover_single_frozen(
                    Path(raw), kind=kind, payload=payload
                )
                self.assertEqual(result.records, ())
                self.assertIn(
                    expected_reason,
                    " ".join(issue.reason for issue in result.issues),
                )

    def test_frozen_sources_reject_empty_payloads(self):
        with TemporaryDirectory() as raw:
            result = self._discover_single_frozen(
                Path(raw), kind="baseball_evidence", payload={}
            )
            self.assertEqual(result.records, ())
            self.assertIn(
                "must not be empty",
                " ".join(issue.reason for issue in result.issues),
            )

    def test_frozen_manifest_rejects_post_pitch_capture_and_generation(self):
        valid_snapshot = {
            "schema_version": "kbo-pregame-snapshot.v1",
            "game_date": "2026-07-23",
            "phase": "FINAL",
            "games": [
                {
                    "game_id": "G1",
                    "scheduled_first_pitch": (
                        "2026-07-23T18:30:00+09:00"
                    ),
                }
            ],
        }
        for field, timestamp in (
            ("captured_at", "2026-07-23T18:30:00+09:00"),
            ("generated_at", "2026-07-23T18:30:00+09:00"),
        ):
            with self.subTest(field=field), TemporaryDirectory() as raw:
                result = self._discover_single_frozen(
                    Path(raw),
                    kind="final_snapshot",
                    payload=valid_snapshot,
                    captured_at=(
                        timestamp
                        if field == "captured_at"
                        else "2026-07-23T18:00:00+09:00"
                    ),
                    generated_at=(
                        timestamp
                        if field == "generated_at"
                        else "2026-07-23T18:00:00+09:00"
                    ),
                )
                self.assertEqual(result.records, ())
                self.assertIn(
                    "strictly before first pitch",
                    " ".join(issue.reason for issue in result.issues),
                )

    def test_timestamp_free_same_day_legacy_source_is_rejected(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            path = (
                root
                / "cache"
                / "visualbaseball"
                / "2026-07-23"
                / "prelineup"
                / "expected_response.json"
            )
            self._write_json(
                path,
                {
                    "schema_version": "visual-response-expected.v3",
                    "game_date": "2026-07-23",
                    "phase": "EXPECTED",
                    "teams": {},
                },
            )
            result = discover_sources_with_issues(
                root,
                date(2026, 7, 23),
                first_pitch_cutoff=datetime.fromisoformat(
                    "2026-07-23T18:30:00+09:00"
                ),
            )

            self.assertNotIn(path, {row.path for row in result.records})
            self.assertIn(
                "source observed_at metadata is required",
                " ".join(issue.reason for issue in result.issues),
            )

    def test_prior_day_dated_legacy_source_uses_bounded_provenance(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            path = (
                root
                / "cache"
                / "visualbaseball"
                / "2026-07-22"
                / "prelineup"
                / "expected_response.json"
            )
            self._write_json(
                path,
                {
                    "schema_version": "visual-response-expected.v3",
                    "game_date": "2026-07-22",
                    "phase": "EXPECTED",
                    "teams": {},
                },
            )

            result = discover_sources_with_issues(
                root,
                date(2026, 7, 23),
                first_pitch_cutoff=datetime.fromisoformat(
                    "2026-07-23T18:30:00+09:00"
                ),
            )

            record = next(row for row in result.records if row.path == path)
            self.assertEqual(
                record.observed_at,
                datetime.fromisoformat("2026-07-22T23:59:59.999999+09:00"),
            )
            self.assertEqual(record.freshness_status, "bounded_legacy")

    def test_legacy_expected_response_discovery_selects_only_latest_prior_day(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            expected_paths = {}
            for source_date, observed_at in (
                ("2026-07-20", None),
                ("2026-07-22", None),
                ("2026-07-23", "2026-07-23T14:00:00+09:00"),
                ("2026-07-24", "2026-07-23T14:00:00+09:00"),
            ):
                path = (
                    root
                    / "cache"
                    / "visualbaseball"
                    / source_date
                    / "prelineup"
                    / "expected_response.json"
                )
                payload = {
                    "schema_version": "visual-response-expected.v3",
                    "game_date": source_date,
                    "phase": "EXPECTED",
                    "teams": {},
                }
                if observed_at is not None:
                    payload["observed_at"] = observed_at
                self._write_json(path, payload)
                expected_paths[source_date] = path

            result = discover_sources_with_issues(
                root,
                date(2026, 7, 23),
                first_pitch_cutoff=datetime.fromisoformat(
                    "2026-07-23T18:30:00+09:00"
                ),
            )

            self.assertEqual(
                {record.path for record in result.records},
                {
                    expected_paths["2026-07-22"],
                    expected_paths["2026-07-23"],
                },
            )
            issue_paths = " ".join(issue.reason for issue in result.issues)
            self.assertNotIn("2026-07-23/prelineup/expected_response.json", issue_paths)
            self.assertNotIn("2026-07-24/prelineup/expected_response.json", issue_paths)

    def test_invalid_newer_legacy_response_does_not_hide_older_valid_fallback(self):
        observed_at = "2026-07-22T14:00:00+09:00"
        valid_payload = {
            "schema_version": "visual-response-expected.v3",
            "game_date": "2026-07-20",
            "phase": "EXPECTED",
            "teams": {},
        }
        invalid_candidates = (
            ("malformed JSON", "2026-07-22", "{invalid", "invalid JSON"),
            ("empty object", "2026-07-22", {}, "nonempty object"),
            (
                "duplicate keys",
                "2026-07-22",
                (
                    '{"schema_version":"visual-response-expected.v3",'
                    '"game_date":"2026-07-22","phase":"EXPECTED",'
                    '"phase":"EXPECTED","observed_at":'
                    f'"{observed_at}"}}'
                ),
                "duplicate JSON key",
            ),
            (
                "wrong schema with timestamp",
                "2026-07-22",
                {
                    "schema_version": "visual-response-expected.v2",
                    "game_date": "2026-07-22",
                    "phase": "EXPECTED",
                    "observed_at": observed_at,
                    "teams": {},
                },
                "schema mismatch",
            ),
            (
                "wrong phase with timestamp",
                "2026-07-22",
                {
                    "schema_version": "visual-response-expected.v3",
                    "game_date": "2026-07-22",
                    "phase": "FINAL",
                    "observed_at": observed_at,
                    "teams": {},
                },
                "phase mismatch",
            ),
            (
                "wrong date with timestamp",
                "2026-07-22",
                {
                    "schema_version": "visual-response-expected.v3",
                    "game_date": "2026-07-21",
                    "phase": "EXPECTED",
                    "observed_at": observed_at,
                    "teams": {},
                },
                "game_date mismatch",
            ),
            (
                "noncanonical directory with timestamp",
                "20260722",
                {
                    "schema_version": "visual-response-expected.v3",
                    "game_date": "2026-07-22",
                    "phase": "EXPECTED",
                    "observed_at": observed_at,
                    "teams": {},
                },
                "canonical ISO date",
            ),
        )
        for label, directory, invalid_payload, issue_reason in invalid_candidates:
            with self.subTest(label=label), TemporaryDirectory() as raw:
                root = Path(raw)
                valid_path = (
                    root
                    / "cache"
                    / "visualbaseball"
                    / "2026-07-20"
                    / "prelineup"
                    / "expected_response.json"
                )
                invalid_path = (
                    root
                    / "cache"
                    / "visualbaseball"
                    / directory
                    / "prelineup"
                    / "expected_response.json"
                )
                self._write_json(valid_path, valid_payload)
                if isinstance(invalid_payload, str):
                    invalid_path.parent.mkdir(parents=True)
                    invalid_path.write_text(invalid_payload, encoding="utf-8")
                else:
                    self._write_json(invalid_path, invalid_payload)

                result = discover_sources_with_issues(
                    root,
                    date(2026, 7, 23),
                    first_pitch_cutoff=datetime.fromisoformat(
                        "2026-07-23T18:30:00+09:00"
                    ),
                )

                self.assertEqual(
                    {record.path for record in result.records},
                    {valid_path},
                )
                issue_text = " ".join(issue.reason for issue in result.issues)
                self.assertIn(invalid_path.as_posix(), issue_text)
                self.assertIn(issue_reason, issue_text)

    def test_legacy_fallback_stops_reading_after_first_valid_candidate(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            paths = {
                source_date: (
                    root
                    / "cache"
                    / "visualbaseball"
                    / source_date
                    / "prelineup"
                    / "expected_response.json"
                )
                for source_date in (
                    "2026-07-20",
                    "2026-07-21",
                    "2026-07-22",
                )
            }
            for source_date in ("2026-07-20", "2026-07-21"):
                self._write_json(
                    paths[source_date],
                    {
                        "schema_version": "visual-response-expected.v3",
                        "game_date": source_date,
                        "phase": "EXPECTED",
                        "teams": {},
                    },
                )
            paths["2026-07-22"].parent.mkdir(parents=True)
            paths["2026-07-22"].write_text("{invalid", encoding="utf-8")
            read_paths = []
            original_read_bytes = Path.read_bytes

            def read_spy(path):
                read_paths.append(path)
                return original_read_bytes(path)

            with patch.object(Path, "read_bytes", read_spy):
                result = discover_sources_with_issues(
                    root,
                    date(2026, 7, 23),
                    first_pitch_cutoff=datetime.fromisoformat(
                        "2026-07-23T18:30:00+09:00"
                    ),
                )

            self.assertEqual(
                {record.path for record in result.records},
                {paths["2026-07-21"]},
            )
            self.assertEqual(
                read_paths,
                [paths["2026-07-22"], paths["2026-07-21"]],
            )
            issue_text = " ".join(issue.reason for issue in result.issues)
            self.assertIn(paths["2026-07-22"].as_posix(), issue_text)
            self.assertNotIn(paths["2026-07-20"].as_posix(), issue_text)

    def test_authoritative_cutoff_rejects_post_pitch_frozen_source_even_without_valid_snapshot(self):
        cutoff = datetime.fromisoformat("2026-07-23T18:30:00+09:00")
        snapshot_variants = (
            None,
            {
                "schema_version": "kbo-pregame-snapshot.v1",
                "game_date": "2026-07-23",
                "phase": "FINAL",
                "games": [],
            },
            {
                "schema_version": "wrong.v1",
                "game_date": "2026-07-23",
                "phase": "FINAL",
                "games": [],
            },
        )
        for snapshot in snapshot_variants:
            with self.subTest(snapshot=snapshot), TemporaryDirectory() as raw:
                payloads = [
                    (
                        "baseball_evidence",
                        "baseball.json",
                        {
                            "schema_version": "baseball-evidence-bundle.v1",
                            "game_date": "2026-07-23",
                            "games": [],
                        },
                        "2026-07-23T18:30:00+09:00",
                    )
                ]
                if snapshot is not None:
                    payloads.append(
                        (
                            "final_snapshot",
                            "final.json",
                            snapshot,
                            "2026-07-23T18:00:00+09:00",
                        )
                    )

                result = self._discover_frozen(
                    Path(raw),
                    payloads,
                    first_pitch_cutoff=cutoff,
                )

                self.assertNotIn(
                    "baseball.json",
                    {record.path.name for record in result.records},
                )
                self.assertIn(
                    "captured_at must be strictly before first pitch",
                    " ".join(issue.reason for issue in result.issues),
                )

    def test_authoritative_cutoff_rejects_post_pitch_frozen_manifest(self):
        with TemporaryDirectory() as raw:
            result = self._discover_frozen(
                Path(raw),
                [
                    (
                        "baseball_evidence",
                        "baseball.json",
                        {
                            "schema_version": "baseball-evidence-bundle.v1",
                            "game_date": "2026-07-23",
                            "games": [],
                        },
                        "2026-07-23T18:00:00+09:00",
                    )
                ],
                generated_at="2026-07-23T18:30:00+09:00",
                first_pitch_cutoff=datetime.fromisoformat(
                    "2026-07-23T18:30:00+09:00"
                ),
            )

            self.assertEqual(result.records, ())
            self.assertIn(
                "generated_at must be strictly before first pitch",
                " ".join(issue.reason for issue in result.issues),
            )

    def test_frozen_discovery_rejects_non_final_manifest_phase(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            result = self._discover_frozen(
                root,
                [
                    (
                        "final_snapshot",
                        "final.json",
                        {
                            "schema_version": "kbo-pregame-snapshot.v1",
                            "game_date": "2026-07-23",
                            "phase": "EXPECTED",
                            "games": [
                                {
                                    "game_id": "G1",
                                    "scheduled_first_pitch": (
                                        "2026-07-23T18:30:00+09:00"
                                    ),
                                }
                            ],
                        },
                        "2026-07-23T18:00:00+09:00",
                    )
                ],
                manifest_phase="EXPECTED",
            )

            self.assertEqual(result.records, ())
            self.assertIn(
                "frozen manifest phase must be FINAL",
                " ".join(issue.reason for issue in result.issues),
            )

    def test_without_authoritative_cutoff_requires_valid_nonempty_final_snapshot(self):
        variants = (
            [],
            [
                (
                    "final_snapshot",
                    "final.json",
                    {
                        "schema_version": "kbo-pregame-snapshot.v1",
                        "game_date": "2026-07-23",
                        "phase": "FINAL",
                        "games": [],
                    },
                    "2026-07-23T18:00:00+09:00",
                )
            ],
            [
                (
                    "final_snapshot",
                    "final.json",
                    {
                        "schema_version": "kbo-pregame-snapshot.v1",
                        "game_date": "2026-07-23",
                        "phase": "FINAL",
                        "games": [
                            {
                                "game_id": "G1",
                                "scheduled_first_pitch": (
                                    "2026-07-23T18:30:00"
                                ),
                            }
                        ],
                    },
                    "2026-07-23T18:00:00+09:00",
                )
            ],
        )
        baseball = (
            "baseball_evidence",
            "baseball.json",
            {
                "schema_version": "baseball-evidence-bundle.v1",
                "game_date": "2026-07-23",
                "games": [],
            },
            "2026-07-23T18:00:00+09:00",
        )
        for variant in variants:
            with self.subTest(variant=variant), TemporaryDirectory() as raw:
                result = self._discover_frozen(
                    Path(raw), [*variant, baseball]
                )
                self.assertEqual(result.records, ())
                self.assertIn(
                    "valid nonempty final snapshot",
                    " ".join(issue.reason for issue in result.issues),
                )

    def _discover_single_frozen(
        self,
        root,
        *,
        kind,
        payload,
        captured_at="2026-07-23T18:00:00+09:00",
        generated_at="2026-07-23T18:00:00+09:00",
    ):
        return self._discover_frozen(
            root,
            [(kind, "source.json", payload, captured_at)],
            generated_at=generated_at,
        )

    def _discover_frozen(
        self,
        root,
        payloads,
        *,
        generated_at="2026-07-23T18:00:00+09:00",
        first_pitch_cutoff=None,
        manifest_phase="FINAL",
    ):
        bundle_root = (
            root / "data" / "pregame" / "2026-07-23" / "v2-input"
        )
        bundle_root.mkdir(parents=True)
        sources = []
        for kind, filename, payload, captured_at in payloads:
            source_path = bundle_root / filename
            self._write_json(source_path, payload)
            digest = (
                "sha256:"
                + hashlib.sha256(source_path.read_bytes()).hexdigest()
            )
            sources.append(
                {
                    "source_id": filename,
                    "kind": kind,
                    "path": filename,
                    "sha256": digest,
                    "captured_at": captured_at,
                    "game_id": None,
                }
            )
        self._write_json(
            bundle_root / "manifest.json",
            {
                "schema_version": "live-source-manifest.v1",
                "game_date": "2026-07-23",
                "phase": manifest_phase,
                "generated_at": generated_at,
                "final_snapshot_source_id": "final.json",
                "sources": sources,
            },
        )
        return discover_sources_with_issues(
            root,
            date(2026, 7, 23),
            first_pitch_cutoff=first_pitch_cutoff,
        )

    @staticmethod
    def _write_json(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    unittest.main()
