import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from itertools import permutations
import json
import os
import subprocess
import tempfile
import threading
import time as system_time
import unittest
from unittest.mock import patch
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import analysis_tools.model_v2.sources as sources
from analysis_tools.model_v2.cli import main as cli_main
from analysis_tools.model_v2.sources import (
    ApprovedExclusionsError,
    HttpResponseError,
    LocalCacheAdapter,
    NaverHttpClient,
    NaverSourceAdapter,
    SourceCacheError,
    SourceEvidence,
    SourcePreflight,
    SourceSnapshotCache,
    SourceValidationError,
    UnsafeSourcePathError,
    canonical_json_hash,
    inventory_session,
    merge_source_evidence,
    normalize_lineup,
    normalize_preview,
    normalize_record,
    normalize_relay,
    normalize_relay_pitch_events,
    normalize_schedule,
    read_approved_exclusions,
    reconstruct_historical_responses,
    write_inventory,
)


KST = timezone(timedelta(hours=9))
FIXTURES = Path(__file__).parents[1] / "fixtures" / "model_v2"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, payload=None, *, status=200, content_type="application/json", raw=None):
        self.status_code = status
        self.headers = {
            "Content-Type": content_type,
            "ETag": "fixture-etag",
            "X-Unbounded-Ignored": "x" * 1000,
        }
        self.content = raw if raw is not None else json.dumps(payload).encode("utf-8")

    def iter_content(self, chunk_size):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, *, params, headers, timeout, stream=False):
        self.calls.append((url, copy.deepcopy(params), copy.deepcopy(headers), timeout, stream))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class NaverNormalizerTest(unittest.TestCase):
    def setUp(self):
        self.schedule = normalize_schedule(fixture("naver_schedule.json"))[0]

    def test_schedule_normalizes_stable_identity_and_official_fields(self):
        game = self.schedule

        self.assertEqual(game.game_id, "20260709-LG-HH")
        self.assertEqual(game.source_game_id, "fixture-game-20260709-lg-hh")
        self.assertEqual((game.away_team_id, game.home_team_id), ("LG", "HH"))
        self.assertEqual(game.venue, "Fixture Field")
        self.assertEqual(game.first_pitch, datetime(2026, 7, 9, 18, 30, tzinfo=KST))
        self.assertEqual(game.official_status, "final")
        with self.assertRaises(FrozenInstanceError):
            game.venue = "changed"

    def test_real_naver_doubleheader_slots_produce_distinct_stable_ids(self):
        payload = {"result": {"games": [
            {"gameId": "20250517KTLG12025", "gameDateTime": "2025-05-17T14:00:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
            {"gameId": "20250517KTLG22025", "gameDateTime": "2025-05-17T18:40:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
        ]}}

        games = normalize_schedule(payload)

        self.assertEqual([game.game_id for game in games], ["20250517-KT-LG-G1", "20250517-KT-LG-G2"])
        regular = copy.deepcopy(payload)
        regular["result"]["games"] = [copy.deepcopy(payload["result"]["games"][0])]
        regular["result"]["games"][0]["gameId"] = "20250517KTLG02025"
        self.assertEqual(normalize_schedule(regular)[0].game_id, "20250517-KT-LG")

    def test_naver_slot_requires_matching_date_raw_teams_year_and_known_slot(self):
        base = {"gameId": "20250517KTLG12025", "gameDateTime": "2025-05-17T14:00:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"}
        invalid = (
            {**base, "gameId": "20250518KTLG12025"},
            {**base, "gameId": "20250517LGKT12025"},
            {**base, "gameId": "20250517KTLG12024"},
            {**base, "gameId": "20250517KTLG32025"},
        )
        for row in invalid:
            with self.subTest(source_game_id=row["gameId"]), self.assertRaises(SourceValidationError):
                normalize_schedule({"result": {"games": [row]}})

    def test_current_schedule_contract_localizes_declared_korea_time_and_preserves_missing_venue(self):
        payload = fixture("naver_schedule.json")
        row = payload["result"]["games"][0]
        row["gameDateTime"] = "2026-07-09T18:30:00"
        del row["gameStatusCode"]
        del row["stadium"]
        row["statusCode"] = "RESULT"
        row["statusInfo"] = "9th inning"
        row["cancel"] = False

        game = normalize_schedule(payload)[0]

        self.assertEqual(game.first_pitch, datetime(2026, 7, 9, 18, 30, tzinfo=KST))
        self.assertEqual(game.official_status, "final")
        self.assertIsNone(game.venue)

    def test_lineup_preserves_source_ids_order_handedness_position_and_starters(self):
        rows = normalize_lineup(fixture("naver_lineup.json"), self.schedule)

        batter = next(row for row in rows if row.source_player_id == "fixture-lg-batter-01")
        pitcher = next(row for row in rows if row.source_player_id == "fixture-hh-pitcher-01")
        self.assertEqual(len(rows), 20)
        self.assertEqual(batter.batting_order, 1)
        self.assertEqual(batter.handedness, "L")
        self.assertEqual((batter.position, batter.team_id), ("중견수", "LG"))
        self.assertTrue(batter.starter)
        self.assertEqual(pitcher.batting_order, None)
        self.assertEqual(pitcher.handedness, "R")
        self.assertEqual(pitcher.position, "선발투수")
        self.assertTrue(pitcher.starter)

    def test_current_lineup_contract_can_explicitly_report_unavailable(self):
        self.assertEqual(normalize_lineup({"result": {"lineUpData": None}}, self.schedule), ())

    def test_current_lineup_rejects_partial_duplicate_and_ambiguous_real_contracts(self):
        cases = []
        partial = fixture("naver_lineup.json")
        partial["result"]["lineUpData"]["awayTeamLineUp"]["fullLineUp"].pop()
        cases.append(partial)
        duplicate_order = fixture("naver_lineup.json")
        duplicate_order["result"]["lineUpData"]["awayTeamLineUp"]["fullLineUp"][2]["batorder"] = 1
        cases.append(duplicate_order)
        ambiguous = fixture("naver_lineup.json")
        ambiguous["result"]["lineUpData"]["homeTeamLineUp"] = ambiguous["result"]["lineUpData"]["awayTeamLineUp"]
        cases.append(ambiguous)

        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(SourceValidationError):
                normalize_lineup(payload, self.schedule)

    def test_preview_is_normalized_instead_of_retaining_unbounded_payload(self):
        preview = normalize_preview(
            {"result": {"starters": [
                {"teamCode": "LG", "pCode": "fixture-lg-p-01", "name": "LG Starter", "throwingHand": "L"},
                {"teamCode": "HH", "pCode": "fixture-hh-p-01", "name": "HH Starter", "throwingHand": "R"},
            ]}},
            self.schedule,
        )

        self.assertEqual(len(preview.starters), 2)
        self.assertEqual(preview.starters[0].source_player_id, "fixture-lg-p-01")

    def test_current_preview_contract_normalizes_nested_starters(self):
        payload = {"result": {"previewData": {
            "awayStarter": {"playerInfo": {"pCode": "fixture-lg-p-01", "name": "LG Starter", "hitType": "좌투좌타"}, "currentSeasonStats": {"teamCode": "LG"}},
            "homeStarter": {"playerInfo": {"pCode": "fixture-hh-p-01", "name": "HH Starter", "hitType": "우투우타"}, "currentSeasonStats": {"teamCode": "HH"}},
        }}}
        preview = normalize_preview(payload, self.schedule)
        self.assertEqual([(row.team_id, row.handedness) for row in preview.starters], [("LG", "L"), ("HH", "R")])

    def test_record_preserves_team_batting_and_every_pitcher_appearance(self):
        record = normalize_record(fixture("naver_record.json"), self.schedule)

        self.assertEqual(len(record.team_batting), 2)
        self.assertEqual(record.team_batting[0].hits, 9)
        self.assertEqual(len(record.pitcher_appearances), 5)
        self.assertEqual(
            [row.source_player_id for row in record.pitcher_appearances],
            ["fixture-lg-p-01", "fixture-lg-p-02", "fixture-lg-p-03", "fixture-hh-p-01", "fixture-hh-p-02"],
        )

    def test_record_requires_pitchers_and_one_declared_starter_for_each_team(self):
        valid = fixture("naver_record.json")
        record = normalize_record(valid, self.schedule)
        self.assertEqual(len(record.pitcher_appearances), 5)
        self.assertEqual(
            {(team, sum(row.starter for row in record.pitcher_appearances if row.team_id == team)) for team in ("LG", "HH")},
            {("LG", 1), ("HH", 1)},
        )

        one_team = copy.deepcopy(valid)
        one_team["result"]["pitchers"] = [row for row in one_team["result"]["pitchers"] if row["teamCode"] == "LG"]
        no_home_starter = copy.deepcopy(valid)
        for row in no_home_starter["result"]["pitchers"]:
            if row["teamCode"] == "HH":
                row["starter"] = False
        duplicate_home_starters = copy.deepcopy(valid)
        duplicate_home_starters["result"]["pitchers"][-1]["starter"] = True

        for case in (one_team, no_home_starter, duplicate_home_starters):
            with self.subTest(pitchers=case["result"]["pitchers"]), self.assertRaises(SourceValidationError):
                normalize_record(case, self.schedule)

    def test_current_record_contract_preserves_all_ordered_pitchers_and_fractional_innings(self):
        payload = {"result": {"recordData": {
            "gameInfo": {"aCode": "LG", "hCode": "HH"},
            "teamPitchingBoxscore": {
                "away": {"r": 5, "hit": 10, "bbhp": 2, "hr": 2},
                "home": {"r": 4, "hit": 9, "bbhp": 3, "hr": 1}
            },
            "pitchersBoxscore": {
                "away": [
                    {"pcode": "fixture-lg-p-01", "name": "LG Starter", "inn": "5", "r": 3},
                    {"pcode": "fixture-lg-p-02", "name": "LG Relief", "inn": "0 ⅓", "r": 2}
                ],
                "home": [{"pcode": "fixture-hh-p-01", "name": "HH Starter", "inn": "9", "r": 4}]
            }
        }}}
        record = normalize_record(payload, self.schedule)
        self.assertEqual([(row.team_id, row.runs, row.hits) for row in record.team_batting], [("LG", 4, 9), ("HH", 5, 10)])
        self.assertEqual([(row.source_player_id, row.starter, row.outs) for row in record.pitcher_appearances], [("fixture-lg-p-01", True, 15), ("fixture-lg-p-02", False, 1), ("fixture-hh-p-01", True, 27)])

    def test_relay_preserves_inning_half_outs_and_base_state(self):
        relay = normalize_relay(fixture("naver_relay.json"), self.schedule)

        self.assertEqual(relay[0].inning, 7)
        self.assertEqual(relay[0].half, "bottom")
        self.assertEqual(relay[0].outs, 1)
        self.assertEqual(relay[0].bases, (True, False, True))

    def test_relay_pitch_events_preserve_reconstruction_fields(self):
        events = normalize_relay_pitch_events(fixture("naver_relay_pitch_events.json"))

        terminal = [event for event in events if event.result in {"single", "out", "strikeout", "walk", "double"}]
        self.assertFalse(any(event.raw_result == "unknown" for event in events))
        self.assertEqual(events[0].raw_result, "B")
        self.assertEqual(events[0].result, "ball")
        self.assertEqual(terminal[0].batter_id, "fixture-batter-01")
        self.assertEqual(terminal[0].pitcher_id, "fixture-pitcher-01")
        self.assertEqual(terminal[0].pitch_type, "포크")
        self.assertEqual(terminal[0].velocity, 133.0)
        self.assertEqual(terminal[0].result, "single")
        self.assertEqual(terminal[0].event_at.utcoffset(), timedelta(hours=9))

    def test_current_relay_contract_normalizes_state_and_timestamped_pitch_rows(self):
        payload = {"result": {"textRelayData": {
            "gameId": "fixture-game-20260709-lg-hh",
            "textRelays": [{"inn": 3, "homeOrAway": "1", "textOptions": [{
                "seqno": 42,
                "text": "Synthetic pitch",
                "pitchResult": "스트라이크",
                "ptsPitchId": "260709_171500",
                "speed": "145",
                "stuff": "FAST",
                "currentGameState": {"out": "2", "base1": "0", "base2": "7", "base3": "0", "pitcher": "fixture-hh-p-01", "batter": "fixture-lg-b-01"}
            }]}]
        }}}
        relay = normalize_relay(payload, self.schedule)
        pitches = normalize_relay_pitch_events(payload)
        self.assertEqual((relay[0].inning, relay[0].half, relay[0].outs, relay[0].bases), (3, "top", 2, (False, True, False)))
        self.assertEqual((pitches[0].pitch_type, pitches[0].velocity, pitches[0].result), ("FAST", 145.0, "called_strike"))
        self.assertEqual(pitches[0].event_at, datetime(2026, 7, 9, 17, 15, tzinfo=KST))

    def test_current_relay_blank_pitch_label_is_explicitly_missing(self):
        payload = {"result": {"textRelayData": {"gameId": "fixture-game", "textRelays": [{"inn": 1, "homeOrAway": "1", "textOptions": [{
            "seqno": 1, "text": "Unknown pitch", "pitchResult": "볼", "ptsPitchId": "260709_171500", "speed": 140, "stuff": "",
            "currentGameState": {"out": "0", "base1": "0", "base2": "0", "base3": "0", "pitcher": "fixture-p", "batter": "fixture-b"}
        }]}]}}}
        event = normalize_relay_pitch_events(payload)[0]
        self.assertIsNone(event.pitch_type)

    def test_current_relay_missing_pitch_result_is_preserved_as_unknown(self):
        payload = {"result": {"textRelayData": {"gameId": "fixture-game", "textRelays": [{"inn": 1, "homeOrAway": "1", "textOptions": [{
            "seqno": 1, "text": "Tracked pitch", "ptsPitchId": "260709_171500", "speed": 140, "stuff": "FAST",
            "currentGameState": {"out": "0", "base1": "0", "base2": "0", "base3": "0", "pitcher": "fixture-p", "batter": "fixture-b"}
        }]}]}}}
        event = normalize_relay_pitch_events(payload)[0]
        self.assertEqual(event.result, "unknown")

    def test_current_relay_missing_pitch_timestamp_is_retained_as_unavailable_metadata(self):
        payload = {"result": {"textRelayData": {"gameId": "fixture-game", "textRelays": [{"inn": 1, "homeOrAway": "1", "textOptions": [{
            "seqno": 1, "text": "Untracked pitch", "pitchResult": "볼", "speed": 140, "stuff": "FAST",
            "currentGameState": {"out": "0", "base1": "0", "base2": "0", "base3": "0", "pitcher": "fixture-p", "batter": "fixture-b"}
        }]}]}}}
        event = normalize_relay_pitch_events(payload)[0]
        self.assertIsNone(event.event_at)

    def test_current_relay_event_identity_is_composite_across_innings(self):
        state = {"out": "0", "base1": "0", "base2": "0", "base3": "0", "pitcher": "fixture-p", "batter": "fixture-b"}
        payload = {"result": {"textRelayData": {"gameId": "fixture-game", "textRelays": [
            {"inn": 1, "homeOrAway": "1", "textOptions": [{"seqno": 1, "text": "First", "currentGameState": state}]},
            {"inn": 2, "homeOrAway": "1", "textOptions": [{"seqno": 1, "text": "Second", "currentGameState": state}]}
        ]}}}
        events = normalize_relay(payload, self.schedule)
        self.assertEqual(len(events), 2)
        self.assertEqual({event.source_event_id for event in events}, {"1-top-1", "2-top-1"})

    def test_current_relay_retains_multi_part_events_with_same_sequence(self):
        state = {"out": "0", "base1": "0", "base2": "0", "base3": "0", "pitcher": "fixture-p", "batter": "fixture-b"}
        payload = {"result": {"textRelayData": {"gameId": "fixture-game", "textRelays": [{"inn": 9, "homeOrAway": "0", "textOptions": [
            {"seqno": 498, "text": "Pinch hitter", "currentGameState": state},
            {"seqno": 498, "text": "Player change", "currentGameState": state}
        ]}]}}}
        events = normalize_relay(payload, self.schedule)
        self.assertEqual([event.source_event_id for event in events], ["9-bottom-498", "9-bottom-498-2"])

    def test_malformed_or_ambiguous_payloads_are_rejected(self):
        bad = fixture("naver_schedule.json")
        bad["result"]["games"][0]["awayTeamCode"] = "UNKNOWN"
        with self.assertRaisesRegex(SourceValidationError, "team"):
            normalize_schedule(bad)

        duplicate = fixture("naver_lineup.json")
        duplicate["result"]["lineUpData"]["awayTeamLineUp"]["fullLineUp"][-1] = copy.deepcopy(
            duplicate["result"]["lineUpData"]["awayTeamLineUp"]["fullLineUp"][1]
        )
        with self.assertRaisesRegex(SourceValidationError, "duplicate"):
            normalize_lineup(duplicate, self.schedule)

        missing_pitchers = fixture("naver_record.json")
        del missing_pitchers["result"]["pitchers"]
        with self.assertRaisesRegex(SourceValidationError, "pitchers"):
            normalize_record(missing_pitchers, self.schedule)


class SourceSnapshotCacheTest(unittest.TestCase):
    def test_envelope_is_hashed_bounded_immutable_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = SourceSnapshotCache(Path(tmp), clock=lambda: datetime(2026, 7, 9, 17, tzinfo=KST))
            payload = fixture("naver_schedule.json")
            first = cache.store(
                source="naver",
                game_date=date(2026, 7, 9),
                game_id="_daily",
                kind="schedule",
                endpoint="https://api-gw.sports.naver.com/schedule/games",
                params={"categoryId": "kbo", "fromDate": "2026-07-09", "toDate": "2026-07-09"},
                payload=payload,
                http_metadata={"status": 200, "content_type": "application/json", "etag": "fixture"},
                normalized=normalize_schedule(payload),
            )
            stat = first.path.stat()
            second = cache.store(
                source="naver", game_date=date(2026, 7, 9), game_id="_daily", kind="schedule",
                endpoint="https://api-gw.sports.naver.com/schedule/games",
                params={"categoryId": "kbo", "fromDate": "2026-07-09", "toDate": "2026-07-09"},
                payload=payload,
                http_metadata={"status": 200, "content_type": "application/json", "etag": "fixture"},
                normalized=normalize_schedule(payload),
            )

            self.assertTrue(first.written)
            self.assertFalse(second.written)
            self.assertEqual(first.payload_hash, canonical_json_hash(payload))
            self.assertEqual(first.normalized_hash, canonical_json_hash(normalize_schedule(payload)))
            self.assertEqual(second.path.stat().st_mtime_ns, stat.st_mtime_ns)
            envelope = cache.read("naver", date(2026, 7, 9), "_daily", "schedule")
            self.assertEqual(envelope.normalized_hash, first.normalized_hash)
            self.assertEqual(envelope.quality_flags, ())
            self.assertEqual(envelope.fetched_at.utcoffset(), timedelta(hours=9))
            self.assertLessEqual(len(envelope.http_metadata), 8)
            with self.assertRaises(TypeError):
                envelope.params["categoryId"] = "other"

    def test_store_enforces_separate_payload_and_complete_envelope_boundaries(self):
        payload = {"blob": "x" * 64}
        payload_size = len(sources._canonical_bytes(payload))
        common = dict(
            source="naver",
            game_date=date(2026, 7, 9),
            game_id="_daily",
            kind="schedule",
            endpoint="https://example.test/schedule",
            params={},
            payload=payload,
            http_metadata={"status": 200},
            normalized=({"value": "y" * 64},),
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(sources, "MAX_PAYLOAD_BYTES", payload_size), patch.object(sources, "MAX_ENVELOPE_BYTES", 1_000_000):
                baseline = SourceSnapshotCache(Path(tmp) / "baseline", clock=lambda: datetime(2026, 7, 9, 17, tzinfo=KST)).store(**common)
            envelope_size = len(baseline.path.read_bytes())

            with patch.object(sources, "MAX_PAYLOAD_BYTES", payload_size), patch.object(sources, "MAX_ENVELOPE_BYTES", envelope_size):
                exact = SourceSnapshotCache(Path(tmp) / "exact", clock=lambda: datetime(2026, 7, 9, 17, tzinfo=KST)).store(**common)
                self.assertEqual(len(exact.path.read_bytes()), envelope_size)
                SourceSnapshotCache(Path(tmp) / "exact").read("naver", date(2026, 7, 9), "_daily", "schedule")

            too_large_cache = SourceSnapshotCache(Path(tmp) / "too-large", clock=lambda: datetime(2026, 7, 9, 17, tzinfo=KST))
            with patch.object(sources, "MAX_PAYLOAD_BYTES", payload_size), patch.object(sources, "MAX_ENVELOPE_BYTES", envelope_size - 1):
                with self.assertRaisesRegex(SourceValidationError, "envelope"):
                    too_large_cache.store(**common)
            self.assertFalse(too_large_cache.path_for("naver", date(2026, 7, 9), "_daily", "schedule").exists())

            payload_cache = SourceSnapshotCache(Path(tmp) / "payload")
            with patch.object(sources, "MAX_PAYLOAD_BYTES", payload_size - 1), patch.object(sources, "MAX_ENVELOPE_BYTES", 1_000_000):
                with self.assertRaisesRegex(SourceValidationError, "payload"):
                    payload_cache.store(**common)

            normalized_cache = SourceSnapshotCache(Path(tmp) / "normalized")
            oversized = {**common, "normalized": ({"value": "z" * envelope_size},)}
            with patch.object(sources, "MAX_PAYLOAD_BYTES", payload_size), patch.object(sources, "MAX_ENVELOPE_BYTES", envelope_size):
                with self.assertRaisesRegex(SourceValidationError, "envelope"):
                    normalized_cache.store(**oversized)
            self.assertFalse(normalized_cache.path_for("naver", date(2026, 7, 9), "_daily", "schedule").exists())

    def test_components_cannot_traverse_and_conflicting_same_path_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = SourceSnapshotCache(tmp)
            for bad in ("../naver", "/tmp/x", "a/b", "..", ""):
                with self.subTest(bad=bad), self.assertRaises(UnsafeSourcePathError):
                    cache.path_for(bad, date(2026, 7, 9), "20260709-LG-HH", "record")

            common = dict(source="naver", game_date=date(2026, 7, 9), game_id="20260709-LG-HH", kind="record", endpoint="https://example.test/record", params={}, http_metadata={"status": 200})
            cache.store(payload={"a": 1}, normalized=(), **common)
            with self.assertRaisesRegex(FileExistsError, "different payload"):
                cache.store(payload={"a": 2}, normalized=(), **common)

    def test_normalized_hash_detects_tampering_conflicts_and_legacy_unverified_envelopes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = SourceSnapshotCache(tmp, clock=lambda: datetime(2026, 7, 9, 17, tzinfo=KST))
            common = dict(source="naver", game_date=date(2026, 7, 9), game_id="_daily", kind="schedule", endpoint="https://example.test/schedule", params={}, http_metadata={"status": 200})
            snapshot = cache.store(payload={"stable": True}, normalized=({"value": 1},), **common)

            with self.assertRaisesRegex(FileExistsError, "different normalized"):
                cache.store(payload={"stable": True}, normalized=({"value": 2},), **common)

            raw = json.loads(snapshot.path.read_text(encoding="utf-8"))
            raw["normalized"][0]["value"] = 9
            snapshot.path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(SourceCacheError, "normalized hash mismatch"):
                cache.read("naver", date(2026, 7, 9), "_daily", "schedule")

            del raw["normalized_hash"]
            snapshot.path.write_text(json.dumps(raw), encoding="utf-8")
            legacy = cache.read("naver", date(2026, 7, 9), "_daily", "schedule")
            self.assertIsNone(legacy.normalized_hash)
            self.assertEqual(legacy.quality_flags, ("legacy_normalized_hash_missing",))

    def test_source_disagreement_retains_both_hashes_and_uses_priority(self):
        first = SourceEvidence("box_score", "sha256:" + "1" * 64, "sha256:" + "a" * 64, Path("record.json"), None, 100, True, ())
        second = SourceEvidence("visual_baseball", "sha256:" + "2" * 64, "sha256:" + "b" * 64, Path("visual.json"), None, 60, True, ("source_disagreement",))

        merged = merge_source_evidence((second, first))

        self.assertEqual(merged.selected.source_kind, "box_score")
        self.assertEqual(tuple(item.raw_hash for item in merged.evidence), (first.raw_hash, second.raw_hash))
        self.assertIn("source_disagreement", merged.flags)

    def test_concurrent_source_publication_reuses_identical_winner_and_rejects_conflict(self):
        original_publish = sources._publish_create_once
        common = dict(source="naver", game_date=date(2026, 7, 9), game_id="_daily", kind="schedule", endpoint="https://example.test/schedule", params={}, http_metadata={"status": 200})

        for normalized_rows, expected_errors in (
            ((({"value": 1},), ({"value": 1},)), 0),
            ((({"value": 1},), ({"value": 2},)), 1),
        ):
            with self.subTest(normalized_rows=normalized_rows), tempfile.TemporaryDirectory() as tmp:
                cache = SourceSnapshotCache(tmp, clock=lambda: datetime(2026, 7, 9, 17, tzinfo=KST))
                barrier = threading.Barrier(2)

                def synchronized_publish(path, data):
                    barrier.wait(timeout=5)
                    return original_publish(path, data)

                def publish(rows):
                    try:
                        return cache.store(payload={"stable": True}, normalized=rows, **common)
                    except Exception as error:
                        return error

                with patch.object(sources, "_publish_create_once", side_effect=synchronized_publish):
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results = list(pool.map(publish, normalized_rows))

                errors = [result for result in results if isinstance(result, Exception)]
                snapshots = [result for result in results if not isinstance(result, Exception)]
                self.assertEqual(len(errors), expected_errors)
                self.assertEqual(sum(snapshot.written for snapshot in snapshots), 1)
                if expected_errors:
                    self.assertIsInstance(errors[0], FileExistsError)
                else:
                    self.assertEqual(sorted(snapshot.written for snapshot in snapshots), [False, True])
                envelope = cache.read("naver", date(2026, 7, 9), "_daily", "schedule")
                self.assertIn(envelope.normalized_hash, {canonical_json_hash(rows) for rows in normalized_rows})
                self.assertFalse(any(path.name.startswith(".") for path in Path(tmp).rglob("*")))


class NaverHttpClientTest(unittest.TestCase):
    def test_explicit_timeout_user_agent_retry_backoff_and_bounded_metadata(self):
        transport = FakeTransport([OSError("temporary"), FakeResponse({"ok": True})])
        sleeps = []
        client = NaverHttpClient(
            transport=transport,
            connect_timeout=2.0,
            read_timeout=7.0,
            max_attempts=2,
            backoff_seconds=0.25,
            rate_limit_seconds=0,
            sleep=sleeps.append,
        )

        result = client.get_json("https://api-gw.sports.naver.com/schedule/games/fixture", {"a": "b"})

        self.assertEqual(result.payload, {"ok": True})
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(transport.calls[0][3], (2.0, 7.0))
        self.assertTrue(transport.calls[0][4])
        self.assertIn("KBO-Model-Audit", transport.calls[0][2]["User-Agent"])
        self.assertEqual(sleeps, [0.25])
        self.assertNotIn("x-unbounded-ignored", result.http_metadata)

    def test_status_content_type_json_and_response_size_are_checked(self):
        cases = [
            (FakeResponse({}, status=503), "status"),
            (FakeResponse({}, content_type="text/html"), "content type"),
            (FakeResponse(raw=b"not-json"), "JSON"),
            (FakeResponse(raw=b"{" + b" " * (4 * 1024 * 1024) + b"}"), "size"),
        ]
        for response, message in cases:
            with self.subTest(message=message):
                client = NaverHttpClient(transport=FakeTransport([response]), max_attempts=1, rate_limit_seconds=0)
                with self.assertRaisesRegex(HttpResponseError, message):
                    client.get_json("https://api-gw.sports.naver.com/schedule/games/fixture", {})

    def test_cache_fill_hits_network_only_for_missing_public_snapshots(self):
        schedule_payload = fixture("naver_schedule.json")
        responses = [
            FakeResponse(schedule_payload),
            FakeResponse(fixture("naver_lineup.json")),
            FakeResponse({"result": {"starters": []}}),
            FakeResponse(fixture("naver_record.json")),
            FakeResponse(fixture("naver_relay.json")),
        ]
        transport = FakeTransport(responses)
        with tempfile.TemporaryDirectory() as tmp:
            cache = SourceSnapshotCache(tmp, clock=lambda: datetime(2026, 7, 9, 22, tzinfo=KST))
            adapter = NaverSourceAdapter(cache, NaverHttpClient(transport=transport, max_attempts=1, rate_limit_seconds=0))

            first = adapter.cache_date(date(2026, 7, 9))
            second = adapter.cache_date(date(2026, 7, 9))

            self.assertEqual(len(first), 5)
            self.assertEqual(len(second), 0)
            self.assertEqual(len(transport.calls), 5)
            self.assertTrue(all("fixture-game-20260709-lg-hh" in call[0] for call in transport.calls[1:]))


class HistoricalReconstructionTest(unittest.TestCase):
    def test_strict_as_of_arithmetic_coverage_and_hash_stability(self):
        events = normalize_relay_pitch_events(fixture("naver_relay_pitch_events.json"))
        target = datetime(2025, 5, 4, 18, 30, tzinfo=KST)

        first = reconstruct_historical_responses(events, "fixture-batter-01", target)
        second = reconstruct_historical_responses(tuple(reversed(events)), "fixture-batter-01", target)

        self.assertTrue(first.available)
        self.assertEqual([(x.label, x.opportunities, x.avg) for x in first.pitch_responses], [("스위퍼", 1, 0.0), ("포크", 2, 0.5)])
        self.assertEqual([(x.label, x.opportunities, x.avg) for x in first.velocity_responses], [("130-139", 2, 0.5), ("140-149", 1, 0.0)])
        self.assertEqual(first.coverage.event_count, 3)
        self.assertGreater(len(events), first.coverage.event_count)
        self.assertEqual(first.source_event_hashes, second.source_event_hashes)
        at_target = next(event for event in events if event.event_at == target)
        self.assertNotIn(canonical_json_hash(at_target.canonical_data()), first.source_event_hashes)

    def test_unknown_terminal_naver_result_makes_reconstruction_unavailable(self):
        payload = fixture("naver_relay_pitch_events.json")
        payload["result"]["textRelayData"]["textRelays"][0]["textOptions"][6]["pitchResult"] = "X"
        events = normalize_relay_pitch_events(payload)

        result = reconstruct_historical_responses(events, "fixture-batter-01", datetime(2025, 5, 4, 18, 30, tzinfo=KST))

        self.assertFalse(result.available)
        self.assertEqual(result.unavailable_reason, "relay_result_unknown")

    def test_missing_required_relay_pitch_metadata_is_unavailable(self):
        events = list(normalize_relay_pitch_events(fixture("naver_relay_pitch_events.json")))
        terminal_index = next(index for index, event in enumerate(events) if event.result in {"single", "out", "strikeout"})
        events[terminal_index] = replace(events[terminal_index], velocity=None)

        result = reconstruct_historical_responses(events, "fixture-batter-01", datetime(2025, 5, 4, 18, 30, tzinfo=KST))

        self.assertFalse(result.available)
        self.assertEqual(result.unavailable_reason, "relay_pitch_metadata_missing")
        self.assertEqual(result.pitch_responses, ())

    def test_no_prior_events_is_unavailable_and_future_profile_is_never_used(self):
        result = reconstruct_historical_responses((), "fixture-batter-01", datetime(2024, 4, 1, 18, 30, tzinfo=KST))
        self.assertFalse(result.available)
        self.assertEqual(result.unavailable_reason, "no_prior_relay_pitch_events")


class LocalCacheAdapterTest(unittest.TestCase):
    def test_nested_market_timestamp_is_accepted_but_filename_only_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-07-09.json"
            path.write_text(json.dumps({"metadata": {"fetched_at": "2026-07-09T17:40:00+09:00"}, "games": {}}), encoding="utf-8")
            adapter = LocalCacheAdapter()
            target = datetime(2026, 7, 9, 18, 30, tzinfo=KST)

            good = adapter.inspect_file(path, target_first_pitch=target, source_kind="market", priority=40)
            path.write_text(json.dumps({"games": {}}), encoding="utf-8")
            missing = adapter.inspect_file(path, target_first_pitch=target, source_kind="market", priority=40)

            self.assertTrue(good.available)
            self.assertEqual(good.embedded_timestamp, datetime(2026, 7, 9, 17, 40, tzinfo=KST))
            self.assertFalse(missing.available)
            self.assertIn("timestamp_missing", missing.flags)
            self.assertNotEqual(good.raw_hash, missing.raw_hash)

    def test_naive_timestamp_requires_declared_asia_seoul_contract_and_future_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"date": "2026-07-09", "generated_at": "2026-07-09T19:25:26"}), encoding="utf-8")
            adapter = LocalCacheAdapter()
            target = datetime(2026, 7, 9, 18, 30, tzinfo=KST)

            undeclared = adapter.inspect_file(path, target_first_pitch=target, source_kind="lineup", priority=70)
            declared = adapter.inspect_file(path, target_first_pitch=target, source_kind="lineup", priority=70, naive_timezone=ZoneInfo("Asia/Seoul"))

            self.assertFalse(undeclared.available)
            self.assertIn("timestamp_naive", undeclared.flags)
            self.assertFalse(declared.available)
            self.assertEqual(declared.embedded_timestamp.utcoffset(), timedelta(hours=9))
            self.assertIn("timestamp_not_pregame", declared.flags)

    def test_local_evidence_preserves_hashes_path_timestamp_and_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "visual.json"
            path.write_text(json.dumps({"metadata": {"fetched_at": "2026-07-09T17:00:00+09:00"}, "payload": {"a": 1}}), encoding="utf-8")
            evidence = LocalCacheAdapter().inspect_file(path, target_first_pitch=datetime(2026, 7, 9, 18, 30, tzinfo=KST), source_kind="visual_baseball", priority=60)

            self.assertRegex(evidence.raw_hash, r"^sha256:[0-9a-f]{64}$")
            self.assertRegex(evidence.normalized_hash, r"^sha256:[0-9a-f]{64}$")
            self.assertEqual(evidence.source_path, path)
            self.assertEqual(evidence.priority, 60)

    def test_daily_local_file_is_hashed_and_available_only_for_exact_candidate_membership(self):
        first = normalize_schedule(fixture("naver_schedule.json"))[0]
        second = replace(first, game_id="20260709-NC-KT", source_game_id="fixture-game-20260709-nc-kt", away_team_id="NC", home_team_id="KT")
        payload = {
            "metadata": {"fetched_at": "2026-07-09T17:40:00+09:00"},
            "games": {"HH:LG": {"away": "LG", "home": "HH", "moneyline": {"away": 2.1, "home": 1.7}}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-07-09.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            adapter = LocalCacheAdapter()
            matching = adapter.inspect_file(path, target_first_pitch=first.first_pitch, source_kind="market", priority=40, game=first)
            absent = adapter.inspect_file(path, target_first_pitch=second.first_pitch, source_kind="market", priority=40, game=second)

        self.assertTrue(matching.available)
        self.assertFalse(absent.available)
        self.assertIn("candidate_not_present", absent.flags)
        self.assertEqual(matching.normalized_hash, canonical_json_hash({"away_team_id": "LG", "home_team_id": "HH", "game": payload["games"]["HH:LG"]}))

    def test_unnumbered_local_market_is_scope_unproven_for_doubleheader(self):
        games = normalize_schedule({"result": {"games": [
            {"gameId": "20250517KTLG12025", "gameDateTime": "2025-05-17T14:00:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
            {"gameId": "20250517KTLG22025", "gameDateTime": "2025-05-17T18:40:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
        ]}})
        payload = {"metadata": {"fetched_at": "2025-05-17T12:00:00+09:00"}, "games": {"KT-LG": {"away": "KT", "home": "LG", "moneyline": {"away": 2.0, "home": 1.8}}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "market.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            evidence = LocalCacheAdapter().inspect_file(path, target_first_pitch=games[0].first_pitch, source_kind="market", priority=40, game=games[0])

        self.assertFalse(evidence.available)
        self.assertIn("candidate_scope_unproven", evidence.flags)

    def test_contradictory_doubleheader_identifiers_match_neither_candidate(self):
        games = normalize_schedule({"result": {"games": [
            {"gameId": "20250517KTLG12025", "gameDateTime": "2025-05-17T14:00:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
            {"gameId": "20250517KTLG22025", "gameDateTime": "2025-05-17T18:40:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
        ]}})
        contradictory = {
            "game_id": games[1].game_id,
            "source_game_id": games[0].source_game_id,
            "away": "KT",
            "home": "LG",
        }
        payload = {"metadata": {"fetched_at": "2025-05-17T12:00:00+09:00"}, "games": {"contradictory": contradictory}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "market.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            evidence = [
                LocalCacheAdapter().inspect_file(path, target_first_pitch=game.first_pitch, source_kind="market", priority=40, game=game)
                for game in games
            ]

        self.assertTrue(all(not row.available for row in evidence))
        self.assertTrue(all("candidate_scope_conflict" in row.flags for row in evidence))

    def test_conflicting_explicit_dh_markers_reject_and_generic_slot_does_not_scope(self):
        games = normalize_schedule({"result": {"games": [
            {"gameId": "20250517KTLG12025", "gameDateTime": "2025-05-17T14:00:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
            {"gameId": "20250517KTLG22025", "gameDateTime": "2025-05-17T18:40:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
        ]}})
        cases = (
            ({"game_id": games[0].game_id, "game_number": "G2", "away": "KT", "home": "LG"}, "candidate_scope_conflict"),
            ({"doubleheader": "G1", "game_number": "G2", "away": "KT", "home": "LG"}, "candidate_scope_conflict"),
            ({"slot": 1, "away": "KT", "home": "LG"}, "candidate_scope_unproven"),
        )
        for record, expected_flag in cases:
            with self.subTest(record=record), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "market.json"
                path.write_text(json.dumps({"metadata": {"fetched_at": "2025-05-17T12:00:00+09:00"}, "games": {"candidate": record}}), encoding="utf-8")
                evidence = [
                    LocalCacheAdapter().inspect_file(path, target_first_pitch=game.first_pitch, source_kind="market", priority=40, game=game)
                    for game in games
                ]

            self.assertTrue(all(not row.available for row in evidence))
            self.assertTrue(all(expected_flag in row.flags for row in evidence))

    def test_consistent_doubleheader_declarations_match_exactly_one_candidate(self):
        games = normalize_schedule({"result": {"games": [
            {"gameId": "20250517KTLG12025", "gameDateTime": "2025-05-17T14:00:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
            {"gameId": "20250517KTLG22025", "gameDateTime": "2025-05-17T18:40:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
        ]}})
        record = {
            "game_id": games[0].game_id,
            "source_game_id": games[0].source_game_id,
            "doubleheader_game": "G1",
            "away": "KT",
            "home": "LG",
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "market.json"
            path.write_text(json.dumps({"metadata": {"fetched_at": "2025-05-17T12:00:00+09:00"}, "games": {"candidate": record}}), encoding="utf-8")
            evidence = [
                LocalCacheAdapter().inspect_file(path, target_first_pitch=game.first_pitch, source_kind="market", priority=40, game=game)
                for game in games
            ]

        self.assertTrue(evidence[0].available)
        self.assertFalse(evidence[1].available)
        self.assertNotIn("candidate_scope_conflict", evidence[1].flags)


class SessionInventoryTest(unittest.TestCase):
    def test_doubleheader_candidate_messages_require_slot_specific_evidence(self):
        games = normalize_schedule({"result": {"games": [
            {"gameId": "20250517KTLG12025", "gameDateTime": "2025-05-17T14:00:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
            {"gameId": "20250517KTLG22025", "gameDateTime": "2025-05-17T18:40:00+09:00", "gameStatusCode": "END", "awayTeamCode": "KT", "homeTeamCode": "LG"},
        ]}})
        rows = [
            {"timestamp": "2025-05-16T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
            {"timestamp": "2025-05-17T10:00:00+09:00", "type": "message", "role": "user", "content": "2025-05-17 KT LG pregame"},
            {"timestamp": "2025-05-17T11:00:00+09:00", "type": "message", "role": "user", "content": "2025-05-17 KT LG 1차전 pregame"},
            {"timestamp": "2025-05-17T12:00:00+09:00", "type": "message", "role": "user", "content": "20250517KTLG22025 pregame"},
            {"timestamp": "2025-05-18T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            result = inventory_session(
                path,
                start=date(2025, 5, 17),
                end=date(2025, 5, 17),
                candidate_terms={game.game_id: sources._game_message_terms(game) for game in games},
            )

        self.assertEqual([location.line_number for location in result.candidate_messages[games[0].game_id]], [3])
        self.assertEqual([location.line_number for location in result.candidate_messages[games[1].game_id]], [4])

    def test_streaming_inventory_covers_window_finds_pregame_candidate_and_deduplicates_echo(self):
        result = inventory_session(
            FIXTURES / "session_inventory.jsonl",
            start=date(2026, 6, 19),
            end=date(2026, 7, 9),
            candidate_terms={"20260709-LG-HH": ("20260709-LG-HH", "fixture-game-20260709-lg-hh")},
        )

        self.assertTrue(result.audit_window_covered)
        self.assertLessEqual(result.first_timestamp, datetime(2026, 6, 19, tzinfo=KST))
        self.assertGreater(result.last_timestamp, datetime(2026, 7, 9, 23, 59, tzinfo=KST))
        self.assertEqual(len(result.candidate_messages["20260709-LG-HH"]), 1)
        self.assertEqual(result.candidate_messages["20260709-LG-HH"][0].record_type, "response_item")
        self.assertEqual(result.candidate_messages["20260709-LG-HH"][0].line_number, 2)

    def test_session_mirror_dedupe_keeps_earliest_and_is_order_independent(self):
        text = "Pregame candidate 20260709-LG-HH"
        event = {"timestamp": "2026-07-09T17:00:00+09:00", "type": "event_msg", "payload": {"type": "user_message", "message": text}}
        response = {"timestamp": "2026-07-09T17:00:00.100000+09:00", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}
        for mirror_rows in ((event, response), (response, event)):
            with self.subTest(first_type=mirror_rows[0]["type"]), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                rows = [
                    {"timestamp": "2026-07-08T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
                    *mirror_rows,
                    {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
                ]
                path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

                result = inventory_session(path, start=date(2026, 7, 9), end=date(2026, 7, 9), candidate_terms={"20260709-LG-HH": ("20260709-LG-HH",)})
                locations = result.candidate_messages["20260709-LG-HH"]

                self.assertEqual(len(locations), 1)
                self.assertEqual(locations[0].timestamp, datetime(2026, 7, 9, 17, tzinfo=KST))
                self.assertEqual(locations[0].record_type, "event_msg")

    def test_identical_pregame_and_postgame_messages_are_distinct_events(self):
        text = "Repeated candidate 20260709-LG-HH"
        rows = [
            {"timestamp": "2026-07-08T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
            {"timestamp": "2026-07-09T17:00:00+09:00", "type": "event_msg", "payload": {"type": "user_message", "message": text}},
            {"timestamp": "2026-07-09T19:00:00+09:00", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}},
            {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

            result = inventory_session(path, start=date(2026, 7, 9), end=date(2026, 7, 9), candidate_terms={"20260709-LG-HH": ("20260709-LG-HH",)})
            locations = result.candidate_messages["20260709-LG-HH"]

        self.assertEqual([location.timestamp for location in locations], [datetime(2026, 7, 9, 17, tzinfo=KST), datetime(2026, 7, 9, 19, tzinfo=KST)])

    def test_repeated_text_dedupe_uses_bounded_timestamp_bucket_candidates(self):
        repeated = 400
        rows = [
            {"timestamp": "2026-07-08T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
            *(
                {
                    "timestamp": (datetime(2026, 7, 9, 10, tzinfo=KST) + timedelta(seconds=index * 2)).isoformat(),
                    "type": "message",
                    "role": "user",
                    "content": "Repeated 20260709-LG-HH candidate",
                }
                for index in range(repeated)
            ),
            {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            with patch.object(sources, "_is_session_mirror", wraps=sources._is_session_mirror) as mirror_check:
                result = inventory_session(path, start=date(2026, 7, 9), end=date(2026, 7, 9), candidate_terms={"20260709-LG-HH": ("20260709-LG-HH",)})

        self.assertEqual(len(result.candidate_messages["20260709-LG-HH"]), repeated)
        self.assertLess(mirror_check.call_count, repeated * 5)

    def test_mirror_pair_is_consumed_and_cannot_transitively_merge_later_message(self):
        text = "Chain candidate 20260709-LG-HH"
        event_0 = {"timestamp": "2026-07-09T17:00:00+09:00", "type": "event_msg", "payload": {"type": "user_message", "message": text}}
        response_09 = {"timestamp": "2026-07-09T17:00:00.900000+09:00", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}
        event_18 = {"timestamp": "2026-07-09T17:00:01.800000+09:00", "type": "event_msg", "payload": {"type": "user_message", "message": text}}
        for candidate_rows in ((event_0, response_09, event_18), (response_09, event_0, event_18)):
            with self.subTest(first_type=candidate_rows[0]["type"]), tempfile.TemporaryDirectory() as tmp:
                rows = [
                    {"timestamp": "2026-07-08T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
                    *candidate_rows,
                    {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
                ]
                path = Path(tmp) / "session.jsonl"
                path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                result = inventory_session(path, start=date(2026, 7, 9), end=date(2026, 7, 9), candidate_terms={"20260709-LG-HH": ("20260709-LG-HH",)})

            locations = result.candidate_messages["20260709-LG-HH"]
            self.assertEqual([location.timestamp for location in locations], [
                datetime(2026, 7, 9, 17, tzinfo=KST),
                datetime(2026, 7, 9, 17, 0, 1, 800000, tzinfo=KST),
            ])

    def test_dense_same_second_mirrors_pair_one_to_one_with_linear_comparisons(self):
        pairs = 400
        text = "Dense candidate 20260709-LG-HH"
        event = {"timestamp": "2026-07-09T17:00:00.500000+09:00", "type": "event_msg", "payload": {"type": "user_message", "message": text}}
        response = {"timestamp": "2026-07-09T17:00:00.500000+09:00", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}
        for first, second in ((event, response), (response, event)):
            with self.subTest(first_type=first["type"]), tempfile.TemporaryDirectory() as tmp:
                rows = [
                    {"timestamp": "2026-07-08T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
                    *([first] * pairs),
                    *([second] * pairs),
                    {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
                ]
                path = Path(tmp) / "session.jsonl"
                path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                with patch.object(sources, "_is_session_mirror", wraps=sources._is_session_mirror) as mirror_check:
                    result = inventory_session(path, start=date(2026, 7, 9), end=date(2026, 7, 9), candidate_terms={"20260709-LG-HH": ("20260709-LG-HH",)})

            self.assertEqual(len(result.candidate_messages["20260709-LG-HH"]), pairs)
            self.assertLessEqual(mirror_check.call_count, pairs * 6)

    def test_session_mirror_pairing_is_timestamp_deterministic_across_line_permutations(self):
        text = "Permutation candidate 20260709-LG-HH"
        event_01 = {"timestamp": "2026-07-09T17:00:00.100000+09:00", "type": "event_msg", "payload": {"type": "user_message", "message": text}}
        event_08 = {"timestamp": "2026-07-09T17:00:00.800000+09:00", "type": "event_msg", "payload": {"type": "user_message", "message": text}}
        response_05 = {"timestamp": "2026-07-09T17:00:00.500000+09:00", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}
        fingerprints = []
        for candidate_rows in permutations((event_01, event_08, response_05)):
            with self.subTest(order=tuple(row["timestamp"] for row in candidate_rows)), tempfile.TemporaryDirectory() as tmp:
                rows = [
                    {"timestamp": "2026-07-08T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
                    *candidate_rows,
                    {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
                ]
                path = Path(tmp) / "session.jsonl"
                path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                result = inventory_session(path, start=date(2026, 7, 9), end=date(2026, 7, 9), candidate_terms={"20260709-LG-HH": ("20260709-LG-HH",)})

            fingerprints.append(tuple(
                (location.timestamp, location.record_type)
                for location in result.candidate_messages["20260709-LG-HH"]
            ))

        expected = (
            (datetime(2026, 7, 9, 17, 0, 0, 100000, tzinfo=KST), "event_msg"),
            (datetime(2026, 7, 9, 17, 0, 0, 800000, tzinfo=KST), "event_msg"),
        )
        self.assertTrue(all(fingerprint == expected for fingerprint in fingerprints))

    def test_session_index_bound_counts_each_candidate_record_once(self):
        rows = [
            {"timestamp": "2026-07-08T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
            {"timestamp": "2026-07-09T17:00:00+09:00", "type": "message", "role": "user", "content": "20260709-LG-HH candidate"},
            {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            with patch.object(sources, "MAX_SESSION_MESSAGES", 1):
                result = inventory_session(path, start=date(2026, 7, 9), end=date(2026, 7, 9), candidate_terms={"20260709-LG-HH": ("20260709-LG-HH",)})

        self.assertEqual(len(result.candidate_messages["20260709-LG-HH"]), 1)

    def test_large_irrelevant_records_are_skipped_with_per_line_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            with path.open("wb") as target:
                target.write(b'{"timestamp":"2026-06-18T23:00:00+09:00","type":"message","role":"assistant","content":"start"}\n')
                target.write(b'{"type":"encrypted_content","payload":"' + b"x" * 200 + b'"}\n')
                target.write(b'{"timestamp":"2026-07-10T00:01:00+09:00","type":"message","role":"assistant","content":"end"}\n')

            result = inventory_session(path, start=date(2026, 6, 19), end=date(2026, 7, 9), candidate_terms={}, max_line_bytes=128)

            self.assertEqual(result.skipped_oversized_lines, 1)
            self.assertTrue(result.audit_window_covered)

    def test_candidate_term_groups_require_date_and_both_team_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            rows = [
                {"timestamp": "2026-06-18T23:00:00+09:00", "type": "message", "role": "assistant", "content": "start"},
                {"timestamp": "2026-07-09T16:00:00+09:00", "type": "message", "role": "user", "content": "2026-07-09 LG only"},
                {"timestamp": "2026-07-09T17:00:00+09:00", "type": "message", "role": "user", "content": "2026-07-09 LG vs HH pregame"},
                {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
            ]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            result = inventory_session(path, start=date(2026, 7, 9), end=date(2026, 7, 9), candidate_terms={"20260709-LG-HH": (("2026-07-09", "LG", "HH"),)})
            self.assertEqual(len(result.candidate_messages["20260709-LG-HH"]), 1)
            self.assertEqual(result.candidate_messages["20260709-LG-HH"][0].line_number, 3)

    def test_irrelevant_timestamped_noise_cannot_establish_session_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            rows = [
                {"timestamp": "2026-06-18T20:00:00+09:00", "type": "tool_result", "payload": {"encrypted": True}},
                {"timestamp": "2026-06-19T12:00:00+09:00", "type": "message", "role": "user", "content": "middle"},
                {"timestamp": "2026-07-10T03:00:00+09:00", "type": "encrypted_content", "payload": "opaque"},
            ]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            result = inventory_session(path, start=date(2026, 6, 19), end=date(2026, 7, 9), candidate_terms={})

            self.assertFalse(result.audit_window_covered)
            self.assertEqual(result.first_timestamp, datetime(2026, 6, 19, 12, tzinfo=KST))
            self.assertEqual(result.last_timestamp, datetime(2026, 6, 19, 12, tzinfo=KST))

            rows.extend([
                {"timestamp": "2026-06-18T23:59:00+09:00", "type": "message", "role": "assistant", "content": "real start"},
                {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "real end"},
            ])
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            self.assertTrue(inventory_session(path, start=date(2026, 6, 19), end=date(2026, 7, 9), candidate_terms={}).audit_window_covered)

    def test_naive_outer_session_timestamps_are_rejected_independent_of_host_timezone(self):
        rows = [
            {"timestamp": "2026-07-08T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
            {"timestamp": "2026-07-09T17:00:00", "type": "message", "role": "user", "content": "Naive 20260709-LG-HH candidate"},
            {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
        ]
        original_timezone = os.environ.get("TZ")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                outcomes = []
                for timezone_name in ("UTC", "Asia/Seoul"):
                    os.environ["TZ"] = timezone_name
                    system_time.tzset()
                    inventory = inventory_session(path, start=date(2026, 7, 9), end=date(2026, 7, 9), candidate_terms={"20260709-LG-HH": ("20260709-LG-HH",)})
                    outcomes.append((inventory.first_timestamp, inventory.last_timestamp, inventory.candidate_messages["20260709-LG-HH"]))
        finally:
            if original_timezone is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original_timezone
            system_time.tzset()

        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0][2], ())


class ApprovedExclusionsAndPreflightTest(unittest.TestCase):
    @staticmethod
    def _second_game(first):
        return replace(first, game_id="20260709-NC-KT", source_game_id="fixture-game-20260709-nc-kt", away_team_id="NC", home_team_id="KT")

    @staticmethod
    def _record_payload(game):
        payload = fixture("naver_record.json")
        for row in payload["result"]["teamBatting"]:
            row["teamCode"] = game.away_team_id if row["teamCode"] == "LG" else game.home_team_id
        for index, row in enumerate(payload["result"]["pitchers"]):
            row["teamCode"] = game.away_team_id if row["teamCode"] == "LG" else game.home_team_id
            row["pCode"] = f"{game.source_game_id}-pitcher-{index}"
        return payload

    def _cache_games(self, root, games, *, records=True, clock_hour=17):
        cache = SourceSnapshotCache(root, clock=lambda: datetime(2026, 7, 9, clock_hour, tzinfo=KST))
        cache.store(source="naver", game_date=date(2026, 7, 9), game_id="_daily", kind="schedule", endpoint="https://example.test/schedule", params={}, payload={"result": {"games": []}}, http_metadata={"status": 200}, normalized=games)
        if records:
            for game in games:
                payload = self._record_payload(game)
                cache.store(source="naver", game_date=game.game_date, game_id=game.game_id, kind="record", endpoint="https://example.test/record", params={}, payload=payload, http_metadata={"status": 200}, normalized=(normalize_record(payload, game),))
        return cache

    @staticmethod
    def _write_session(path, games):
        rows = [
            {"timestamp": "2026-07-08T23:59:00+09:00", "type": "message", "role": "assistant", "content": "start"},
            *({"timestamp": "2026-07-09T17:00:00+09:00", "type": "message", "role": "user", "content": game.game_id} for game in games),
            {"timestamp": "2026-07-10T00:01:00+09:00", "type": "message", "role": "assistant", "content": "end"},
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    @staticmethod
    def _write_empty_exclusions(path):
        path.write_text(json.dumps({"schema_version": 1, "reviewed_exclusions": []}), encoding="utf-8")

    def _cache_complete_game(self, root, *, include_record=True, include_relay=False):
        cache = SourceSnapshotCache(root, clock=lambda: datetime(2026, 7, 9, 22, tzinfo=KST))
        schedule_payload = fixture("naver_schedule.json")
        game = normalize_schedule(schedule_payload)[0]
        day = date(2026, 6, 19)
        while day <= date(2026, 7, 9):
            payload = schedule_payload if day == game.game_date else {"result": {"games": []}}
            normalized = (game,) if day == game.game_date else ()
            cache.store(source="naver", game_date=day, game_id="_daily", kind="schedule", endpoint="https://example.test/schedule", params={}, payload=payload, http_metadata={"status": 200}, normalized=normalized)
            day += timedelta(days=1)
        if include_record:
            payload = fixture("naver_record.json")
            cache.store(source="naver", game_date=game.game_date, game_id=game.game_id, kind="record", endpoint="https://example.test/record", params={}, payload=payload, http_metadata={"status": 200}, normalized=(normalize_record(payload, game),))
        if include_relay:
            payload = fixture("naver_relay.json")
            cache.store(source="naver", game_date=game.game_date, game_id=game.game_id, kind="relay", endpoint="https://example.test/relay", params={}, payload=payload, http_metadata={"status": 200}, normalized=normalize_relay(payload, game))
        return cache

    def test_empty_reviewed_exclusions_file_is_valid(self):
        self.assertEqual(read_approved_exclusions(FIXTURES.parents[2] / "data" / "audit-inputs" / "approved-exclusions.json", {"20260709-LG-HH"}), frozenset())

    def test_exclusions_reject_wildcards_duplicates_unknown_ids_and_incomplete_review(self):
        cases = [
            [{"game_id": "*", "reason": "Reviewed", "reviewer": "A", "reviewed_on": "2026-07-15"}],
            [{"game_id": "20260709-LG-HH", "reason": "Reviewed", "reviewer": "A", "reviewed_on": "2026-07-15"}] * 2,
            [{"game_id": "20260709-NC-KT", "reason": "Reviewed", "reviewer": "A", "reviewed_on": "2026-07-15"}],
            [{"game_id": "20260709-LG-HH", "reason": "", "reviewer": "A", "reviewed_on": "2026-07-15"}],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "exclusions.json"
            for rows in cases:
                with self.subTest(rows=rows):
                    path.write_text(json.dumps({"schema_version": 1, "reviewed_exclusions": rows}), encoding="utf-8")
                    with self.assertRaises(ApprovedExclusionsError):
                        read_approved_exclusions(path, {"20260709-LG-HH"})

    def test_preflight_lists_every_optional_missing_kind_and_passes_required_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = self._cache_complete_game(root / "sources")
            exclusions = root / "exclusions.json"
            exclusions.write_text(json.dumps({"schema_version": 1, "reviewed_exclusions": []}), encoding="utf-8")
            before = {p: p.stat().st_mtime_ns for p in (root / "sources").rglob("*") if p.is_file()}

            report = SourcePreflight(cache, primary_cache=root / "primary", lineup_root=root / "lineups").run(
                start=date(2026, 6, 19), end=date(2026, 7, 9), session_path=FIXTURES / "session_inventory.jsonl", approved_exclusions_path=exclusions
            )

            self.assertTrue(report["ready"])
            game = report["games"][0]
            self.assertEqual(game["missing_required"], [])
            self.assertEqual(
                game["missing_optional"],
                ["batting_cycle", "bullpen", "defense_catcher", "lineup", "market", "park_weather", "visual_baseball"],
            )
            self.assertIn("optional_source_missing:market", game["data_quality_flags"])
            after = {p: p.stat().st_mtime_ns for p in (root / "sources").rglob("*") if p.is_file()}
            self.assertEqual(after, before)

    def test_preflight_fails_on_partial_session_or_missing_postgame_without_mass_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = self._cache_complete_game(root / "sources", include_record=False)
            session = root / "partial.jsonl"
            session.write_text('{"timestamp":"2026-07-09T17:00:00+09:00","type":"message","role":"user","content":"20260709-LG-HH"}\n', encoding="utf-8")
            exclusions = root / "exclusions.json"
            exclusions.write_text(json.dumps({"schema_version": 1, "reviewed_exclusions": []}), encoding="utf-8")

            report = SourcePreflight(cache, primary_cache=root / "primary", lineup_root=root / "lineups").run(start=date(2026, 6, 19), end=date(2026, 7, 9), session_path=session, approved_exclusions_path=exclusions)

            self.assertFalse(report["ready"])
            self.assertEqual(report["excluded_game_count"], 0)
            self.assertIn("official_postgame", report["games"][0]["missing_required"])
            self.assertIn("session_window_incomplete", report["global_data_quality_flags"])

    def test_preflight_retains_local_hashes_and_explicit_timestamp_quality_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = self._cache_complete_game(root / "sources")
            market = root / "primary" / "market-lines" / "2026-07-09.json"
            market.parent.mkdir(parents=True)
            market.write_text(json.dumps({"games": {}}), encoding="utf-8")
            lineup = root / "lineups" / "state" / "2026-07-09.json"
            lineup.parent.mkdir(parents=True)
            lineup.write_text(json.dumps({"date": "2026-07-09", "generated_at": "2026-07-09T19:25:26"}), encoding="utf-8")
            record = root / "primary" / "naver_records_2026-07-09.json"
            record.write_text(json.dumps({"fixture-game": {"score": "5-4"}}), encoding="utf-8")
            exclusions = root / "exclusions.json"
            exclusions.write_text(json.dumps({"schema_version": 1, "reviewed_exclusions": []}), encoding="utf-8")

            report = SourcePreflight(cache, primary_cache=root / "primary", lineup_root=root / "lineups").run(start=date(2026, 6, 19), end=date(2026, 7, 9), session_path=FIXTURES / "session_inventory.jsonl", approved_exclusions_path=exclusions)
            game = report["games"][0]

            self.assertIn("market:timestamp_missing", game["data_quality_flags"])
            self.assertIn("lineup:timestamp_not_pregame", game["data_quality_flags"])
            self.assertIn("box_score:timestamp_missing", game["data_quality_flags"])
            self.assertRegex(game["source_evidence"]["market"]["evidence"][0]["raw_hash"], r"^sha256:[0-9a-f]{64}$")
            self.assertRegex(game["source_evidence"]["lineup"]["evidence"][0]["normalized_hash"], r"^sha256:[0-9a-f]{64}$")
            self.assertEqual(game["source_evidence"]["lineup"]["evidence"][0]["embedded_timestamp"], "2026-07-09T19:25:26+09:00")
            self.assertRegex(game["source_evidence"]["box_score"]["evidence"][0]["raw_hash"], r"^sha256:[0-9a-f]{64}$")

    def test_preflight_scopes_daily_evidence_per_candidate(self):
        first = normalize_schedule(fixture("naver_schedule.json"))[0]
        second = self._second_game(first)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = self._cache_games(root / "sources", (first, second))
            session = root / "session.jsonl"
            exclusions = root / "exclusions.json"
            self._write_session(session, (first, second))
            self._write_empty_exclusions(exclusions)
            market = root / "primary" / "market-lines" / "2026-07-09.json"
            market.parent.mkdir(parents=True)
            market.write_text(json.dumps({"metadata": {"fetched_at": "2026-07-09T17:30:00+09:00"}, "games": {"HH:LG": {"away": "LG", "home": "HH", "moneyline": {"away": 2.0, "home": 1.8}}}}), encoding="utf-8")

            report = SourcePreflight(cache, primary_cache=root / "primary", lineup_root=root / "lineups").run(start=date(2026, 7, 9), end=date(2026, 7, 9), session_path=session, approved_exclusions_path=exclusions)

        by_id = {row["game_id"]: row for row in report["games"]}
        self.assertTrue(by_id[first.game_id]["sources"]["market"])
        self.assertFalse(by_id[second.game_id]["sources"]["market"])
        self.assertIn("market:candidate_not_present", by_id[second.game_id]["data_quality_flags"])

    def test_preflight_merges_candidate_evidence_by_priority_and_exposes_disagreement(self):
        game = normalize_schedule(fixture("naver_schedule.json"))[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = self._cache_games(root / "sources", (game,))
            lineup_payload = fixture("naver_lineup.json")
            cache.store(source="naver", game_date=game.game_date, game_id=game.game_id, kind="lineup", endpoint="https://example.test/lineup", params={}, payload=lineup_payload, http_metadata={"status": 200}, normalized=normalize_lineup(lineup_payload, game))
            session = root / "session.jsonl"
            exclusions = root / "exclusions.json"
            self._write_session(session, (game,))
            self._write_empty_exclusions(exclusions)
            local_lineup = root / "lineups" / "state" / "2026-07-09.json"
            local_lineup.parent.mkdir(parents=True)
            local_lineup.write_text(json.dumps({"date": "2026-07-09", "generated_at": "2026-07-09T17:10:00", "teams": {
                "LG": {"entries": ["중견수 Local Batter"] * 9, "pitcher": "Local Starter", "source_url": f"https://m.sports.naver.com/game/{game.source_game_id}/lineup"},
                "한화": {"entries": ["중견수 Other Batter"] * 9, "pitcher": "Other Starter", "source_url": f"https://m.sports.naver.com/game/{game.source_game_id}/lineup"}
            }}), encoding="utf-8")

            row = SourcePreflight(cache, primary_cache=root / "primary", lineup_root=root / "lineups").run(start=date(2026, 7, 9), end=date(2026, 7, 9), session_path=session, approved_exclusions_path=exclusions)["games"][0]

        merged = row["source_evidence"]["lineup"]
        self.assertEqual(len(merged["evidence"]), 2)
        self.assertEqual([item["priority"] for item in merged["evidence"]], [80, 70])
        self.assertEqual(merged["selected"]["priority"], 80)
        self.assertIn("source_disagreement", merged["flags"])
        self.assertIn("lineup:source_disagreement", row["data_quality_flags"])

    def test_official_postgame_requires_final_schedule_and_complete_exact_evidence(self):
        final_game = normalize_schedule(fixture("naver_schedule.json"))[0]
        invalid_cases = ("empty_record", "wrong_game_record", "one_team_pitchers", "missing_home_starter", "pregame_relay")
        for case in invalid_cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cache = self._cache_games(root / "sources", (final_game,), records=False)
                if case == "empty_record":
                    cache.store(source="naver", game_date=final_game.game_date, game_id=final_game.game_id, kind="record", endpoint="https://example.test/record", params={}, payload={"result": {}}, http_metadata={}, normalized=())
                elif case == "wrong_game_record":
                    cache.store(source="naver", game_date=final_game.game_date, game_id=final_game.game_id, kind="record", endpoint="https://example.test/record", params={}, payload={"result": {}}, http_metadata={}, normalized=({"game_id": "20260709-NC-KT", "team_batting": [], "pitcher_appearances": []},))
                elif case in {"one_team_pitchers", "missing_home_starter"}:
                    payload = self._record_payload(final_game)
                    record = normalize_record(payload, final_game)
                    if case == "one_team_pitchers":
                        appearances = tuple(row for row in record.pitcher_appearances if row.team_id == final_game.away_team_id)
                    else:
                        appearances = tuple(replace(row, starter=False) if row.team_id == final_game.home_team_id else row for row in record.pitcher_appearances)
                    incomplete = replace(record, pitcher_appearances=appearances)
                    cache.store(source="naver", game_date=final_game.game_date, game_id=final_game.game_id, kind="record", endpoint="https://example.test/record", params={}, payload=payload, http_metadata={}, normalized=(incomplete,))
                else:
                    relay = fixture("naver_relay.json")
                    cache.store(source="naver", game_date=final_game.game_date, game_id=final_game.game_id, kind="relay", endpoint="https://example.test/relay", params={}, payload=relay, http_metadata={}, normalized=normalize_relay(relay, final_game))
                session = root / "session.jsonl"
                exclusions = root / "exclusions.json"
                self._write_session(session, (final_game,))
                self._write_empty_exclusions(exclusions)
                row = SourcePreflight(cache, primary_cache=root / "primary", lineup_root=root / "lineups").run(start=date(2026, 7, 9), end=date(2026, 7, 9), session_path=session, approved_exclusions_path=exclusions)["games"][0]
                self.assertIn("official_postgame", row["missing_required"])

        for status in ("scheduled", "cancelled", "postponed"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                game = replace(final_game, official_status=status)
                root = Path(tmp)
                cache = self._cache_games(root / "sources", (game,))
                session = root / "session.jsonl"
                exclusions = root / "exclusions.json"
                self._write_session(session, (game,))
                self._write_empty_exclusions(exclusions)
                row = SourcePreflight(cache, primary_cache=root / "primary", lineup_root=root / "lineups").run(start=date(2026, 7, 9), end=date(2026, 7, 9), session_path=session, approved_exclusions_path=exclusions)["games"][0]
                self.assertFalse(row["audit_candidate"])
                self.assertEqual(row["candidate_classification"], f"non_final:{status}")
                self.assertFalse(row["sources"]["box_score"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = self._cache_games(root / "sources", (final_game,))
            session = root / "session.jsonl"
            exclusions = root / "exclusions.json"
            self._write_session(session, (final_game,))
            self._write_empty_exclusions(exclusions)
            valid = SourcePreflight(cache, primary_cache=root / "primary", lineup_root=root / "lineups").run(start=date(2026, 7, 9), end=date(2026, 7, 9), session_path=session, approved_exclusions_path=exclusions)["games"][0]
            self.assertTrue(valid["audit_candidate"])
            self.assertTrue(valid["sources"]["box_score"])
            self.assertNotIn("official_postgame", valid["missing_required"])

    def test_relay_completion_uses_exact_naver_terminal_marker_for_all_final_shapes(self):
        game = normalize_schedule(fixture("naver_schedule.json"))[0]
        separator = "====================================="

        def payload(*, inning, outs, away_score, home_score, marker=True, rates=(100, 0), relay_no=99):
            state = {"out": str(outs), "awayScore": str(away_score), "homeScore": str(home_score)}
            terminal = {
                "inn": inning,
                "homeOrAway": "0",
                "no": relay_no,
                "statusCode": 0,
                "title": separator,
                "titleStyle": "99",
                "textOptions": [{"type": 99, "text": separator, "seqno": 999, "currentGameState": state}],
            }
            return {"result": {"textRelayData": {
                "gameId": game.source_game_id,
                "inn": inning,
                "homeOrAway": "0",
                "currentGameState": state,
                "lastValidMetricOption": {"awayTeamWinRate": rates[0], "homeTeamWinRate": rates[1]},
                "textRelays": [terminal] if marker else [],
            }}}

        cases = (
            ("regulation", game, payload(inning=9, outs=3, away_score=5, home_score=4), True),
            ("observed_ordinal", game, payload(inning=9, outs=3, away_score=5, home_score=2, relay_no=95), True),
            ("walkoff", game, payload(inning=9, outs=1, away_score=4, home_score=5), True),
            ("extra_inning", game, payload(inning=12, outs=3, away_score=7, home_score=6), True),
            ("tie", game, payload(inning=9, outs=3, away_score=4, home_score=4, rates=(50, 50)), True),
            ("no_terminal_marker", game, payload(inning=9, outs=3, away_score=5, home_score=4, marker=False), False),
            ("suspended", replace(game, official_status="postponed"), payload(inning=9, outs=3, away_score=5, home_score=4), False),
            ("cancelled", replace(game, official_status="cancelled"), payload(inning=9, outs=3, away_score=5, home_score=4), False),
        )
        for name, scheduled_game, relay_payload, expected in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                cache = SourceSnapshotCache(tmp, clock=lambda: datetime(2026, 7, 9, 22, tzinfo=KST))
                cache.store(
                    source="naver",
                    game_date=game.game_date,
                    game_id=game.game_id,
                    kind="relay",
                    endpoint="https://example.test/relay",
                    params={},
                    payload=relay_payload,
                    http_metadata={},
                    normalized=({"game_id": game.game_id},),
                )
                envelope = cache.read("naver", game.game_date, game.game_id, "relay")
                self.assertEqual(sources._relay_snapshot_complete(envelope, scheduled_game), expected)

    def test_exact_reviewed_exclusion_can_cover_only_its_known_game(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = self._cache_complete_game(root / "sources", include_record=False)
            exclusions = root / "exclusions.json"
            exclusions.write_text(json.dumps({"schema_version": 1, "reviewed_exclusions": [{"game_id": "20260709-LG-HH", "reason": "Fixture evidence reviewed as unavailable", "reviewer": "Fixture Reviewer", "reviewed_on": "2026-07-15"}]}), encoding="utf-8")
            report = SourcePreflight(cache, primary_cache=root / "primary", lineup_root=root / "lineups").run(start=date(2026, 6, 19), end=date(2026, 7, 9), session_path=FIXTURES / "session_inventory.jsonl", approved_exclusions_path=exclusions)
            self.assertTrue(report["ready"])
            self.assertEqual(report["excluded_game_count"], 1)

    def test_inventory_write_is_atomic_deterministic_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "inventory.json"
            report = {"schema_version": 1, "ready": False, "games": []}
            write_inventory(path, report)
            first = path.read_bytes()
            first_stat = path.stat().st_mtime_ns
            write_inventory(path, report)
            self.assertEqual(path.read_bytes(), first)
            self.assertEqual(path.stat().st_mtime_ns, first_stat)
            self.assertFalse(any(p.name.startswith(".inventory.json") for p in path.parent.iterdir()))


class ToolEntrypointTest(unittest.TestCase):
    def test_cache_sources_second_run_reports_hits_without_transport_or_phantom_writes(self):
        responses = [
            FakeResponse(fixture("naver_schedule.json")),
            FakeResponse(fixture("naver_lineup.json")),
            FakeResponse({"result": {"starters": []}}),
            FakeResponse(fixture("naver_record.json")),
            FakeResponse(fixture("naver_relay.json")),
        ]
        transport = FakeTransport(responses)
        client = NaverHttpClient(
            transport=transport,
            max_attempts=1,
            rate_limit_seconds=0,
        )

        with tempfile.TemporaryDirectory() as tmp:
            argv = [
                "cache-sources",
                "--start", "2026-07-09",
                "--end", "2026-07-09",
                "--cache-root", tmp,
            ]
            with patch("analysis_tools.model_v2.cli.NaverHttpClient", return_value=client):
                first_stdout = StringIO()
                with redirect_stdout(first_stdout):
                    self.assertEqual(cli_main(argv), 0)
                first_call_count = len(transport.calls)

                second_stdout = StringIO()
                with redirect_stdout(second_stdout):
                    self.assertEqual(cli_main(argv), 0)

            first = json.loads(first_stdout.getvalue())
            second = json.loads(second_stdout.getvalue())
            self.assertEqual(first_call_count, 5)
            self.assertEqual(len(transport.calls), first_call_count)
            self.assertEqual(
                (first["snapshots_written"], first["snapshots_available"], first["cache_hits"]),
                (5, 5, 0),
            )
            self.assertEqual(
                (second["snapshots_written"], second["snapshots_available"], second["cache_hits"]),
                (0, 5, 5),
            )

    def test_repo_root_entrypoint_requires_no_pythonpath_and_expected_errors_have_no_traceback(self):
        root = Path(__file__).parents[2]
        result = subprocess.run(
            [str(root / ".venv" / "bin" / "python"), "tools/model_v2.py", "preflight-sources", "--start", "2026-07-10", "--end", "2026-07-09"],
            cwd=root,
            text=True,
            capture_output=True,
            env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("start date must not be after end date", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
