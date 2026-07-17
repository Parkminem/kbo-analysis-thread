from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime
import json
from pathlib import Path
from typing import get_type_hints
import unittest
from zoneinfo import ZoneInfo

from analysis_tools.model_v2.postgame import (
    BoxscoreEvidence,
    PitcherEvidence,
    PlayByPlayEvidence,
    PlayEventEvidence,
    PostgameNormalizationError,
    PostgameSource,
    Task6PostgameSource,
    TeamBattingLine,
    _resolve_baseruns,
    calculate_baseruns,
    calculate_baseruns_terms,
    _calculate_re24,
    normalize_postgame,
)
from analysis_tools.model_v2.reference_stats import validate_reference_statistics
from analysis_tools.model_v2.schemas import OfficialStatus, SourceSnapshot
from analysis_tools.model_v2.sources import (
    PitcherAppearance,
    RelayEvent,
    RecordRecord,
    ScheduleRecord,
    TeamBattingLine as SourceTeamBattingLine,
)


KST = ZoneInfo("Asia/Seoul")
FIXTURES = Path(__file__).parents[1] / "fixtures" / "model_v2"
REFERENCE = Path(__file__).parents[2] / "data" / "fitted" / "reference-stats-v1.json"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def timestamp(value):
    return datetime.fromisoformat(value)


class FixturePostgameSource:
    def __init__(self):
        self.snapshot_overrides = None

    def load_boxscore(self, payload):
        schedule_row = payload["schedule"]
        schedule = ScheduleRecord(
            schedule_row["game_id"],
            schedule_row["source_game_id"],
            date.fromisoformat(schedule_row["game_date"]),
            schedule_row["away_team_id"],
            schedule_row["home_team_id"],
            schedule_row["venue"],
            timestamp(schedule_row["first_pitch"]),
            schedule_row["official_status"],
        )
        batting = tuple(TeamBattingLine(**row) for row in payload["team_batting"])
        source_batting = tuple(
            SourceTeamBattingLine(
                row.team_id,
                row.runs,
                row.h,
                row.bb,
                row.hr,
                row.hbp,
                row.bb + row.hbp,
                row.doubles + row.triples + row.hr,
                row.gdp,
                row.lob,
                row.inning_runs,
            )
            for row in batting
        )
        pitchers = tuple(
            PitcherEvidence(**row) for row in payload["pitchers"]
        )
        source_pitchers = tuple(
            PitcherAppearance(
                row.team_id,
                row.player_id,
                row.player_name,
                row.starter,
                row.outs,
                row.runs,
                row.batters_faced,
                row.pitches,
                row.hits,
                row.walks,
                row.hit_by_pitch,
                row.walks + row.hit_by_pitch,
                row.home_runs,
                row.strikeouts,
            )
            for row in pitchers
        )
        record = RecordRecord(
            schedule.game_id,
            source_batting,
            source_pitchers,
            True,
            "final",
            (),
            "regular",
        )
        return BoxscoreEvidence(
            model_version=payload["model_version"],
            schedule=schedule,
            record=record,
            completed_at=timestamp(payload["completed_at"]),
            home_team_name=schedule_row["home_team_name"],
            away_team_name=schedule_row["away_team_name"],
            batting_lines=batting,
            pitcher_lines=pitchers,
        )

    def load_play_by_play(self, payload, game):
        if payload is None:
            return None
        return PlayByPlayEvidence(
            tuple(PlayEventEvidence(**row) for row in payload["events"]),
            expected_event_count=payload.get("expected_event_count"),
            complete=payload.get("complete", False),
        )

    def source_snapshots(self, boxscore, play_by_play):
        if self.snapshot_overrides is not None:
            return self.snapshot_overrides
        rows = [boxscore["snapshot"]]
        if play_by_play is not None:
            rows.append(play_by_play["snapshot"])
        return tuple(
            SourceSnapshot.model_validate(
                {**row, "captured_at": timestamp(row["captured_at"])}
            )
            for row in rows
        )


