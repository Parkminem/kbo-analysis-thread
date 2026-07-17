from dataclasses import replace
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


class _CountingLookup(dict):
    def __init__(self, values):
        super().__init__(values)
        self.get_calls = 0

    def get(self, key, default=None):
        self.get_calls += 1
        return super().get(key, default)


class _CountingText(str):
    def __new__(cls, value):
        instance = super().__new__(cls, value)
        instance.inspected_characters = 0
        return instance

    def find(self, sub, start=0, end=None):
        stop = len(self) if end is None else end
        self.inspected_characters += max(0, stop - start)
        return -1

    def rfind(self, sub, start=0, end=None):
        stop = len(self) if end is None else end
        self.inspected_characters += max(0, stop - start)
        return -1

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, step = key.indices(len(self))
            self.inspected_characters += len(range(start, stop, step))
            return ""
        return super().__getitem__(key)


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

        expected_offsets = {
            "side": (39, 47, "Side: LG"),
            "handicap": (49, 66, "Handicap: LG -1.5"),
            "full_game_total": (68, 88, "Full total: over 8.5"),
            "first_five_total": (90, 102, "F5: over 4.5"),
            "score_range": (104, 131, "Score range: LG 5-7, HH 2-4"),
            "vulnerable_starter": (
                133,
                170,
                "Vulnerable starter: Moon Dong-ju (HH)",
            ),
            "bullpen": (172, 198, "Bullpen: HH adds runs late"),
            "timing": (194, 220, "late; first entry inning 8"),
        }
        self.assertEqual(set(claims.offsets), set(expected_offsets))
        for field_name, expected in expected_offsets.items():
            with self.subTest(field=field_name):
                offset = claims.offsets[field_name]
                self.assertEqual(
                    (offset.start, offset.end, offset.source_text),
                    expected,
                )
                self.assertGreater(offset.start, 0)
                self.assertLess(offset.end - offset.start, len(record.source_text))


