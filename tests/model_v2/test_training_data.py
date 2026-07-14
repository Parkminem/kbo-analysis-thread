from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from analysis_tools.model_v2.cli import main as cli_main
from analysis_tools.model_v2.training_data import (
    FEATURE_SCHEMA_HASH,
    NormalizedPitcher,
    TrainingDataError,
    _bullpens_from_cache,
    _reconcile_terminal_hits,
    build_training_rows,
    load_normalized_history,
    load_normalized_source_cache,
    parse_normalized_game,
    read_training_dataset,
    validate_training_rows,
    write_training_dataset,
    _deduplicate_terminal_states,
    _jsonable,
    _row_from_json,
)
from analysis_tools.model_v2.sources import OfficialBatterHit, OfficialBatterTotals, SourceSnapshotCache


KST = timezone(timedelta(hours=9))
FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "historical_games.jsonl"


class CanonicalTrainingRowsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.games = load_normalized_history(FIXTURE)
        cls.dataset = build_training_rows(cls.games, regular_season_only=True)

    def test_four_strict_immutable_families_have_stable_ids_timestamps_and_labels(self):
        self.assertEqual(
            self.dataset.row_counts,
            {"starter-appearance": 10, "team-game-segment": 20, "reliever-appearance": 10, "bullpen-segment": 10},
        )
        row = next(row for row in self.dataset.starter_appearances if row.game_id == "20240401-LG-HH" and row.team_id == "LG")
        self.assertEqual(row.schema_version, "2.0")
        self.assertEqual(row.feature_schema_hash, FEATURE_SCHEMA_HASH)
        self.assertTrue(row.natural_key.startswith(row.game_id + ":starter:"))
        self.assertEqual(row.player_id, "naver-player:" + row.source_player_id)
        self.assertEqual(row.id_mapping_contract, "naver-source-player-v1")
        self.assertLess(row.feature_as_of, row.scheduled_first_pitch)
        self.assertGreaterEqual(row.label_available_at, row.scheduled_first_pitch)
        self.assertEqual(row.source_hashes, tuple(sorted(row.source_hashes)))
        self.assertTrue(row.regular_season)
        self.assertEqual(row.completion_status, "final")
        self.assertEqual(
            (row.labels.outs, row.labels.batters_faced, row.labels.hits, row.labels.walks_hbp, row.labels.home_runs, row.labels.strikeouts, row.labels.runs),
            (15, 22, 5, 2, 1, 4, 2),
        )
        with self.assertRaises(FrozenInstanceError):
            row.game_id = "changed"
        with self.assertRaises(TypeError):
            row.source_hashes[0] = "changed"

    def test_team_reliever_and_bullpen_required_labels_are_separate_from_features(self):
        team = next(row for row in self.dataset.team_game_segments if row.game_id == "20240401-LG-HH" and row.team_id == "LG" and row.segment_id == "full_game")
        self.assertEqual(
            (team.labels.traffic, team.labels.hits, team.labels.walks, team.labels.hit_by_pitch, team.labels.extra_base_hits, team.labels.home_runs, team.labels.gdp, team.labels.lob, team.labels.runs),
            (11, 8, 2, 1, 3, 1, 1, 7, 4),
        )
        reliever = next(row for row in self.dataset.reliever_appearances if row.game_id == "20240401-LG-HH" and row.team_id == "LG")
        self.assertEqual((reliever.labels.role, reliever.labels.tier_evidence, reliever.labels.entry_inning, reliever.labels.pitches, reliever.labels.inherited_runners, reliever.labels.runs), ("middle", ("non-save",), 6, 51, 1, 1))
        bullpen = next(row for row in self.dataset.bullpen_segments if row.game_id == "20240401-LG-HH" and row.team_id == "LG")
        self.assertEqual((bullpen.labels.outs, bullpen.labels.innings, bullpen.labels.role_mixture, bullpen.labels.runs, bullpen.labels.leverage_band), (12, 4.0, (("middle", 1),), 1, "medium"))
        self.assertFalse(hasattr(team.features, "runs"))

    def test_prior_only_features_sort_by_first_pitch_and_respect_doubleheader_label_time(self):
        g2 = next(row for row in self.dataset.starter_appearances if row.game_id == "20250517-KT-LG-G2" and row.team_id == "KT")
        evidence_ids = tuple(item.game_id for item in g2.features.prior_evidence)
        self.assertIn("20250517-KT-LG-G1", evidence_ids)
        self.assertTrue(all(item.label_available_at < g2.scheduled_first_pitch for item in g2.features.prior_evidence))
        self.assertEqual(g2.features.prior_appearances, len(g2.features.prior_evidence))

        delayed = replace(self.games[3], label_available_at=datetime(2025, 5, 17, 18, 40, tzinfo=KST))
        rebuilt = build_training_rows(tuple(delayed if game.game_id == delayed.game_id else game for game in self.games), regular_season_only=True)
        delayed_g2 = next(row for row in rebuilt.starter_appearances if row.game_id == "20250517-KT-LG-G2" and row.team_id == "KT")
        self.assertNotIn("20250517-KT-LG-G1", tuple(item.game_id for item in delayed_g2.features.prior_evidence))

    def test_conservative_cache_label_bound_cannot_enter_doubleheader_game_two(self):
        g1 = next(game for game in self.games if game.game_id == "20250517-KT-LG-G1")
        g2 = next(game for game in self.games if game.game_id == "20250517-KT-LG-G2")
        bounded_g1 = replace(g1, label_available_at=g1.scheduled_first_pitch + timedelta(days=1))

        dataset = build_training_rows((bounded_g1, g2), regular_season_only=True)
        row = next(
            item
            for item in dataset.starter_appearances
            if item.game_id == g2.game_id and item.team_id == "KT"
        )

        self.assertNotIn(g1.game_id, {item.game_id for item in row.features.prior_evidence})

    def test_pitch_response_uses_actual_prior_opportunities_and_excludes_future_hit(self):
        g2 = next(row for row in self.dataset.team_game_segments if row.game_id == "20250517-KT-LG-G2" and row.team_id == "LG" and row.segment_id == "full_game")
        fast = next(item for item in g2.features.pitch_responses if item.label == "FAST")
        velocity = next(item for item in g2.features.velocity_responses if item.label == "140-149")
        self.assertEqual((fast.opportunities, fast.avg), (2, 0.5))
        self.assertEqual((velocity.opportunities, velocity.avg), (2, 0.5))
        self.assertEqual(g2.features.pitch_response_quality, "available")
        self.assertEqual(len(g2.features.pitch_response_source_hashes), 2)
        self.assertEqual(g2.features.pitch_response_source_hashes, ("sha256:" + "1" * 64, "sha256:" + "2" * 64))
        self.assertEqual(len(g2.features.pitch_response_event_hashes), 2)

    def test_response_events_require_an_eligible_finalized_parent_game(self):
        target_pitch = datetime(2025, 5, 17, 14, 0, tzinfo=KST)
        second_2024 = next(game for game in self.games if game.game_id == "20240402-HH-LG")
        delayed = replace(second_2024, label_available_at=target_pitch)

        preseason = next(game for game in self.games if game.season_type == "preseason")
        injected_preseason = replace(preseason, pitch_events=(replace(second_2024.pitch_events[0], game_id=preseason.game_id, event_at=datetime(2025, 3, 9, 13, 10, tzinfo=KST), source_hashes=preseason.source_hashes),))

        current = next(game for game in self.games if game.game_id == "20250517-KT-LG-G1")
        injected_current = replace(current, pitch_events=(replace(second_2024.pitch_events[0], game_id=current.game_id, event_at=datetime(2025, 5, 17, 13, 59, tzinfo=KST), source_hashes=current.source_hashes),))
        games = tuple(
            delayed if game.game_id == delayed.game_id else injected_preseason if game.game_id == preseason.game_id else injected_current if game.game_id == current.game_id else game
            for game in self.games
        )

        dataset = build_training_rows(games, regular_season_only=True)
        target = next(row for row in dataset.team_game_segments if row.game_id == current.game_id and row.team_id == "LG" and row.segment_id == "full_game")

        self.assertEqual(target.features.pitch_responses[0].opportunities, 1)
        self.assertEqual(target.features.pitch_response_source_hashes, ("sha256:" + "1" * 64,))
        self.assertEqual(target.feature_as_of, datetime(2024, 4, 1, 17, 20, tzinfo=KST))

    def test_response_events_always_exclude_prior_nonregular_games(self):
        prior = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        target = next(game for game in self.games if game.game_id == "20250517-KT-LG-G1")
        source_event = next(event for event in prior.pitch_events if event.batting_team_id == "LG")
        preseason_event = replace(
            source_event,
            event_at=datetime(2024, 4, 1, 15, 10, tzinfo=KST),
            source_hashes=prior.source_hashes,
        )
        preseason = replace(prior, season_type="preseason", pitch_events=(preseason_event,))

        dataset = build_training_rows((preseason, target), regular_season_only=False)
        row = next(
            item
            for item in dataset.team_game_segments
            if item.game_id == target.game_id
            and item.team_id == "LG"
            and item.segment_id == "full_game"
        )

        self.assertEqual(row.features.pitch_response_quality, "unavailable")
        self.assertEqual(row.features.pitch_response_unavailable_reason, "no_prior_relay_pitch_events")
        self.assertEqual(row.features.pitch_response_event_count, 0)
        self.assertEqual(row.features.pitch_response_source_hashes, ())

    def test_missing_pitch_metadata_is_unavailable_without_season_pa_fallback(self):
        game = self.games[1]
        broken_event = replace(game.pitch_events[0], pitch_type=None)
        broken = replace(game, pitch_events=(broken_event, *game.pitch_events[1:]))
        dataset = build_training_rows(tuple(broken if row.game_id == broken.game_id else row for row in self.games), regular_season_only=True)
        target = next(row for row in dataset.team_game_segments if row.game_id == "20250517-KT-LG-G1" and row.team_id == broken_event.batting_team_id and row.segment_id == "full_game")
        self.assertEqual(target.features.pitch_response_quality, "unavailable")
        self.assertEqual(target.features.pitch_response_unavailable_reason, "relay_pitch_metadata_missing")
        self.assertEqual(target.features.pitch_responses, ())

    def test_missing_prior_opportunity_timestamp_makes_team_response_unavailable(self):
        game = self.games[1]
        broken_event = replace(game.pitch_events[0], event_at=None)
        broken = replace(game, pitch_events=(broken_event, *game.pitch_events[1:]))

        dataset = build_training_rows(tuple(broken if row.game_id == broken.game_id else row for row in self.games), regular_season_only=True)
        target = next(
            row for row in dataset.team_game_segments
            if row.game_id == "20250517-KT-LG-G1"
            and row.team_id == broken_event.batting_team_id
            and row.segment_id == "full_game"
        )

        self.assertEqual(target.features.pitch_response_quality, "unavailable")
        self.assertEqual(target.features.pitch_response_unavailable_reason, "relay_pitch_timestamp_missing")
        self.assertEqual(target.features.pitch_responses, ())
        self.assertIn(broken_event.source_hashes[0], target.features.pitch_response_source_hashes)
        self.assertEqual(target.feature_as_of, datetime(2024, 4, 2, 21, 40, tzinfo=KST))

    def test_complete_game_side_emits_no_relievers_and_zero_bullpen_exposure(self):
        game = self.games[0]
        team = game.away_team_id
        complete_game = replace(
            game,
            pitchers=tuple(row for row in game.pitchers if row.team_id != team or row.starter),
            bullpens=tuple(
                replace(row, outs=0, runs=0, role_mixture=(), leverage_band="low") if row.team_id == team else row
                for row in game.bullpens
            ),
        )

        dataset = build_training_rows(
            tuple(complete_game if row.game_id == game.game_id else row for row in self.games),
            regular_season_only=True,
        )

        self.assertFalse(any(row.game_id == game.game_id and row.team_id == team for row in dataset.reliever_appearances))
        bullpen = next(row for row in dataset.bullpen_segments if row.game_id == game.game_id and row.team_id == team)
        self.assertEqual((bullpen.labels.outs, bullpen.labels.runs, bullpen.labels.role_mixture, bullpen.labels.leverage_band), (0, 0, (), "low"))

    def test_input_and_row_validation_rejects_leakage_market_fields_and_bad_identity_or_time(self):
        raw = json.loads(FIXTURE.read_text(encoding="utf-8").splitlines()[0])
        cases = []
        missing_id = dict(raw)
        missing_id["game_id"] = ""
        cases.append((missing_id, "game_id"))
        naive = dict(raw)
        naive["label_available_at"] = "2025-05-17T22:00:00"
        cases.append((naive, "timezone"))
        market = dict(raw)
        market["metadata"] = {"odds": 1.91}
        cases.append((market, "market"))
        for value, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(TrainingDataError, message):
                parse_normalized_game(value)

        duplicate = self.dataset.starter_appearances[0]
        with self.assertRaisesRegex(TrainingDataError, "duplicate natural key"):
            validate_training_rows((*self.dataset.all_rows, duplicate))
        leaked = replace(duplicate, feature_as_of=duplicate.scheduled_first_pitch)
        with self.assertRaisesRegex(TrainingDataError, "strictly before"):
            validate_training_rows((leaked,))

    def test_family_specific_row_validation_rejects_malformed_contracts(self):
        starter = next(row for row in self.dataset.starter_appearances if row.features.prior_evidence)
        team = next(
            row
            for row in self.dataset.team_game_segments
            if row.segment_id == "full_game" and row.features.pitch_responses
        )
        reliever = self.dataset.reliever_appearances[0]
        bullpen = self.dataset.bullpen_segments[0]
        response = team.features.pitch_responses[0]
        evidence = starter.features.prior_evidence[0]

        cases = (
            (replace(starter, team_id=""), "team ID"),
            (replace(starter, source_player_id=""), "source player ID"),
            (replace(starter, player_id="naver-player:someone-else"), "player mapping"),
            (replace(starter, natural_key="wrong"), "natural key"),
            (replace(starter, row_family="team-game-segment"), "row family"),
            (replace(starter, segment_id="full_game"), "segment"),
            (replace(starter, regular_season=1), "regular_season"),
            (replace(starter, completion_status="cancelled"), "completion_status"),
            (replace(starter, features=replace(starter.features, prior_outs=-1)), "prior_outs"),
            (replace(starter, features=replace(starter.features, prior_evidence=(replace(evidence, game_id=""),))), "evidence game_id"),
            (replace(starter, labels=replace(starter.labels, outs=-1)), "outs"),
            (replace(starter, labels=replace(starter.labels, batters_faced=True)), "batters_faced"),
            (replace(team, player_id="naver-player:bad"), "player IDs"),
            (replace(team, segment_id="starter"), "segment"),
            (replace(team, labels=replace(team.labels, traffic=team.labels.traffic + 1)), "traffic"),
            (replace(team, features=replace(team.features, pitch_responses=(replace(response, avg=float("nan")),))), "response avg"),
            (replace(reliever, segment_id="reliever:wrong"), "segment"),
            (replace(reliever, labels=replace(reliever.labels, entry_inning=0)), "entry_inning"),
            (replace(reliever, labels=replace(reliever.labels, pitches=-1)), "pitches"),
            (replace(bullpen, player_id="naver-player:bad"), "player IDs"),
            (replace(bullpen, labels=replace(bullpen.labels, innings=float("inf"))), "innings"),
            (replace(bullpen, labels=replace(bullpen.labels, runs=-1)), "runs"),
        )
        for row, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(TrainingDataError, message):
                validate_training_rows((row,))

    def test_starter_prior_aggregates_are_coherent_with_evidence_and_each_other(self):
        empty = next(row for row in self.dataset.starter_appearances if not row.features.prior_evidence)
        populated = next(row for row in self.dataset.starter_appearances if row.features.prior_evidence)

        zero_prior_cases = (
            replace(empty.features, prior_outs=1),
            replace(empty.features, prior_batters_faced=1),
            replace(empty.features, prior_hits=1),
            replace(empty.features, prior_walks_hbp=1),
            replace(empty.features, prior_home_runs=1),
            replace(empty.features, prior_strikeouts=1),
            replace(empty.features, prior_runs=1),
        )
        for features in zero_prior_cases:
            with self.subTest(features=features), self.assertRaisesRegex(TrainingDataError, "starter zero-prior aggregates"):
                validate_training_rows((replace(empty, features=features),))

        incoherent_cases = (
            replace(populated.features, prior_home_runs=populated.features.prior_hits + 1),
            replace(populated.features, prior_strikeouts=populated.features.prior_outs + 1),
            replace(
                populated.features,
                prior_hits=populated.features.prior_batters_faced,
                prior_walks_hbp=1,
            ),
            replace(populated.features, prior_outs=populated.features.prior_batters_faced + 1),
        )
        for features in incoherent_cases:
            with self.subTest(features=features), self.assertRaisesRegex(TrainingDataError, "starter prior aggregates"):
                validate_training_rows((replace(populated, features=features),))

    def test_zero_prior_counts_require_zero_aggregates_for_every_row_family(self):
        team = next(row for row in self.dataset.team_game_segments if not row.features.prior_evidence)
        reliever = next(row for row in self.dataset.reliever_appearances if not row.features.prior_evidence)
        bullpen = next(row for row in self.dataset.bullpen_segments if not row.features.prior_evidence)
        cases = (
            (replace(team, features=replace(team.features, prior_traffic=1)), "team-game zero-prior aggregates"),
            (replace(team, features=replace(team.features, prior_runs=1)), "team-game zero-prior aggregates"),
            (replace(reliever, features=replace(reliever.features, prior_outs=1)), "reliever zero-prior aggregates"),
            (replace(reliever, features=replace(reliever.features, prior_runs=1)), "reliever zero-prior aggregates"),
            (
                replace(reliever, features=replace(reliever.features, prior_inherited_runners=1)),
                "reliever zero-prior aggregates",
            ),
            (replace(bullpen, features=replace(bullpen.features, prior_outs=1)), "bullpen zero-prior aggregates"),
            (replace(bullpen, features=replace(bullpen.features, prior_runs=1)), "bullpen zero-prior aggregates"),
        )
        for row, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(TrainingDataError, message):
                validate_training_rows((row,))

        populated_reliever = next(
            row for row in self.dataset.reliever_appearances if row.features.prior_evidence
        )
        with self.assertRaisesRegex(TrainingDataError, "reliever prior aggregates"):
            validate_training_rows((replace(
                populated_reliever,
                features=replace(
                    populated_reliever.features,
                    prior_inherited_runners=populated_reliever.features.prior_appearances * 3 + 1,
                ),
            ),))

    def test_team_response_evidence_and_opportunity_counts_are_exact(self):
        available = next(
            row
            for row in self.dataset.team_game_segments
            if row.features.pitch_response_quality == "available"
        )
        no_prior = next(
            row
            for row in self.dataset.team_game_segments
            if row.features.pitch_response_unavailable_reason == "no_prior_relay_pitch_events"
        )
        features = available.features
        pitch = features.pitch_responses[0]
        velocity = features.velocity_responses[0]
        available_cases = (
            replace(features, pitch_response_event_count=features.pitch_response_event_count + 1),
            replace(
                features,
                pitch_response_event_hashes=(
                    features.pitch_response_event_hashes[0],
                    features.pitch_response_event_hashes[0],
                ),
                pitch_response_event_count=2,
            ),
            replace(
                features,
                pitch_response_source_hashes=(
                    features.pitch_response_source_hashes[0],
                    features.pitch_response_source_hashes[0],
                ),
            ),
            replace(
                features,
                pitch_responses=(replace(pitch, opportunities=pitch.opportunities + 1), *features.pitch_responses[1:]),
            ),
            replace(
                features,
                velocity_responses=(replace(velocity, opportunities=velocity.opportunities + 1), *features.velocity_responses[1:]),
            ),
        )
        for mutated in available_cases:
            with self.subTest(mutated=mutated), self.assertRaisesRegex(TrainingDataError, "pitch response"):
                validate_training_rows((replace(available, features=mutated),))

        no_prior_cases = (
            replace(no_prior.features, pitch_response_event_count=1),
            replace(no_prior.features, pitch_response_source_hashes=(no_prior.source_hashes[0],)),
            replace(no_prior.features, pitch_response_event_hashes=("sha256:" + "f" * 64,)),
        )
        for mutated in no_prior_cases:
            with self.subTest(mutated=mutated), self.assertRaisesRegex(TrainingDataError, "pitch response"):
                validate_training_rows((replace(no_prior, features=mutated),))

        for reason in ("relay_pitch_timestamp_missing", "relay_pitch_metadata_missing"):
            unavailable_base = replace(
                features,
                pitch_responses=(),
                velocity_responses=(),
                pitch_response_quality="unavailable",
                pitch_response_unavailable_reason=reason,
            )
            unavailable_cases = (
                replace(unavailable_base, pitch_response_event_count=0),
                replace(unavailable_base, pitch_response_event_hashes=()),
                replace(unavailable_base, pitch_response_source_hashes=()),
            )
            for mutated in unavailable_cases:
                with self.subTest(reason=reason, mutated=mutated), self.assertRaisesRegex(TrainingDataError, "pitch response"):
                    validate_training_rows((replace(available, features=mutated),))

    def test_reliever_tier_and_bullpen_role_evidence_are_nonempty_and_canonical(self):
        reliever = self.dataset.reliever_appearances[0]
        tier = reliever.labels.tier_evidence[0]
        for evidence in ((), (tier, tier), ("z-tier", "a-tier")):
            with self.subTest(evidence=evidence), self.assertRaisesRegex(TrainingDataError, "tier_evidence"):
                validate_training_rows((replace(reliever, labels=replace(reliever.labels, tier_evidence=evidence)),))

        exposed = next(
            row for row in self.dataset.bullpen_segments
            if row.labels.outs > 0 or row.labels.runs > 0
        )
        with self.assertRaisesRegex(TrainingDataError, "bullpen exposure requires role_mixture"):
            validate_training_rows((replace(exposed, labels=replace(exposed.labels, role_mixture=())),))

        complete_game = replace(
            exposed,
            labels=replace(
                exposed.labels,
                outs=0,
                innings=0.0,
                runs=0,
                role_mixture=(),
                leverage_band="low",
            ),
        )
        validate_training_rows((complete_game,))

    def test_row_json_parser_rejects_nested_unknown_fields_and_bad_containers(self):
        response_row = next(
            row for row in self.dataset.team_game_segments
            if row.features.prior_evidence and row.features.pitch_responses
        )
        re_row = next(row for row in self.dataset.team_game_segments if row.labels.re_observations)

        cases = (
            (response_row, lambda raw: raw["features"]["prior_evidence"][0].__setitem__("unknown", True), "prior evidence fields"),
            (response_row, lambda raw: raw["features"]["pitch_responses"][0].__setitem__("unknown", True), "response fields"),
            (re_row, lambda raw: raw["labels"]["re_observations"][0].__setitem__("unknown", True), "RE observation fields"),
            (response_row, lambda raw: raw["features"].__setitem__("prior_evidence", "not-a-list"), "prior_evidence"),
        )
        for row, mutate, message in cases:
            raw = json.loads(json.dumps(_jsonable(row)))
            mutate(raw)
            with self.subTest(message=message), self.assertRaisesRegex(TrainingDataError, message):
                _row_from_json(raw)

    def test_shuffled_input_is_deterministic(self):
        reversed_dataset = build_training_rows(tuple(reversed(self.games)), regular_season_only=True)
        self.assertEqual(self.dataset.training_hash, reversed_dataset.training_hash)
        self.assertEqual(self.dataset.all_rows, reversed_dataset.all_rows)