class BaseRunsTest(unittest.TestCase):
    def test_hand_calculation_exposes_every_fixed_formula_term(self):
        stats = TeamBattingLine(
            ab=36,
            h=10,
            doubles=2,
            triples=0,
            hr=1,
            bb=4,
            hbp=1,
            ibb=0,
            sb=0,
            cs=1,
            gdp=2,
            runs=5,
        )

        terms = calculate_baseruns_terms(stats)

        self.assertEqual(terms.total_bases, 15)
        self.assertEqual(terms.a, 14)
        self.assertEqual(terms.b, 12.5)
        self.assertEqual(terms.c, 29)
        self.assertEqual(terms.d, 1)
        self.assertEqual(terms.denominator, 41.5)
        self.assertAlmostEqual(terms.raw_value, 5.216867469879518, places=12)
        self.assertAlmostEqual(calculate_baseruns(stats), 5.216867469879518, places=12)
        self.assertAlmostEqual(calculate_baseruns(stats), 5.22, places=2)

    def test_zero_denominator_and_negative_raw_result_are_explicitly_bounded(self):
        empty = TeamBattingLine(
            ab=0, h=0, doubles=0, triples=0, hr=0,
            bb=0, hbp=0, ibb=0, sb=0, cs=0, gdp=0, runs=0,
        )
        terms = calculate_baseruns_terms(empty)
        self.assertEqual((terms.raw_value, terms.value, terms.handling), (0.0, 0.0, "zero_denominator"))
        self.assertEqual(_resolve_baseruns(1.0, -2.0, 3.0, 0.0), (-2.0, 0.0, "clamped_negative"))


class NormalizePostgameTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reference = validate_reference_statistics(REFERENCE)

    def setUp(self):
        self.boxscore = fixture("postgame_boxscore.json")
        self.play_by_play = fixture("postgame_play_by_play.json")
        self.source = FixturePostgameSource()

    def normalize(self):
        return normalize_postgame(
            self.boxscore,
            self.play_by_play,
            self.source,
            self.reference,
        )

    def test_protocol_is_runtime_checkable_and_fixture_source_conforms(self):
        self.assertIsInstance(self.source, PostgameSource)

    def test_normalizes_hand_checked_scores_starters_traffic_and_relievers(self):
        artifact = self.normalize()

        self.assertEqual(artifact.official_status, OfficialStatus.FINAL)
        self.assertEqual((artifact.final_score.home, artifact.final_score.away), (6, 5))
        self.assertEqual((artifact.first_five_score.home, artifact.first_five_score.away), (3, 3))
        self.assertEqual(
            [(row.inning, row.home, row.away) for row in artifact.inning_scores],
            [(1, 0, 1), (2, 2, 0), (3, 0, 1), (4, 1, 0), (5, 0, 1),
             (6, 0, 0), (7, 1, 1), (8, 1, 0), (9, 1, 1)],
        )
        starters = {row.team_id: row for row in artifact.starter_lines}
        self.assertEqual(
            {
                team: (
                    row.outs, row.batters_faced, row.pitches, row.hits,
                    row.doubles, row.triples, row.home_runs, row.walks,
                    row.hit_by_pitch, row.strikeouts, row.runs,
                )
                for team, row in starters.items()
            },
            {
                "LG": (15, 24, 91, 7, 2, 1, 1, 2, 0, 5, 4),
                "KT": (18, 27, 98, 7, 2, 0, 1, 3, 1, 6, 4),
            },
        )
        teams = {row.team_id: row for row in artifact.team_lines}
        self.assertEqual(
            {
                team: (
                    row.hits + row.walks + row.hit_by_pitch,
                    row.extra_base_hits,
                    row.grounded_into_double_plays,
                    row.left_on_base,
                )
                for team, row in teams.items()
            },
            {"LG": (15, 3, 2, 8), "KT": (14, 5, 1, 7)},
        )
        relievers = {row.player_id: row for row in artifact.reliever_lines}
        self.assertEqual(len(relievers), 3)
        self.assertEqual(min(row.entry_inning for row in relievers.values() if row.team_id == "LG"), 6)
        self.assertEqual(min(row.entry_inning for row in relievers.values() if row.team_id == "KT"), 7)
        self.assertEqual({
            player_id: (
                row.team_id, row.role, row.entry_inning, row.outs,
                row.pitches, row.inherited_runners, row.runs,
            )
            for player_id, row in relievers.items()
        }, {
            "LG-RP-01": ("LG", "MIDDLE", 6, 6, 29, 1, 1),
            "LG-RP-02": ("LG", "SETUP", 8, 4, 24, 0, 1),
            "KT-RP-01": ("KT", "CLOSER", 7, 9, 38, 0, 1),
        })

    def test_records_baseruns_re24_provenance_kst_and_reference_revision(self):
        artifact = self.normalize()

        base_runs = {row.team_id: row.value for row in artifact.base_runs}
        self.assertAlmostEqual(base_runs["LG"], 5.216867469879518, places=12)
        re24 = {row.team_id: row.value for row in artifact.re24}
        self.assertAlmostEqual(re24["LG"], 0.9546686580480828, places=12)
        self.assertAlmostEqual(re24["KT"], 1.4194532107861626, places=12)
        self.assertEqual(artifact.reference_stats_revision, self.reference.content_hash)
        self.assertEqual(artifact.completed_at.utcoffset().total_seconds(), 9 * 3600)
        self.assertEqual(
            [(str(row.source_url), row.sha256) for row in artifact.source_snapshots],
            [
                (self.boxscore["snapshot"]["source_url"], self.boxscore["snapshot"]["sha256"]),
                (self.play_by_play["snapshot"]["source_url"], self.play_by_play["snapshot"]["sha256"]),
            ],
        )

    def test_any_incomplete_play_state_omits_all_re24_and_records_quality_reason(self):
        for field in (
            "before_outs", "before_base_mask", "after_outs",
            "after_base_mask", "runs_on_play",
        ):
            with self.subTest(field=field):
                self.play_by_play = fixture("postgame_play_by_play.json")
                del self.play_by_play["events"][1][field]

                artifact = self.normalize()

                self.assertIsNone(artifact.re24)
                self.assertEqual(artifact.exclusion_reasons, ("re24_incomplete",))
                self.assertEqual(artifact.final_score.home, 6)

    def test_truncated_play_by_play_coverage_omits_all_re24(self):
        self.play_by_play["events"].pop()

        artifact = self.normalize()

        self.assertIsNone(artifact.re24)
        self.assertEqual(artifact.exclusion_reasons, ("re24_incomplete",))

    def test_normalizer_accepts_legal_unplayed_home_half(self):
        self.boxscore["team_batting"][1]["inning_runs"][7] = 2
        self.boxscore["team_batting"][1]["inning_runs"][8] = None
        self.boxscore["pitchers"][2]["outs"] = 3

        artifact = self.normalize()

        self.assertEqual((artifact.final_score.home, artifact.final_score.away), (6, 5))
        self.assertIsNone(artifact.inning_scores[-1].home)

    def test_normalizer_rejects_more_than_one_unplayed_home_inning(self):
        self.boxscore["team_batting"][0]["runs"] = 3
        self.boxscore["team_batting"][0]["inning_runs"] = [1, 0, 1, 0, 1, 0, 0, 0, 0]
        self.boxscore["team_batting"][1]["runs"] = 4
        self.boxscore["team_batting"][1]["inning_runs"] = [0, 2, 0, 1, 0, 0, None, 1, None]

        artifact = self.normalize()

        self.assertEqual(artifact.exclusion_reasons, ("incomplete_inning_scores",))

    def test_task6_adapter_maps_relay_state_and_reports_unavailable_boxscore_fields(self):
        schedule = ScheduleRecord(
            "20260714-LG-KT", "source-game", date(2026, 7, 14), "LG", "KT",
            "Suwon", timestamp("2026-07-14T18:30:00+09:00"), "final",
        )
        record = RecordRecord(
            schedule.game_id,
            (
                SourceTeamBattingLine("LG", 0, 0, None, 0, None, None, None, None, None, ()),
                SourceTeamBattingLine("KT", 0, 0, None, 0, None, None, None, None, None, ()),
            ),
            (
                PitcherAppearance("LG", "LG-SP", "LG Starter", True, 0, 0),
                PitcherAppearance("KT", "KT-SP", "KT Starter", True, 0, 0),
            ),
            completion_status="final",
        )
        relay = (
            RelayEvent(
                schedule.game_id, "1-top-1", 1, "top", 0, (False, False, False),
                "pitch", "LG", away_score=0, home_score=0,
            ),
            RelayEvent(
                schedule.game_id, "1-top-2", 1, "top", 1, (True, False, False),
                "single", "LG", away_score=1, home_score=0, outcome="single",
            ),
        )
        source = Task6PostgameSource(
            schedule,
            record,
            relay,
            self.source.source_snapshots(self.boxscore, self.play_by_play),
            relay_expected_event_count=2,
            relay_complete=True,
        )

        evidence = source.load_play_by_play(None, schedule)
        self.assertIsInstance(evidence, PlayByPlayEvidence)
        self.assertEqual(evidence.events[-1].before_outs, 0)
        self.assertEqual(evidence.events[-1].runs_on_play, 1)
        with self.assertRaisesRegex(
            PostgameNormalizationError,
            "doubles|triples|hit_by_pitch|gdp|lob|inning|pitcher",
        ):
            source.load_boxscore(None)

    def test_task6_adapter_uses_cumulative_team_score_baselines_across_innings(self):
        schedule = ScheduleRecord(
            "20260714-LG-KT", "source-game", date(2026, 7, 14), "LG", "KT",
            "Suwon", timestamp("2026-07-14T18:30:00+09:00"), "final",
        )
        relay = (
            RelayEvent(
                schedule.game_id, "1-top-1", 1, "top", 0, (False, False, False),
                "run", "LG", away_score=1, home_score=0,
            ),
            RelayEvent(
                schedule.game_id, "2-top-1", 2, "top", 0, (False, False, False),
                "hold", "LG", away_score=1, home_score=0,
            ),
            RelayEvent(
                schedule.game_id, "1-bottom-1", 1, "bottom", 0, (False, False, False),
                "run", "KT", away_score=1, home_score=1,
            ),
            RelayEvent(
                schedule.game_id, "2-bottom-1", 2, "bottom", 0, (False, False, False),
                "hold", "KT", away_score=1, home_score=1,
            ),
        )
        source = Task6PostgameSource(schedule, None, relay, ())

        evidence = source.load_play_by_play(None, schedule)

        self.assertIsInstance(evidence, PlayByPlayEvidence)
        self.assertEqual(
            [event.runs_on_play for event in evidence.events],
            [1, 0, 1, 0],
        )

    def test_task6_outcome_aggregation_ignores_nonterminal_relay_rows(self):
        schedule = ScheduleRecord(
            "20260714-LG-KT", "source-game", date(2026, 7, 14), "LG", "KT",
            "Suwon", timestamp("2026-07-14T18:30:00+09:00"), "final",
        )
        relay = (
            RelayEvent(
                schedule.game_id, "1-top-header", 1, "top", 0,
                (False, False, False), "LG batter", "LG", "LG-RP",
            ),
            RelayEvent(
                schedule.game_id, "1-top-double", 1, "top", 1,
                (False, True, False), "double", "LG", "LG-RP", outcome="double",
            ),
            RelayEvent(
                schedule.game_id, "1-bottom-triple", 1, "bottom", 1,
                (False, False, True), "triple", "KT", "KT-RP", outcome="triple",
            ),
        )
        source = Task6PostgameSource(schedule, None, relay, ())

        self.assertEqual(source._relay_outcomes_by_team("double"), {"LG": 1, "KT": 0})
        self.assertEqual(source._pitcher_outcomes("LG-RP", "double"), 1)

    def test_task6_outcome_aggregation_requires_terminal_rows_for_both_teams(self):
        schedule = ScheduleRecord(
            "20260714-LG-KT", "source-game", date(2026, 7, 14), "LG", "KT",
            "Suwon", timestamp("2026-07-14T18:30:00+09:00"), "final",
        )
        relay = (
            RelayEvent(
                schedule.game_id, "1-top-double", 1, "top", 1,
                (False, True, False), "double", "LG", "LG-RP", outcome="double",
            ),
        )
        source = Task6PostgameSource(schedule, None, relay, ())

        self.assertIsNone(source._relay_outcomes_by_team("double"))

    def test_task6_partial_relay_does_not_infer_runs_from_zero_baseline(self):
        schedule = ScheduleRecord(
            "20260714-LG-KT", "source-game", date(2026, 7, 14), "LG", "KT",
            "Suwon", timestamp("2026-07-14T18:30:00+09:00"), "final",
        )
        relay = (
            RelayEvent(
                schedule.game_id, "5-top-1", 5, "top", 0,
                (False, False, False), "hold", "LG", away_score=4, home_score=2,
            ),
            RelayEvent(
                schedule.game_id, "5-top-2", 5, "top", 1,
                (True, False, False), "single", "LG", away_score=5, home_score=2,
            ),
        )
        source = Task6PostgameSource(
            schedule, None, relay, (), relay_expected_event_count=2, relay_complete=True,
        )

        evidence = source.load_play_by_play(None, schedule)

        self.assertIsNotNone(evidence)
        self.assertIsNone(evidence.events[0].runs_on_play)
        self.assertEqual(evidence.events[1].runs_on_play, 1)
        self.assertIsNone(_calculate_re24(evidence, schedule, self.reference))

    def test_play_by_play_evidence_rejects_arbitrary_event_values(self):
        with self.assertRaisesRegex(PostgameNormalizationError, "PlayEventEvidence"):
            PlayByPlayEvidence((object(),), expected_event_count=1, complete=True)

    def test_postgame_source_declares_play_by_play_evidence_return_type(self):
        return_type = get_type_hints(PostgameSource.load_play_by_play)["return"]

        self.assertEqual(return_type, PlayByPlayEvidence | None)

    def test_unhashed_or_url_less_official_payload_is_rejected(self):
        snapshot = self.source.source_snapshots(self.boxscore, self.play_by_play)[0]
        for bad in (
            snapshot.model_copy(update={"sha256": None}),
            snapshot.model_copy(update={"source_url": None}),
        ):
            with self.subTest(snapshot=bad):
                self.source.snapshot_overrides = (bad,)
                with self.assertRaisesRegex(PostgameNormalizationError, "hashed.*URL"):
                    self.normalize()

        self.source.snapshot_overrides = (
            snapshot.model_copy(
                update={"captured_at": timestamp("2026-07-14T22:10:00+09:00")}
            ),
        )
        with self.assertRaisesRegex(PostgameNormalizationError, "predate completed_at"):
            self.normalize()

        self.boxscore["schedule"]["official_status"] = "cancelled"
        self.source.snapshot_overrides = ()
        with self.assertRaisesRegex(PostgameNormalizationError, "hashed.*URL"):
            self.normalize()

    def test_nonfinal_official_statuses_are_explicit_exclusions_without_partial_scores(self):
        cases = {
            "cancelled": (OfficialStatus.CANCELLED, "cancelled"),
            "no_game": (OfficialStatus.NO_CONTEST, "no_game"),
            "suspended": (OfficialStatus.SUSPENDED, "unfinished_suspension"),
            "postponed": (OfficialStatus.POSTPONED, "postponed"),
            "in_progress": (OfficialStatus.SUSPENDED, "not_official_final"),
        }
        for source_status, (status, reason) in cases.items():
            with self.subTest(source_status=source_status):
                self.boxscore["schedule"]["official_status"] = source_status
                artifact = self.normalize()
                self.assertEqual(artifact.official_status, status)
                self.assertEqual(artifact.exclusion_reasons, (reason,))
                self.assertIsNone(artifact.final_score)
                self.assertEqual(artifact.inning_scores, ())

        self.boxscore["schedule"]["official_status"] = "cancelled"
        evidence = self.source.load_boxscore(self.boxscore)
        self.source.load_boxscore = lambda payload: replace(
            evidence,
            record=None,
            completed_at=None,
            batting_lines=(),
            pitcher_lines=(),
        )
        artifact = self.normalize()
        self.assertEqual(artifact.exclusion_reasons, ("cancelled",))
        self.assertIsNone(artifact.completed_at)

    def test_incomplete_final_inning_array_is_excluded_not_returned_as_partial_final(self):
        self.boxscore["team_batting"][0]["inning_runs"].pop()

        artifact = self.normalize()

        self.assertEqual(artifact.official_status, OfficialStatus.FINAL)
        self.assertEqual(artifact.exclusion_reasons, ("incomplete_inning_scores",))
        self.assertIsNone(artifact.final_score)
        self.assertEqual(artifact.starter_lines, ())

    def test_identity_mismatch_and_stale_reference_revision_fail_closed(self):
        evidence = self.source.load_boxscore(self.boxscore)
        bad_record = replace(evidence.record, game_id="20260714-NC-KT")
        original = self.source.load_boxscore
        self.source.load_boxscore = lambda payload: replace(evidence, record=bad_record)
        with self.assertRaisesRegex(PostgameNormalizationError, "game identity"):
            self.normalize()

        self.source.load_boxscore = original
        stale = replace(self.reference, content_hash="sha256:" + "f" * 64)
        with self.assertRaisesRegex(PostgameNormalizationError, "reference"):
            normalize_postgame(self.boxscore, self.play_by_play, self.source, stale)

    def test_official_five_inning_short_walkoff_is_legal(self):
        self.boxscore["team_batting"][0].update(runs=2, inning_runs=[1, 0, 1, 0, 0])
        self.boxscore["team_batting"][1].update(runs=3, inning_runs=[0, 2, 0, 0, 1])
        pitchers = self.boxscore["pitchers"]
        self.boxscore["pitchers"] = [pitchers[0], pitchers[3]]
        self.boxscore["pitchers"][0].update(outs=13, runs=3)
        self.boxscore["pitchers"][1].update(outs=15, runs=2)

        artifact = self.normalize()

        self.assertEqual((artifact.final_score.home, artifact.final_score.away), (3, 2))
        self.assertEqual(len(artifact.inning_scores), 5)
        self.assertEqual(artifact.reliever_lines, ())


if __name__ == "__main__":
    unittest.main()