class LegacyExtractionSelectionTest(unittest.TestCase):
    def test_accepts_canonical_full_team_name_in_side_claim(self):
        text = (
            "2026-07-09 LG vs Hanwha Eagles | phase: confirmed\n"
            "Side: Hanwha Eagles."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, [_message("2026-07-09T17:00:00+09:00", text)])
            record = extract_pregame_candidates(path, _schedule())[0]

        self.assertTrue(record.selected)
        self.assertTrue(record.eligible)
        self.assertEqual(record.claims.side, "HH")
        self.assertEqual(record.claims.offsets["side"].text, "Side: Hanwha Eagles")

    def test_projected_final_scores_are_valid_pregame_score_claims(self):
        cases = (
            (
                "english_projected",
                "Projected final score: LG 5, HH 3",
                "Projected final score: LG 5, HH 3",
                33,
                66,
            ),
            (
                "english_predicted",
                "Predicted final score: LG 5, HH 3",
                "Predicted final score: LG 5, HH 3",
                33,
                66,
            ),
            (
                "korean_expected",
                "예상 최종 스코어: LG 5, HH 3",
                "예상 최종 스코어: LG 5, HH 3",
                33,
                54,
            ),
            (
                "korean_predicted",
                "예측 최종 점수: LG 5, HH 3",
                "예측 최종 점수: LG 5, HH 3",
                33,
                53,
            ),
            (
                "confirmed_lineup_context",
                "Confirmed lineup, projected final score: LG 5, HH 3",
                "projected final score: LG 5, HH 3",
                51,
                84,
            ),
            (
                "korean_confirmed_lineup_context",
                "라인업 확정, 예상 최종 점수: LG 5, HH 3",
                "예상 최종 점수: LG 5, HH 3",
                41,
                61,
            ),
        )
        for name, message_text, score_text, expected_start, expected_end in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                text = (
                    "20260709LGHH02026 | phase: final\n"
                    f"{message_text}. Side: LG."
                )
                _write_rows(
                    path,
                    [_message("2026-07-09T17:00:00+09:00", text)],
                )
                record = extract_pregame_candidates(path, _schedule())[0]

            self.assertTrue(record.eligible)
            self.assertTrue(record.selected)
            self.assertNotIn(
                "counterfactual_postgame", record.exclusion_reasons
            )
            self.assertEqual(
                record.claims.score.scores,
                (("LG", 5), ("HH", 3)),
            )
            score_offset = record.claims.offsets["score"]
            self.assertEqual(
                (score_offset.start, score_offset.end, score_offset.source_text),
                (expected_start, expected_end, score_text),
            )

    def test_actual_final_score_markers_remain_postgame_leakage(self):
        postgame_markers = (
            "Final score: LG 5, HH 3.",
            "Actual final score: LG 5, HH 3.",
            "Reported final score: LG 5, HH 3.",
            "Result report: Projected final score: LG 5, HH 3.",
            "Projected final score reported as LG 5, HH 3.",
            "Final result: LG 5, HH 3.",
            "실제 최종 스코어: LG 5, HH 3.",
            "공식 최종 점수: LG 5, HH 3.",
            "경기 결과: 예상 최종 스코어 LG 5, HH 3.",
            "최종 결과: LG 5, HH 3.",
        )
        for marker in postgame_markers:
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                text = (
                    "20260709LGHH02026 | phase: final\n"
                    f"{marker} Side: LG."
                )
                _write_rows(
                    path,
                    [_message("2026-07-09T17:00:00+09:00", text)],
                )
                record = extract_pregame_candidates(path, _schedule())[0]

            self.assertFalse(record.eligible)
            self.assertFalse(record.selected)
            self.assertIn(
                "counterfactual_postgame", record.exclusion_reasons
            )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            text = (
                "20260709LGHH02026 | phase: final\n"
                "Projected final score: LG 5, HH 3. Side: LG."
            )
            _write_rows(
                path,
                [_message("2026-07-09T18:30:00+09:00", text)],
            )
            record = extract_pregame_candidates(path, _schedule())[0]

        self.assertFalse(record.eligible)
        self.assertFalse(record.selected)
        self.assertIn("post_first_pitch", record.exclusion_reasons)
        self.assertNotIn("counterfactual_postgame", record.exclusion_reasons)

    def test_multiline_score_claims_keep_exact_bounded_offsets(self):
        score_text = "Projected score:\nLG 5\nHH 3"
        range_text = "Score range:\nLG 5-7\nHH 2-4"
        text = (
            "20260709LGHH02026 | phase: final\n"
            f"{score_text}\n{range_text}\nSide: LG."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, [_message("2026-07-09T17:00:00+09:00", text)])
            record = extract_pregame_candidates(path, _schedule())[0]

        self.assertTrue(record.eligible)
        self.assertTrue(record.selected)
        self.assertEqual(record.claims.score.scores, (("LG", 5), ("HH", 3)))
        self.assertEqual(
            record.claims.score_range.ranges,
            (("LG", 5, 7), ("HH", 2, 4)),
        )
        self.assertEqual(
            (
                record.claims.offsets["score"].start,
                record.claims.offsets["score"].end,
                record.claims.offsets["score"].source_text,
            ),
            (33, 59, score_text),
        )
        self.assertEqual(
            (
                record.claims.offsets["score_range"].start,
                record.claims.offsets["score_range"].end,
                record.claims.offsets["score_range"].source_text,
            ),
            (60, 86, range_text),
        )

    def test_repeated_score_labels_have_linear_bounded_body_work(self):
        game = _schedule()[0]
        team_pattern, aliases = legacy_extract._team_pattern(game)
        sizes = (28 * 1024, 56 * 1024, 112 * 1024)
        cases = (
            (
                "score",
                "Score: LG 5 HH 3 ",
                legacy_extract._parse_score,
            ),
            (
                "score_range",
                "Score range: LG 5-7 HH 2-4 ",
                legacy_extract._parse_score_range,
            ),
        )
        for name, unit, parser in cases:
            with self.subTest(field=name):
                counts = []
                for size in sizes:
                    payload = (unit * (size // len(unit) + 1))[:size]
                    text = _CountingText(payload)
                    parser(text, game, team_pattern, aliases)
                    counts.append(text.inspected_characters)

                self.assertLessEqual(counts[1], counts[0] * 2.2 + 256)
                self.assertLessEqual(counts[2], counts[1] * 2.2 + 256)
                self.assertLessEqual(counts[2], sizes[2] * 32)

    def test_result_unknown_counterfactual_variants_never_restore_eligibility(self):
        counterfactual_texts = (
            "Assume the result is unknown.",
            "Suppose the result is unknown.",
            "PRETEND: THE RESULT, IS UNKNOWN!",
            "Analyze as if the result were unknown.",
            "Analyse this matchup as though the result was unknown.",
            "Evaluate the game as if it had not started.",
            "Assess as though this were pregame.",
            "Model this matchup as though the outcome were unknown.",
            "Review it as if the game had not begun.",
            "Ignore the result and analyze this as pregame.",
            "Disregard the known outcome; reassess this as a pre-game game.",
            "Ignore the outcome and re-analyze it as pregame.",
            "Set aside the known outcome and redo the pregame analysis.",
            "결과를 무시하고 경기 전처럼 분석해.",
            "최종 결과는 제외하고 프리게임으로 다시 분석해.",
            "Suppose, the game hasn't started!",
            "Pretend: game not started.",
            "Pretend this is pre-game.",
            "ASSUME: PREGAME!",
        )
        rows = [
            _message(
                "2026-07-09T17:00:00+09:00",
                "20260709LGHH02026 | phase: confirmed\nSide: LG.",
            ),
        ]
        rows.extend(
            _message(
                f"2026-07-09T17:{10 + index:02d}:00+09:00",
                f"20260709LGHH02026 | phase: final\n{text} Side: HH.",
            )
            for index, text in enumerate(counterfactual_texts)
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, rows)
            records = extract_pregame_candidates(path, _schedule())

        selected = next(record for record in records if record.selected)
        counterfactuals = [record for record in records if record.phase == "final"]
        self.assertEqual(selected.phase, "confirmed")
        self.assertEqual(len(counterfactuals), len(counterfactual_texts))
        for record in counterfactuals:
            self.assertFalse(record.eligible)
            self.assertIn("counterfactual_postgame", record.exclusion_reasons)

    def test_game_id_does_not_override_conflicting_explicit_identity_facts(self):
        rows = [
            _message(
                "2026-07-09T17:00:00+09:00",
                "20260709LGHH02026 | phase: confirmed\nSide: LG.",
            ),
            _message(
                "2026-07-09T17:30:00+09:00",
                "2026-07-10 KT-v-SK | 20260709LGHH02026 | phase: final\nSide: LG.",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, rows)
            records = extract_pregame_candidates(path, _schedule())

        valid = next(record for record in records if record.phase == "confirmed")
        conflicting = next(record for record in records if record.phase == "final")
        self.assertTrue(valid.selected)
        self.assertTrue(valid.eligible)
        self.assertFalse(conflicting.selected)
        self.assertFalse(conflicting.eligible)
        self.assertIn("conflicting_game_identity", conflicting.exclusion_reasons)

    def test_conflicting_game_id_and_other_scheduled_header_are_ambiguous(self):
        schedule = (
            {
                "game_id": "20260709-LG-HH-G1",
                "away_team_id": "LG",
                "home_team_id": "HH",
                "first_pitch": "2026-07-09T18:30:00+09:00",
            },
            {
                "game_id": "20260709-KT-SSG-G1",
                "away_team_id": "KT",
                "home_team_id": "SSG",
                "first_pitch": "2026-07-09T18:30:00+09:00",
            },
        )
        text = (
            "2026-07-09 KT vs SSG | 20260709-LG-HH-G1 | phase: final\n"
            "Side: LG."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, [_message("2026-07-09T17:00:00+09:00", text)])
            with self.assertRaises(LegacyExtractionError) as raised:
                extract_pregame_candidates(path, schedule)

        self.assertEqual(raised.exception.reason_code, "ambiguous_game_match")

    def test_identity_date_is_scoped_to_matchup_header_not_analysis_history(self):
        rows = [
            _message(
                "2026-07-09T17:00:00+09:00",
                "2026-07-09 LG vs HH | phase: final. "
                "Starter form since 2026-07-01. Side: LG.",
            ),
            _message(
                "2026-07-09T17:10:00+09:00",
                "2026-07-10 LG vs HH | 20260709LGHH02026 | phase: final\n"
                "Starter form since 2026-07-09. Side: HH.",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, rows)
            records = extract_pregame_candidates(path, _schedule())

        historical_context = records[0]
        conflicting_header = records[1]
        self.assertTrue(historical_context.eligible)
        self.assertTrue(historical_context.selected)
        self.assertEqual(historical_context.claims.side, "LG")
        self.assertFalse(conflicting_header.eligible)
        self.assertFalse(conflicting_header.selected)
        self.assertIn(
            "conflicting_game_identity", conflicting_header.exclusion_reasons
        )

    def test_identity_uses_matchup_syntax_and_accepts_split_header_date(self):
        cases = (
            ("versus", "2026-07-09\nLG vs HH"),
            ("dash_v", "2026-07-09\nLG-v-HH"),
            ("korean_infix", "2026-07-09\nLG 대 HH"),
            ("korean_suffix", "2026-07-09\nLG-HH 대결"),
        )
        for name, header in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                text = (
                    f"{header} | phase: final\n"
                    "KT was mentioned only as historical context. Side: LG."
                )
                _write_rows(
                    path,
                    [_message("2026-07-09T17:00:00+09:00", text)],
                )
                records = extract_pregame_candidates(path, _schedule())

            self.assertEqual(len(records), 1)
            self.assertTrue(records[0].eligible)
            self.assertTrue(records[0].selected)
            self.assertEqual(records[0].claims.side, "LG")

    def test_candidate_like_identity_conflict_is_retained_with_reason(self):
        text = (
            "2026-07-10\nLG vs HH | phase: final\n"
            "Side: LG. Full total: under 8.5."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, [_message("2026-07-09T17:00:00+09:00", text)])
            records = extract_pregame_candidates(path, _schedule())

        self.assertEqual(len(records), 1)
        self.assertFalse(records[0].eligible)
        self.assertFalse(records[0].selected)
        self.assertIn("conflicting_game_identity", records[0].exclusion_reasons)

    def test_primary_identity_headers_ignore_contextual_comparison_matchups(self):
        cases = (
            (
                "markdown_label",
                "## 2026-07-09\n"
                "Matchup: LG vs HH | phase: final\n"
                "For comparison, KT vs SSG had a similar bullpen profile.\n"
                "Side: LG.",
            ),
            (
                "korean_label",
                "## 2026-07-09\n"
                "경기: LG 대 HH | phase: final\n"
                "비교: KT-v-SSG 불펜 흐름은 달랐다.\n"
                "Side: LG.",
            ),
            (
                "near_document_start",
                "2026-07-09 LG-HH 대결 | phase: final\n"
                "For comparison: KT vs SSG. Side: LG.",
            ),
        )
        for name, text in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                _write_rows(
                    path,
                    [_message("2026-07-09T17:00:00+09:00", text)],
                )
                records = extract_pregame_candidates(path, _schedule())

            self.assertEqual(len(records), 1)
            self.assertTrue(records[0].eligible)
            self.assertTrue(records[0].selected)
            self.assertEqual(records[0].claims.side, "LG")

        conflicting = (
            "## 2026-07-10\n"
            "Matchup: KT vs SSG | 20260709LGHH02026 | phase: final\n"
            "For comparison, LG vs HH. Side: LG."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(
                path,
                [_message("2026-07-09T17:00:00+09:00", conflicting)],
            )
            record = extract_pregame_candidates(path, _schedule())[0]

        self.assertFalse(record.eligible)
        self.assertFalse(record.selected)
        self.assertIn("conflicting_game_identity", record.exclusion_reasons)

    def test_negated_mentions_are_local_and_do_not_become_positive_claims(self):
        cases = (
            (
                "english",
                "Avoid LG -1.5. Handicap: HH +1.5. "
                "Bullpen: HH does not add runs. Timing: late.",
            ),
            (
                "korean",
                "LG -1.5는 피한다. Handicap: HH +1.5. "
                "불펜: HH 실점하지 않는다. Timing: late.",
            ),
        )
        for name, claims_text in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                text = (
                    "2026-07-09 LG vs HH | phase: final\n"
                    f"Side: LG. Full total: over 8.5. {claims_text}"
                )
                _write_rows(
                    path,
                    [_message("2026-07-09T17:00:00+09:00", text)],
                )
                record = extract_pregame_candidates(path, _schedule())[0]

            self.assertTrue(record.eligible)
            self.assertEqual(
                (record.claims.handicap.team_id, record.claims.handicap.line),
                ("HH", 1.5),
            )
            self.assertIsNone(record.claims.bullpen)
            self.assertEqual(record.claims.timing.band, "late")
            self.assertEqual(record.claims.side, "LG")
            self.assertEqual(record.claims.full_game_total.direction, "over")

    def test_local_negation_guards_cover_english_and_korean_variants(self):
        cases = (
            ("handicap_not_recommended", "LG -1.5 is not recommended.", "handicap"),
            ("handicap_korean", "LG -1.5는 추천하지 않는다.", "handicap"),
            (
                "bullpen_not_expected",
                "Bullpen: HH is not expected to add runs.",
                "bullpen",
            ),
            (
                "bullpen_korean_more",
                "불펜: HH 실점을 더하지 않는다.",
                "bullpen",
            ),
            (
                "bullpen_korean_none",
                "불펜: HH 추가 실점은 없다.",
                "bullpen",
            ),
        )
        for name, negated_text, field_name in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                text = (
                    "2026-07-09 LG vs HH | phase: final\n"
                    f"Side: LG. Full total: over 8.5. {negated_text}"
                )
                _write_rows(
                    path,
                    [_message("2026-07-09T17:00:00+09:00", text)],
                )
                record = extract_pregame_candidates(path, _schedule())[0]

            self.assertTrue(record.eligible)
            self.assertIsNone(getattr(record.claims, field_name))
            self.assertEqual(record.claims.side, "LG")
            self.assertEqual(record.claims.full_game_total.direction, "over")

    def test_claim_local_rejection_and_absence_sentinels_are_conservative(self):
        cases = (
            (
                "english_handicap_prefix",
                "Do not bet LG -1.5. Full total: under 7.5.",
                "handicap",
                "full_game_total",
            ),
            (
                "korean_handicap_postfix",
                "LG -1.5는 베팅하지 않는다. Full total: under 7.5.",
                "handicap",
                "full_game_total",
            ),
            (
                "english_total_postfix",
                "Full total: over 8.5 is not recommended. Handicap: HH +1.5.",
                "full_game_total",
                "handicap",
            ),
            (
                "korean_total_postfix",
                "Full total: over 8.5는 추천하지 않는다. Handicap: HH +1.5.",
                "full_game_total",
                "handicap",
            ),
        )
        for name, claims_text, rejected_field, retained_field in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                text = (
                    "2026-07-09 LG vs HH | phase: final\n"
                    f"Side: LG. Timing: late. {claims_text}"
                )
                _write_rows(
                    path,
                    [_message("2026-07-09T17:00:00+09:00", text)],
                )
                record = extract_pregame_candidates(path, _schedule())[0]

            self.assertTrue(record.eligible)
            self.assertIsNone(getattr(record.claims, rejected_field))
            self.assertIsNotNone(getattr(record.claims, retained_field))
            self.assertEqual(record.claims.side, "LG")
            self.assertEqual(record.claims.timing.band, "late")
            self.assertFalse(
                any(reason.endswith(rejected_field) for reason in record.exclusion_reasons)
            )

        for sentinel in ("none", "null", "N/A", "없음", "해당 없음"):
            with self.subTest(sentinel=sentinel), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                text = (
                    "2026-07-09 LG vs HH | phase: final\n"
                    "Side: LG. Full total: under 7.5. "
                    f"Vulnerable starter: {sentinel}. Timing: late."
                )
                _write_rows(
                    path,
                    [_message("2026-07-09T17:00:00+09:00", text)],
                )
                record = extract_pregame_candidates(path, _schedule())[0]

            self.assertTrue(record.eligible)
            self.assertIsNone(record.claims.vulnerable_starter)
            self.assertEqual(record.claims.full_game_total.direction, "under")
            self.assertEqual(record.claims.timing.band, "late")
            self.assertNotIn(
                "malformed_claim:vulnerable_starter", record.exclusion_reasons
            )

    def test_common_rejection_guard_applies_to_every_claim_parser(self):
        cases = (
            ("side", "Do not pick: LG.", "Handicap: HH +1.5."),
            (
                "handicap",
                "Do not bet LG -1.5.",
                "Full total: under 7.5.",
            ),
            (
                "full_game_total",
                "Full total: over 8.5 is not recommended.",
                "Handicap: HH +1.5.",
            ),
            (
                "first_five_total",
                "F5: over 4.5 should be avoided.",
                "Handicap: HH +1.5.",
            ),
            (
                "score",
                "Do not use projected score: LG 5, HH 3.",
                "Full total: under 7.5.",
            ),
            (
                "score_range",
                "Score range: LG 5-7, HH 2-4 is not recommended.",
                "Full total: under 7.5.",
            ),
            (
                "vulnerable_starter",
                "Avoid vulnerable starter: Moon Dong-ju (HH).",
                "Full total: under 7.5.",
            ),
            ("bullpen", "Bullpen: not HH.", "Full total: under 7.5."),
            ("timing", "Do not use Timing: late.", "Handicap: HH +1.5."),
        )
        for field_name, rejected_text, retained_text in cases:
            with self.subTest(field=field_name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.jsonl"
                text = (
                    "2026-07-09 LG vs HH | phase: final\n"
                    f"{rejected_text} {retained_text}"
                )
                _write_rows(
                    path,
                    [_message("2026-07-09T17:00:00+09:00", text)],
                )
                record = extract_pregame_candidates(path, _schedule())[0]

            self.assertTrue(record.eligible)
            self.assertIsNone(getattr(record.claims, field_name))
            self.assertNotIn(field_name, record.claims.offsets)
            self.assertFalse(
                any(reason.endswith(field_name) for reason in record.exclusion_reasons)
            )

    def test_named_entity_placeholders_are_absent_not_malformed(self):
        cases = (
            ("side", "Side: {placeholder}."),
            (
                "vulnerable_starter",
                "Vulnerable starter: {placeholder}.",
            ),
            ("bullpen", "Bullpen: {placeholder}."),
        )
        placeholders = (
            "TBD",
            "TBA",
            "unknown",
            "to be determined",
            "to be announced",
            "not available",
            "미정",
            "추후 결정",
            "추후 발표",
            "정보 없음",
            "확인 불가",
            "none",
            "null",
            "없음",
        )
        for placeholder in placeholders:
            for field_name, template in cases:
                with (
                    self.subTest(field=field_name, placeholder=placeholder),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    path = Path(tmp) / "session.jsonl"
                    text = (
                        "2026-07-09 LG vs HH | phase: final\n"
                        f"{template.format(placeholder=placeholder)} "
                        "Full total: under 7.5. Timing: late."
                    )
                    _write_rows(
                        path,
                        [_message("2026-07-09T17:00:00+09:00", text)],
                    )
                    record = extract_pregame_candidates(path, _schedule())[0]

                self.assertTrue(record.eligible)
                self.assertIsNone(getattr(record.claims, field_name))
                self.assertNotIn(field_name, record.claims.offsets)
                self.assertNotIn(
                    f"malformed_claim:{field_name}", record.exclusion_reasons
                )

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

    def test_repeated_identity_headers_use_bounded_local_anchor_checks(self):
        repetitions = 40
        headers = "\n".join(
            "## 2026-07-09\nMatchup: LG vs HH" for _ in range(repetitions)
        )
        text = f"{headers}\nphase: final\nSide: LG."
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, [_message("2026-07-09T17:00:00+09:00", text)])
            with patch.object(
                legacy_extract,
                "_date_is_tied_to_anchor",
                wraps=legacy_extract._date_is_tied_to_anchor,
            ) as tied:
                records = extract_pregame_candidates(path, _schedule())

        self.assertEqual(len(records), 1)
        self.assertLessEqual(tied.call_count, repetitions * 6)

    def test_message_identity_is_parsed_once_against_an_indexed_schedule(self):
        game_count = 64
        first_pitch = datetime(2026, 1, 1, 18, 30, tzinfo=KST)
        schedule = []
        for index in range(game_count):
            game_time = first_pitch + timedelta(days=index)
            schedule.append(
                {
                    "game_id": f"{game_time:%Y%m%d}-LG-HH-G{index + 1}",
                    "away_team_id": "LG",
                    "home_team_id": "HH",
                    "first_pitch": game_time.isoformat(),
                }
            )
        text = (
            "2026-01-01 LG vs HH | 20260101-LG-HH-G1 | phase: final\n"
            "Side: LG."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, [_message("2026-01-01T17:00:00+09:00", text)])
            with (
                patch.object(
                    legacy_extract,
                    "_primary_message_matchups",
                    wraps=legacy_extract._primary_message_matchups,
                ) as matchups,
                patch.object(
                    legacy_extract,
                    "_explicit_message_dates",
                    wraps=legacy_extract._explicit_message_dates,
                ) as dates,
            ):
                records = extract_pregame_candidates(path, schedule)

        self.assertEqual(len(records), 1)
        self.assertTrue(records[0].selected)
        self.assertEqual(matchups.call_count, 1)
        self.assertEqual(dates.call_count, 1)

    def test_schedule_id_index_is_a_compact_flat_lookup(self):
        first_pitch = datetime(2026, 1, 1, 18, 30, tzinfo=KST)
        schedule = []
        for index in range(1_000):
            suffix = "X" * 180
            schedule.append(
                {
                    "game_id": f"G{index:04d}-{suffix}",
                    "source_game_id": f"S{index:04d}-{suffix}",
                    "away_team_id": "LG",
                    "home_team_id": "HH",
                    "first_pitch": (
                        first_pitch + timedelta(days=index)
                    ).isoformat(),
                }
            )

        games = legacy_extract._coerce_schedule(schedule)
        index = legacy_extract._build_schedule_index(games)

        self.assertTrue(hasattr(index, "game_ids_by_token"))
        self.assertEqual(len(index.game_ids_by_token), 2_000)
        self.assertEqual(
            sum(len(game_ids) for game_ids in index.game_ids_by_token.values()),
            2_000,
        )
        self.assertFalse(hasattr(index, "identity_trie"))

    def test_duplicate_identity_facts_are_deduplicated_before_candidate_join(self):
        def measure(repetitions):
            headers = "\n".join(
                "## 2026-07-09\nMatchup: LG vs HH"
                for _ in range(repetitions)
            )
            text = f"{headers}\nphase: final\nSide: LG."
            index = legacy_extract._build_schedule_index(_schedule())
            identity_lookup = _CountingLookup(index.games_by_identity)
            measured_index = replace(
                index,
                games_by_identity=identity_lookup,
            )
            with patch.object(
                legacy_extract,
                "_date_is_tied_to_anchor",
                wraps=legacy_extract._date_is_tied_to_anchor,
            ) as tied:
                identity = legacy_extract._parse_message_identity(
                    text, measured_index
                )
                candidates = legacy_extract._identity_candidates(
                    identity, measured_index
                )
            return identity, candidates, identity_lookup.get_calls, tied.call_count

        small = measure(4_000)
        large = measure(8_000)
        for identity, candidates, lookup_calls, _ in (small, large):
            self.assertEqual(len(identity.matchups), 1)
            self.assertEqual(len(identity.dates), 1)
            self.assertEqual(len(candidates), 1)
            self.assertEqual(lookup_calls, 1)
        self.assertGreater(small[3], 0)
        self.assertLessEqual(large[3], small[3] * 2 + 16)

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

    def test_ambiguous_side_and_starter_claims_keep_reason_and_source_offsets(self):
        text = (
            "2026-07-09 LG vs HH | phase: final\n"
            "Side: LG or HH. Vulnerable starter: Moon Dong-ju or Ryu Hyun-jin."
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, [_message("2026-07-09T17:00:00+09:00", text)])
            record = extract_pregame_candidates(path, _schedule())[0]

        self.assertFalse(record.eligible)
        self.assertIsNone(record.claims.side)
        self.assertIsNone(record.claims.vulnerable_starter)
        self.assertIn("ambiguous_claim:side", record.exclusion_reasons)
        self.assertIn(
            "ambiguous_claim:vulnerable_starter", record.exclusion_reasons
        )
        self.assertEqual(record.claims.offsets["side"].text, "Side: LG or HH")
        self.assertEqual(
            record.claims.offsets["vulnerable_starter"].text,
            "Vulnerable starter: Moon Dong-ju or Ryu Hyun-jin",
        )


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
            (
                (json.dumps(_message(
                    "9999-12-31T23:59:59-12:00",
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

    def test_aggregate_candidate_and_retained_source_bounds_fail_closed(self):
        text = "2026-07-09 LG vs HH | phase: final\nSide: LG."
        rows = [
            _message("2026-07-09T17:00:00+09:00", text),
            _message("2026-07-09T17:01:00+09:00", text),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, rows)
            with patch.object(
                legacy_extract, "MAX_RETAINED_CANDIDATES", 1
            ):
                with self.assertRaises(LegacyExtractionError) as raised:
                    extract_pregame_candidates(path, _schedule())
            self.assertEqual(raised.exception.reason_code, "candidate_limit_exceeded")
            self.assertEqual(raised.exception.line_number, 2)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            _write_rows(path, rows[:1])
            with patch.object(
                legacy_extract,
                "MAX_RETAINED_SOURCE_BYTES",
                len(text.encode("utf-8")) - 1,
            ):
                with self.assertRaises(LegacyExtractionError) as raised:
                    extract_pregame_candidates(path, _schedule())
            self.assertEqual(
                raised.exception.reason_code, "retained_source_bytes_exceeded"
            )
            self.assertEqual(raised.exception.line_number, 1)

    def test_schedule_timestamp_and_record_types_have_schedule_reason_codes(self):
        mapping = {
            "game_id": "20260709-LG-HH",
            "away_team_id": "LG",
            "home_team_id": "HH",
            "first_pitch": 123,
        }
        malformed_records = (
            ([mapping], "invalid_schedule_timestamp"),
            (
                [replace(_schedule()[0], first_pitch="bad")],
                "invalid_schedule_timestamp",
            ),
            ([replace(_schedule()[0], away_team_id=123)], "invalid_schedule"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            path.write_text("", encoding="utf-8")
            for schedule, reason_code in malformed_records:
                with self.subTest(reason_code=reason_code):
                    with self.assertRaises(LegacyExtractionError) as raised:
                        extract_pregame_candidates(path, schedule)
                    self.assertEqual(raised.exception.reason_code, reason_code)

    def test_aggregate_schedule_identity_character_bound_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            path.write_text("", encoding="utf-8")
            with patch.object(
                legacy_extract,
                "MAX_SCHEDULE_IDENTITY_CHARS",
                1,
            ):
                with self.assertRaises(LegacyExtractionError) as raised:
                    extract_pregame_candidates(path, _schedule())

        self.assertEqual(
            raised.exception.reason_code, "schedule_identity_limit_exceeded"
        )


if __name__ == "__main__":
    unittest.main()
