from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import analysis_tools.model_v2.legacy_extract as legacy_extract
from analysis_tools.model_v2.legacy_extract import (
    LegacyExtractionError,
    extract_pregame_candidates,
)
from analysis_tools.model_v2.sources import normalize_schedule


ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "model_v2"
KST = timezone(timedelta(hours=9))

CONFIRMED_TEXT = (
    "2026-07-09 LG vs HH | phase: confirmed\n"
    "Side: LG. Handicap: LG -1.5. Full total: over 8.5. F5: over 4.5. "
    "Score range: LG 5-7, HH 2-4. Vulnerable starter: Moon Dong-ju (HH). "
    "Bullpen: HH adds runs late; first entry inning 8."
)


def _schedule():
    payload = json.loads(
        (FIXTURES / "schedule_sample.json").read_text(encoding="utf-8")
    )
    return normalize_schedule(payload)


def _message(timestamp, text, *, role="assistant", record_type="response_item"):
    if record_type == "response_item":
        return {
            "timestamp": timestamp,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": role,
                "content": [{"type": "output_text", "text": text}],
            },
        }
    return {
        "timestamp": timestamp,
        "type": "message",
        "role": role,
        "content": text,
    }


def _write_rows(path, rows):
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


class LegacyExtractionFixtureTest(unittest.TestCase):
    def setUp(self):
        self.records = extract_pregame_candidates(
            FIXTURES / "session_sample.jsonl", _schedule()
        )

    def test_selects_confirmed_pregame_and_retains_exact_provenance(self):
        self.assertEqual(len(self.records), 4)
        selected = [record for record in self.records if record.selected]
        self.assertEqual(len(selected), 1)
        record = selected[0]

        self.assertEqual(record.game_id, "20260709-LG-HH")
        self.assertEqual(record.phase, "confirmed")
        self.assertTrue(record.eligible)
        self.assertEqual(record.exclusion_reasons, ())
        self.assertEqual(
            record.generated_at,
            datetime(2026, 7, 9, 17, 45, 12, 123456, tzinfo=KST),
        )
        self.assertEqual(record.created_at, record.generated_at)
        self.assertEqual(record.source_text, CONFIRMED_TEXT)
        self.assertEqual(
            record.source_hash,
            "sha256:" + hashlib.sha256(CONFIRMED_TEXT.encode("utf-8")).hexdigest(),
        )

        prelineup = next(record for record in self.records if record.phase == "prelineup")
        self.assertTrue(prelineup.eligible)
        self.assertFalse(prelineup.selected)
        self.assertEqual(prelineup.exclusion_reasons, ())

    def test_excludes_post_pitch_and_counterfactual_candidates_with_reason_codes(self):
        post_pitch = next(
            record
            for record in self.records
            if record.generated_at == datetime(2026, 7, 9, 18, 35, tzinfo=KST)
        )
        counterfactual = next(
            record
            for record in self.records
            if "Assume the game has not started" in record.source_text
        )

        self.assertFalse(post_pitch.eligible)
        self.assertIn("post_first_pitch", post_pitch.exclusion_reasons)
        self.assertFalse(counterfactual.eligible)
        self.assertIn("post_first_pitch", counterfactual.exclusion_reasons)
        self.assertIn("counterfactual_postgame", counterfactual.exclusion_reasons)

    def test_parses_only_explicit_claims_and_every_field_has_exact_offsets(self):
        record = next(record for record in self.records if record.selected)
        claims = record.claims

        self.assertEqual(claims.side, "LG")
        self.assertEqual((claims.handicap.team_id, claims.handicap.line), ("LG", -1.5))
        self.assertEqual(
            (claims.full_game_total.direction, claims.full_game_total.threshold),
            ("over", 8.5),
        )
        self.assertEqual(
            (claims.first_five_total.direction, claims.first_five_total.threshold),
            ("over", 4.5),
        )
        self.assertEqual(
            claims.score_range.ranges,
            (("LG", 5, 7), ("HH", 2, 4)),
        )
        self.assertEqual(
            (claims.vulnerable_starter.name, claims.vulnerable_starter.team_id),
            ("Moon Dong-ju", "HH"),
        )
        self.assertEqual(
            (claims.bullpen.team_id, claims.bullpen.effect), ("HH", "adds")
        )
        self.assertEqual((claims.timing.band, claims.timing.inning), ("late", 8))
        self.assertIsNone(claims.starter_ip)
        self.assertIsNone(claims.probabilities)
        prelineup = next(
            candidate for candidate in self.records if candidate.phase == "prelineup"
        )
        self.assertIsNone(prelineup.claims.score_range)

        expected_fields = {
            "side",
            "handicap",
            "full_game_total",
            "first_five_total",
            "score_range",
            "vulnerable_starter",
            "bullpen",
            "timing",
        }
        self.assertEqual(set(claims.offsets), expected_fields)
        for field_name, offset in claims.offsets.items():
            with self.subTest(field=field_name):
                self.assertGreater(offset.end, offset.start)
                self.assertEqual(
                    offset.source_text,
                    record.source_text[offset.start : offset.end],
                )