class TrainingPublicationTest(unittest.TestCase):
    def test_official_batter_hits_reconcile_exact_scoring_correction_and_missing_terminal(self):
        relay_hash = "sha256:" + "a" * 64
        record_hash = "sha256:" + "b" * 64
        common = {
            "game_id": "20240724-WO-OB", "half": "bottom", "batting_team_id": "OB",
            "pitcher_id": "fixture-p", "away_score": 3, "home_score": 7,
            "event_at": None,
        }
        rows = (
            ({**common, "source_event_id": "7-bottom-405", "inning": 7, "outs": 0,
              "bases": [False, True, False], "batter_id": "79231",
              "description": "1루주자 정수빈 : 주자의 재치로 2루까지 진루", "outcome": "error"}, relay_hash),
            ({**common, "source_event_id": "8-bottom-507", "inning": 8, "outs": 1,
              "bases": [False, False, False], "batter_id": "79231",
              "description": "1번타자 정수빈", "outcome": None}, relay_hash),
            ({**common, "source_event_id": "8-bottom-509", "inning": 8, "outs": 1,
              "bases": [False, False, False], "batter_id": "79231",
              "description": "2구 스트라이크", "outcome": None,
              "event_at": "2024-07-24T21:38:23+09:00"}, relay_hash),
            ({**common, "source_event_id": "8-bottom-510", "inning": 8, "outs": 1,
              "bases": [True, False, False], "batter_id": "67207",
              "description": "2번타자 이유찬", "outcome": None}, relay_hash),
            ({**common, "source_event_id": "8-bottom-518", "inning": 8, "outs": 2,
              "bases": [True, False, False], "batter_id": "67207",
              "description": "이유찬 : 좌익수 앞 1루타", "outcome": "single"}, relay_hash),
        )
        official = {"hits": 3, "walks": 0, "hit_by_pitch": 0, "home_runs": 0}
        batter_hits = (
            OfficialBatterHit("OB", "79231", 7, "double", "유좌2"),
            OfficialBatterHit("OB", "79231", 8, "single", "우안"),
            OfficialBatterHit("OB", "67207", 8, "single", "좌안"),
        )

        terminals = _reconcile_terminal_hits(
            "20240724-WO-OB", "OB", official, rows, batter_hits, record_hash,
        )

        corrected = [(row["batter_id"], row["inning"], row["outcome"], hashes) for row, hashes in terminals]
        self.assertEqual(
            corrected,
            [
                ("79231", 7, "double", (relay_hash, record_hash)),
                ("79231", 8, "single", (relay_hash, record_hash)),
                ("67207", 8, "single", (relay_hash,)),
            ],
        )

    def test_official_batter_hit_reconciles_exact_missing_leadoff_pa_boundary(self):
        relay_hash = "sha256:" + "a" * 64
        record_hash = "sha256:" + "b" * 64
        rows = (({
            "game_id": "20260415-WO-KIA", "source_event_id": "1-top-6", "inning": 1,
            "half": "top", "outs": 0, "bases": [True, False, False],
            "description": "2번타자 안치홍", "batting_team_id": "WO",
            "pitcher_id": "55610", "batter_id": "79608", "event_at": None,
            "away_score": 0, "home_score": 0, "outcome": None,
        }, relay_hash),)
        official = {"hits": 1, "walks": 0, "hit_by_pitch": 0, "home_runs": 0}

        terminals = _reconcile_terminal_hits(
            "20260415-WO-KIA", "WO", official, rows,
            (OfficialBatterHit("WO", "50167", 1, "single", "좌안"),), record_hash,
        )

        self.assertEqual(len(terminals), 1)
        row, hashes = terminals[0]
        self.assertEqual((row["batter_id"], row["inning"], row["outcome"], row["bases"]), ("50167", 1, "single", [True, False, False]))
        self.assertEqual(hashes, (relay_hash, record_hash))

    def test_official_batter_totals_remove_only_proven_excess_exact_terminal_replays(self):
        relay_hash = "sha256:" + "a" * 64
        record_hash = "sha256:" + "b" * 64
        base = {
            "game_id": "20260513-NC-LT", "inning": 8, "half": "bottom", "outs": 2,
            "bases": [True, True, False], "description": "1루주자 유강남 : 2루까지 진루",
            "batting_team_id": "LT", "pitcher_id": "69994", "batter_id": "68205",
            "event_at": None, "away_score": 4, "home_score": 10, "outcome": "walk",
        }
        rows = (
            ({**base, "source_event_id": "8-bottom-520"}, relay_hash),
            ({**base, "source_event_id": "8-bottom-531"}, relay_hash),
        )
        official = {"hits": 0, "walks": 1, "hit_by_pitch": 0, "home_runs": 0}

        terminals = _reconcile_terminal_hits(
            "20260513-NC-LT", "LT", official, rows, (), record_hash,
            (OfficialBatterTotals("LT", "68205", 0, 0, 0, 1),),
        )

        self.assertEqual([row["source_event_id"] for row, _ in terminals], ["8-bottom-520"])

    def test_bullpen_counts_walkoff_runner_event_without_fabricating_a_terminal_pa(self):
        def pitcher(team, player, starter):
            return NormalizedPitcher(
                team, player, player, starter, 3, 3, 10, 0, 0, 0, 0, 1, 0,
                None if starter else 9, 0, "starter" if starter else "closer", (), "high",
            )

        pitchers = (
            pitcher("LT", "lt-starter", True),
            pitcher("LT", "62528", False),
            pitcher("KT", "kt-starter", True),
        )
        batting = (
            {"team_id": "LT", "inning_runs": [0, 0, 0, 0, 0, 0, 0, 0, 0]},
            {"team_id": "KT", "inning_runs": [2, 0, 0, 2, 0, 1, 0, 1, 1]},
        )
        common = {
            "game_id": "20240620-LT-KT", "inning": 9, "half": "bottom",
            "batting_team_id": "KT", "pitcher_id": "62528", "outs": 0,
            "away_score": 6, "home_score": 6, "bases": [True, True, True],
            "batter_id": "64007", "event_at": None,
        }
        relay = (
            ({**common, "source_event_id": "9-bottom-569", "description": "강백호 : 자동 고의4구", "outcome": "walk"}, "sha256:" + "a" * 64),
            ({**common, "source_event_id": "9-bottom-574", "description": "3루주자 김상수 : 폭투로 홈인", "home_score": 7, "bases": [False, True, True], "outcome": None}, "sha256:" + "a" * 64),
        )

        bullpens = _bullpens_from_cache("20240620-LT-KT", "LT", "KT", batting, pitchers, relay)

        lt = next(row for row in bullpens if row.team_id == "LT")
        self.assertEqual((lt.outs, lt.runs, lt.role_mixture), (0, 1, (("closer", 1),)))

    def test_bullpen_ignores_administrative_rows_for_an_unplayed_rain_shortened_half(self):
        def pitcher(team, player, starter):
            return NormalizedPitcher(
                team, player, player, starter, 3, 3, 10, 0, 0, 0, 0, 1, 0,
                None if starter else 8, 0, "starter" if starter else "middle", (), "low",
            )

        pitchers = (
            pitcher("LG", "lg-starter", True),
            pitcher("LG", "51154", False),
            pitcher("SS", "ss-starter", True),
        )
        batting = (
            {"team_id": "LG", "inning_runs": [1, 0, 1, 0, 1, 0, 0, 0]},
            {"team_id": "SS", "inning_runs": [0, 0, 0, 0, 0, 7, 0]},
        )
        relay = (({
            "game_id": "20240423-LG-SS", "source_event_id": "8-bottom-450",
            "inning": 8, "half": "bottom", "batting_team_id": "SS",
            "pitcher_id": "51154", "outs": 0, "away_score": 3, "home_score": 7,
            "bases": [False, False, False], "batter_id": "51526", "event_at": None,
            "description": "=====================================", "outcome": None,
        }, "sha256:" + "a" * 64),)

        bullpens = _bullpens_from_cache("20240423-LG-SS", "LG", "SS", batting, pitchers, relay)

        lg = next(row for row in bullpens if row.team_id == "LG")
        self.assertEqual((lg.outs, lg.runs, lg.role_mixture), (0, 0, ()))

    def test_verified_cache_reaches_pitcher_builder_and_excludes_starter_run_from_bullpen(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = SourceSnapshotCache(Path(tmp), clock=lambda: datetime(2024, 4, 1, 18, tzinfo=KST))
            game_date = date(2024, 4, 1)
            game_id = "20240401-LG-HH"
            source_id = "20240401LGHH02024"
            schedule = {"game_id": game_id, "source_game_id": source_id, "game_date": game_date.isoformat(), "away_team_id": "LG", "home_team_id": "HH", "venue": "Fixture", "first_pitch": "2024-04-01T14:00:00+09:00", "official_status": "final"}
            cache.store(source="naver", game_date=game_date, game_id="_daily", kind="schedule", endpoint="https://example.test/schedule", params={}, payload={"schedule": True}, http_metadata={"status": 200}, normalized=(schedule,))
            batting = [
                {"team_id": "LG", "runs": 1, "hits": 0, "walks": 0, "hit_by_pitch": 0, "walks_hbp": 0, "home_runs": 0, "gdp": 0, "inning_runs": [0, 0, 0, 0, 1, 0, 0, 0, 0, 0]},
                {"team_id": "HH", "runs": 0, "hits": 0, "walks": 0, "hit_by_pitch": 0, "walks_hbp": 0, "home_runs": 0, "gdp": 0, "inning_runs": [0, 0, 0, 0, 0, 0, 0, 0, 0, 0]},
            ]

            def pitcher(team, player, starter, outs, runs):
                return {"team_id": team, "source_player_id": player, "player_name": player, "starter": starter, "outs": outs, "runs": runs, "batters_faced": 10, "pitches": 30, "hits": 0, "walks": 0, "hit_by_pitch": 0, "home_runs": 0, "strikeouts": 2}

            record = {"game_id": game_id, "regular_season": True, "season_type": "regular", "completion_status": "final", "team_batting": batting, "pitcher_appearances": [
                pitcher("LG", "lg-starter", True, 9, 0), pitcher("LG", "lg-relief", False, 21, 0),
                pitcher("HH", "hh-starter", True, 13, 1), pitcher("HH", "hh-relief", False, 17, 0),
            ]}
            common = dict(source="naver", game_date=game_date, game_id=game_id, endpoint="https://example.test/game", http_metadata={"status": 200})
            cache.store(kind="record", params={}, payload={"record": True}, normalized=(record,), **common)
            cache.store(kind="relay", params={}, payload={"terminal": True}, normalized=({"game_id": game_id, "source_event_id": "terminal", "inning": 5},), **common)

            for inning in range(1, 11):
                rows = []
                for half, batting_team, starter_id, relief_id in (("top", "LG", "hh-starter", "hh-relief"), ("bottom", "HH", "lg-starter", "lg-relief")):
                    away_score = 1 if inning >= 5 and half == "top" else 0
                    active_starter = not (half == "bottom" and inning >= 4) and not (half == "top" and inning > 5)
                    first_outs = 1 if inning == 5 and half == "top" else 3
                    rows.append({"game_id": game_id, "source_event_id": f"{inning}-{half}-1", "inning": inning, "half": half, "outs": first_outs, "bases": [False, False, False], "description": "out", "batting_team_id": batting_team, "pitcher_id": starter_id if active_starter else relief_id, "batter_id": f"{batting_team}-b1", "event_at": None, "away_score": away_score, "home_score": 0, "outcome": "error" if inning == 5 and half == "top" else "out"})
                    if inning == 1 and half == "top":
                        rows.append({**rows[-1], "source_event_id": "1-top-2"})
                    if inning == 5 and half == "top":
                        rows.append({"game_id": game_id, "source_event_id": f"{inning}-{half}-2", "inning": inning, "half": half, "outs": 3, "bases": [False, False, False], "description": "out", "batting_team_id": batting_team, "pitcher_id": relief_id, "batter_id": f"{batting_team}-b2", "event_at": None, "away_score": away_score, "home_score": 0, "outcome": "out"})
                if inning == 10:
                    rows.append({"source_event_id": "10-bottom-3", "source_game_id": source_id, "inning": 10, "half": "bottom", "outs": 2, "batter_id": "HH-b2", "pitcher_id": "lg-relief", "pitch_type": "FAST", "velocity": 145.0, "velocity_band": "140-149", "result": "out", "raw_result": "H", "event_at": "2024-04-01T17:00:00+09:00"})
                    rows.append({"game_id": game_id, "source_event_id": "10-bottom-4", "inning": 10, "half": "bottom", "outs": 3, "bases": [False, False, False], "description": "runner out after final pitch", "batting_team_id": "HH", "pitcher_id": "lg-relief", "batter_id": "HH-b2", "event_at": None, "away_score": 1, "home_score": 0, "outcome": None})
                    rows.append({"source_event_id": "pitch-missing-time", "source_game_id": source_id, "inning": 10, "half": "bottom", "outs": 2, "batter_id": "HH-b3", "pitcher_id": "lg-relief", "pitch_type": "FAST", "velocity": 145.0, "velocity_band": "140-149", "result": "single", "raw_result": "H", "event_at": None})
                cache.store(kind=f"relay-inning-{inning:02d}", params={"inning": inning}, payload={"page": inning}, normalized=rows, **common)

            games = load_normalized_source_cache(tmp, start=game_date, end=game_date, regular_season_only=True)

            self.assertEqual(len(games[0].pitchers), 4)
            self.assertEqual(games[0].label_available_at, datetime(2024, 4, 2, 14, 0, tzinfo=KST))
            self.assertTrue(any(event.result == "single" and event.event_at is None for event in games[0].pitch_events))
            lg_full = next(row for row in games[0].team_segments if row.team_id == "LG" and row.segment_id == "full_game")
            self.assertEqual(len(lg_full.re_observations), 11)
            home_bullpen = next(row for row in games[0].bullpens if row.team_id == "HH")
            away_bullpen = next(row for row in games[0].bullpens if row.team_id == "LG")
            self.assertEqual((home_bullpen.outs, home_bullpen.runs), (14, 0))
            self.assertEqual((away_bullpen.outs, away_bullpen.runs), (15, 0))

    def test_terminal_dedup_is_limited_to_adjacent_exact_correction_rows(self):
        base = {
            "game_id": "20240404-LT-HH", "inning": 5, "half": "bottom", "outs": 1,
            "bases": [True, False, False], "description": "최재훈 : 중견수 앞 1루타",
            "batting_team_id": "HH", "pitcher_id": "fixture-p", "batter_id": "78288",
            "event_at": None, "away_score": 0, "home_score": 2, "outcome": "single",
        }
        rows = (
            ({**base, "source_event_id": "5-bottom-272"}, "sha256:" + "a" * 64),
            ({**base, "source_event_id": "5-bottom-274"}, "sha256:" + "a" * 64),
            ({**base, "source_event_id": "5-bottom-290"}, "sha256:" + "a" * 64),
            ({**base, "source_event_id": "5-bottom-292", "description": "later legitimate single"}, "sha256:" + "a" * 64),
        )

        deduplicated = _deduplicate_terminal_states(rows)

        self.assertEqual(
            [row["source_event_id"] for row, _ in deduplicated],
            ["5-bottom-272", "5-bottom-290", "5-bottom-292"],
        )

    def test_terminal_dedup_removes_only_adjacent_exact_prior_half_repeat(self):
        base = {
            "game_id": "20240724-WO-OB", "inning": 5, "outs": 3,
            "bases": [False, False, False], "description": "도슨 : 우익수 플라이 아웃",
            "batting_team_id": "WO", "pitcher_id": "fixture-p", "batter_id": "53327",
            "event_at": None, "away_score": 2, "home_score": 2, "outcome": "out",
        }
        rows = (
            ({**base, "source_event_id": "5-top-258", "half": "top"}, "sha256:" + "a" * 64),
            ({**base, "source_event_id": "5-bottom-260", "half": "bottom", "batting_team_id": "OB"}, "sha256:" + "a" * 64),
            ({**base, "source_event_id": "5-bottom-280", "half": "bottom", "batting_team_id": "OB"}, "sha256:" + "a" * 64),
        )

        deduplicated = _deduplicate_terminal_states(rows)

        self.assertEqual([row["source_event_id"] for row, _ in deduplicated], ["5-top-258", "5-bottom-280"])

    def test_verified_source_cache_requires_contiguous_relay_inning_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = SourceSnapshotCache(Path(tmp), clock=lambda: datetime(2024, 4, 1, 22, tzinfo=KST))
            game_id = "20240401-LG-HH"
            source_id = "20240401LGHH02024"
            schedule = {
                "game_id": game_id, "source_game_id": source_id, "game_date": "2024-04-01",
                "away_team_id": "LG", "home_team_id": "HH", "venue": "Fixture",
                "first_pitch": "2024-04-01T14:00:00+09:00", "official_status": "final",
            }
            cache.store(source="naver", game_date=date(2024, 4, 1), game_id="_daily", kind="schedule", endpoint="https://example.test/schedule", params={}, payload={"schedule": True}, http_metadata={"status": 200}, normalized=(schedule,))
            record = {
                "game_id": game_id, "regular_season": True, "completion_status": "final",
                "team_batting": [
                    {"team_id": "LG", "inning_runs": [0, 0, 0, 0, 0]},
                    {"team_id": "HH", "inning_runs": [0, 0, 0, 0, 0]},
                ],
                "pitcher_appearances": [{"team_id": "LG"}],
            }
            common = dict(source="naver", game_date=date(2024, 4, 1), game_id=game_id, endpoint="https://example.test/game", http_metadata={"status": 200})
            cache.store(kind="record", params={}, payload={"record": True}, normalized=(record,), **common)
            cache.store(kind="relay", params={}, payload={"relay": True}, normalized=({"game_id": game_id, "inning": 5},), **common)
            page_row = {"game_id": game_id, "source_event_id": "1-top-1", "inning": 1}
            cache.store(kind="relay-inning-01", params={"inning": 1}, payload={"page": 1}, normalized=(page_row,), **common)

            with self.assertRaisesRegex(TrainingDataError, "missing contiguous relay inning page 2"):
                load_normalized_source_cache(tmp, start=date(2024, 4, 1), end=date(2024, 4, 1))

    def test_parquet_and_sidecar_are_atomic_idempotent_and_tamper_detected(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            first = write_training_dataset(dataset, root, builder_commit="1" * 40)
            second = write_training_dataset(dataset, root, builder_commit="1" * 40)
            self.assertEqual(first, second)
            loaded = read_training_dataset(root)
            self.assertEqual(loaded.training_hash, dataset.training_hash)
            self.assertEqual(loaded.row_counts, dataset.row_counts)

            path = root / "starter-appearance-v2.parquet"
            path.write_bytes(path.read_bytes() + b"tamper")
            with self.assertRaisesRegex(TrainingDataError, "hash"):
                read_training_dataset(root)
            with self.assertRaisesRegex(TrainingDataError, "conflicting"):
                write_training_dataset(dataset, root, builder_commit="1" * 40)

    def test_training_manifest_strictly_reconciles_provenance_and_summaries(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            write_training_dataset(dataset, root, builder_commit="1" * 40)
            manifest_path = root / "training-manifest-v2.json"
            original = json.loads(manifest_path.read_text(encoding="utf-8"))

            cases = (
                ("builder format", lambda raw: raw.__setitem__("builder_commit", "fabricated"), "builder_commit"),
                ("fabricated builder", lambda raw: raw.__setitem__("builder_commit", "2" * 40), "builder_commit"),
                ("source union", lambda raw: raw.__setitem__("source_hashes", ["sha256:" + "f" * 64]), "source hashes"),
                ("minimum date", lambda raw: raw.__setitem__("min_game_date", "2024-01-01"), "date"),
                ("row count", lambda raw: raw["row_counts"].__setitem__("starter-appearance", True), "row_counts"),
                ("unavailable count", lambda raw: raw.__setitem__("unavailable_counts", {"fabricated": 1}), "unavailable"),
                ("excluded count", lambda raw: raw.__setitem__("excluded_counts", {"preseason": True}), "excluded"),
                ("fabricated excluded count", lambda raw: raw.__setitem__("excluded_counts", {"preseason": 999}), "excluded"),
                ("file hash fields", lambda raw: raw["file_hashes"].pop("starter-appearance-v2.parquet"), "file_hashes"),
            )
            for label, mutate, message in cases:
                raw = json.loads(json.dumps(original))
                mutate(raw)
                manifest_path.write_text(
                    json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
                    encoding="utf-8",
                )
                with self.subTest(label=label), self.assertRaisesRegex(TrainingDataError, message):
                    read_training_dataset(root)

            manifest_path.write_text(
                json.dumps(original, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            loaded = read_training_dataset(root, expected_builder_commit="1" * 40)
            self.assertEqual(loaded.builder_commit, "1" * 40)
            with self.assertRaisesRegex(TrainingDataError, "active builder"):
                read_training_dataset(root, expected_builder_commit="2" * 40)

    def test_cli_expected_input_error_is_concise(self):
        stderr = StringIO()
        stdout = StringIO()
        with redirect_stderr(stderr), redirect_stdout(stdout):
            code = cli_main(["build-training-data", "--start", "2025-01-02", "--end", "2025-01-01", "--regular-season-only", "--source-cache", str(FIXTURE), "--output-root", "/tmp/unused-training"])
        self.assertNotEqual(code, 0)
        self.assertIn("start date must not be after end date", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