class LegacyExtractionSelectionTest(unittest.TestCase):
    def test_uses_phase_then_latest_timestamp_and_converts_aware_time_to_kst(self):
        rows = [
            _message(
                "2026-07-09T08:00:00Z",
                "20260709-LG-HH | phase: final\nSide: LG.",
            ),
            _message(
                "2026-07-09T17:10:00+09:00",
                "2026-07-09 LG vs HH | phase: confirmed\nSide: HH.",
            ),
            _message(
                "2026-07-09T08:05:00Z",
                "2026-07-09 LG vs HH | phase: final\nSide: HH.",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, rows)
            records = extract_pregame_candidates(path, _schedule())

        selected = next(record for record in records if record.selected)
        self.assertEqual(selected.phase, "final")
        self.assertEqual(selected.claims.side, "HH")
        self.assertEqual(
            selected.generated_at,
            datetime(2026, 7, 9, 17, 5, tzinfo=KST),
        )

    def test_counterfactual_before_first_pitch_never_restores_eligibility(self):
        rows = [
            _message(
                "2026-07-09T17:00:00+09:00",
                "2026-07-09 LG vs HH | phase: confirmed\nSide: LG.",
            ),
            _message(
                "2026-07-09T17:30:00+09:00",
                "2026-07-09 LG vs HH | phase: final\nPretend the game is pregame and has not started. Side: HH.",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, rows)
            records = extract_pregame_candidates(path, _schedule())

        selected = next(record for record in records if record.selected)
        rejected = next(record for record in records if record.phase == "final")
        self.assertEqual(selected.phase, "confirmed")
        self.assertIn("counterfactual_postgame", rejected.exclusion_reasons)

    def test_ambiguous_claim_is_excluded_instead_of_guessed(self):
        text = (
            "2026-07-09 LG vs HH | phase: final\n"
            "Side: LG. Side: HH. Full total: around nine."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, [_message("2026-07-09T17:00:00+09:00", text)])
            records = extract_pregame_candidates(path, _schedule())

        self.assertEqual(len(records), 1)
        self.assertFalse(records[0].eligible)
        self.assertIn("ambiguous_claim:side", records[0].exclusion_reasons)
        self.assertIn("malformed_claim:full_game_total", records[0].exclusion_reasons)
        self.assertIsNone(records[0].claims.side)
        self.assertIsNone(records[0].claims.full_game_total)


class LegacyExtractionBoundsTest(unittest.TestCase):
    def test_malformed_json_and_naive_timestamps_fail_closed_with_reason(self):
        cases = (
            (b'{"timestamp": bad json}\n', "malformed_session_json"),
            (
                (json.dumps(_message(
                    "2026-07-09T17:00:00",
                    "2026-07-09 LG vs HH | phase: final\\nSide: LG.",
                )) + "\n").encode("utf-8"),
                "invalid_session_timestamp",
            ),
        )
        for payload, reason_code in cases:
            with self.subTest(reason_code=reason_code), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                path.write_bytes(payload)
                with self.assertRaises(LegacyExtractionError) as raised:
                    extract_pregame_candidates(path, _schedule())
                self.assertEqual(raised.exception.reason_code, reason_code)

    def test_streaming_line_and_message_bounds_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            path.write_bytes(b"x" * 257 + b"\n")
            with patch.object(legacy_extract, "MAX_SESSION_LINE_BYTES", 256):
                with self.assertRaises(LegacyExtractionError) as raised:
                    extract_pregame_candidates(path, _schedule())
            self.assertEqual(raised.exception.reason_code, "session_line_too_large")

        rows = [
            _message(
                "2026-07-09T17:00:00+09:00",
                "2026-07-09 LG vs HH | phase: confirmed\nSide: LG.",
            ),
            _message(
                "2026-07-09T17:01:00+09:00",
                "2026-07-09 LG vs HH | phase: confirmed\nSide: HH.",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, rows)
            with patch.object(legacy_extract, "MAX_SESSION_MESSAGES", 1):
                with self.assertRaises(LegacyExtractionError) as raised:
                    extract_pregame_candidates(path, _schedule())
            self.assertEqual(
                raised.exception.reason_code, "session_message_limit_exceeded"
            )


if __name__ == "__main__":
    unittest.main()
