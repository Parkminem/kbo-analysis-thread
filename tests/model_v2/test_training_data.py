from contextlib import redirect_stderr, redirect_stdout
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

import analysis_tools.model_v2.training_data as training_data_module
import analysis_tools.model_v2.training_store as training_store_module
from analysis_tools.model_v2.cli import main as cli_main
from analysis_tools.model_v2.training_data import (
    FEATURE_SCHEMA_HASH,
    NormalizedPitcher,
    TrainingDataError,
    _bullpens_from_cache,
    _handoff_labels_from_cache,
    _reconcile_terminal_hits,
    _re_observations,
    _segments_from_cache,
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
        evidence = self.dataset.resolve_prior_evidence(g2)
        evidence_ids = tuple(item.game_id for item in evidence)
        self.assertIn("20250517-KT-LG-G1", evidence_ids)
        self.assertTrue(all(item.label_available_at < g2.scheduled_first_pitch for item in evidence))
        self.assertEqual(g2.features.prior_appearances, len(g2.features.prior_evidence))

        delayed = replace(self.games[3], label_available_at=datetime(2025, 5, 17, 18, 40, tzinfo=KST))
        rebuilt = build_training_rows(tuple(delayed if game.game_id == delayed.game_id else game for game in self.games), regular_season_only=True)
        delayed_g2 = next(row for row in rebuilt.starter_appearances if row.game_id == "20250517-KT-LG-G2" and row.team_id == "KT")
        self.assertNotIn("20250517-KT-LG-G1", tuple(item.game_id for item in rebuilt.resolve_prior_evidence(delayed_g2)))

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

        self.assertNotIn(g1.game_id, {item.game_id for item in dataset.resolve_prior_evidence(row)})

    def test_pitch_response_uses_actual_prior_opportunities_and_excludes_future_hit(self):
        g2 = next(row for row in self.dataset.team_game_segments if row.game_id == "20250517-KT-LG-G2" and row.team_id == "LG" and row.segment_id == "full_game")
        fast = next(item for item in g2.features.pitch_responses if item.label == "FAST")
        velocity = next(item for item in g2.features.velocity_responses if item.label == "140-149")
        self.assertEqual((fast.opportunities, fast.avg), (2, 0.5))
        self.assertEqual((velocity.opportunities, velocity.avg), (2, 0.5))
        self.assertEqual(g2.features.pitch_response_quality, "available")
        self.assertEqual(self.dataset.resolve_response_source_hashes(g2), ("sha256:" + "1" * 64, "sha256:" + "2" * 64))
        self.assertEqual(len(self.dataset.resolve_response_event_hashes(g2)), 2)

    def test_content_addressed_ledgers_preserve_complete_feature_provenance(self):
        g2 = next(
            row for row in self.dataset.team_game_segments
            if row.game_id == "20250517-KT-LG-G2" and row.team_id == "LG" and row.segment_id == "full_game"
        )

        prior = self.dataset.resolve_prior_evidence(g2)
        response_sources = self.dataset.resolve_response_source_hashes(g2)
        response_events = self.dataset.resolve_response_event_hashes(g2)

        self.assertEqual(len(prior), g2.features.prior_games)
        self.assertEqual(tuple(item.game_id for item in prior), ("20240401-LG-HH", "20240402-HH-LG", "20250517-KT-LG-G1"))
        self.assertEqual(response_sources, ("sha256:" + "1" * 64, "sha256:" + "2" * 64))
        self.assertEqual(len(response_events), g2.features.pitch_response_event_count)
        self.assertEqual(g2.source_hashes, next(game.source_hashes for game in self.games if game.game_id == g2.game_id))
        self.assertRegex(g2.features.prior_evidence.head, r"^sha256:[0-9a-f]{64}$")
        self.assertRegex(g2.features.pitch_response_evidence.head, r"^sha256:[0-9a-f]{64}$")

    def test_label_availability_policy_and_quality_are_persisted_on_games_and_rows(self):
        game = self.games[0]
        row = next(item for item in self.dataset.starter_appearances if item.game_id == game.game_id)

        self.assertEqual(row.label_availability_policy, game.label_availability_policy)
        self.assertEqual(row.label_availability_quality, game.label_availability_quality)
        self.assertTrue(row.label_availability_policy)
        self.assertTrue(row.label_availability_quality)

    def test_compact_row_size_does_not_grow_with_the_full_prior_prefix(self):
        template = next(game for game in self.games if game.game_id == "20240401-LG-HH")
        games = []
        for index in range(120):
            game_date = date(2024, 1, 1) + timedelta(days=index)
            game_id = f"{game_date:%Y%m%d}-LG-HH"
            source_hash = "sha256:" + f"{index + 1:064x}"
            first_pitch = datetime.combine(game_date, datetime.min.time(), KST) + timedelta(hours=14)
            segments = tuple(replace(
                segment,
                re_observations=tuple(replace(observation, source_hashes=(source_hash,)) for observation in segment.re_observations),
            ) for segment in template.team_segments)
            events = tuple(replace(event, game_id=game_id, source_hashes=(source_hash,)) for event in template.pitch_events)
            games.append(replace(
                template,
                game_id=game_id,
                source_game_id=f"source-{game_date:%Y%m%d}",
                game_date=game_date,
                scheduled_first_pitch=first_pitch,
                label_available_at=first_pitch + timedelta(hours=10),
                source_hashes=(source_hash,),
                team_segments=segments,
                pitch_events=events,
            ))

        dataset = build_training_rows(tuple(reversed(games)), regular_season_only=True)
        final_row = next(
            row for row in dataset.starter_appearances
            if row.game_id == games[-1].game_id and row.source_player_id == template.pitchers[0].source_player_id
        )

        self.assertEqual(len(dataset.resolve_prior_evidence(final_row)), 119)
        compact_bytes = json.dumps(
            _jsonable(final_row), sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        self.assertLess(len(compact_bytes), 8_192)
        self.assertLessEqual(len(dataset.evidence_ledger), len(dataset.all_rows))
        self.assertEqual(dataset.training_hash, build_training_rows(tuple(games), regular_season_only=True).training_hash)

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
        self.assertEqual(dataset.resolve_response_source_hashes(target), ("sha256:" + "1" * 64,))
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
        self.assertEqual(dataset.resolve_response_source_hashes(row), ())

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
        self.assertIn(broken_event.source_hashes[0], dataset.resolve_response_source_hashes(target))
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
            (replace(starter, features=replace(starter.features, prior_evidence=replace(starter.features.prior_evidence, head=""))), "chain head"),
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
                pitch_response_evidence=replace(features.pitch_response_evidence, count=features.pitch_response_evidence.count + 1),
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
            replace(
                no_prior.features,
                pitch_response_evidence=replace(no_prior.features.pitch_response_evidence, head="sha256:" + "f" * 64),
            ),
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
                replace(unavailable_base, pitch_response_evidence=replace(unavailable_base.pitch_response_evidence, count=0, head=None)),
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
            (response_row, lambda raw: raw["features"]["prior_evidence"].__setitem__("unknown", True), "prior evidence reference fields"),
            (response_row, lambda raw: raw["features"]["pitch_responses"][0].__setitem__("unknown", True), "response fields"),
            (re_row, lambda raw: raw["labels"]["re_observations"][0].__setitem__("unknown", True), "RE observation fields"),
            (response_row, lambda raw: raw["features"].__setitem__("prior_evidence", "not-an-object"), "prior evidence reference"),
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
    def test_handoff_label_starts_at_first_relief_pitch_and_includes_inherited_runs(self):
        def pitcher(player, starter, outs):
            return NormalizedPitcher(
                "LG", player, player, starter, outs, max(outs, 1), 10, 0, 0, 0, 0,
                outs, 0, None if starter else 5, 0, "starter" if starter else "long",
                ("rotation",) if starter else ("official-entry-inning-5",), "low",
            )

        baseline_hash = "sha256:" + "a" * 64
        source_hash = "sha256:" + "b" * 64
        common = {
            "game_id": "20240401-LG-HH", "inning": 5, "half": "bottom",
            "batting_team_id": "HH", "batter_id": "hitter", "event_at": None,
            "away_score": 0, "pitcher_id": "reliever",
        }
        relay = (
            ({**common, "source_event_id": "5-bottom-09", "relay_block_id": "change",
              "option_type": 2, "pitcher_id": "reliever", "outs": 0,
              "bases": [True, True, False], "home_score": 0, "outcome": None}, baseline_hash),
            ({**common, "source_event_id": "5-bottom-10", "relay_block_id": "pa1",
              "option_type": 1, "outs": 0, "bases": [True, True, False],
              "home_score": 0, "outcome": None}, source_hash),
            ({**common, "source_event_id": "5-bottom-11", "relay_block_id": "runner",
              "option_type": 24, "outs": 0, "bases": [True, False, False],
              "home_score": 1, "outcome": None}, source_hash),
            ({**common, "source_event_id": "5-bottom-20", "relay_block_id": "pa2",
              "option_type": 13, "outs": 1, "bases": [True, False, False],
              "home_score": 1, "outcome": "out"}, source_hash),
            ({**common, "source_event_id": "5-bottom-30", "relay_block_id": "pa3",
              "option_type": 13, "outs": 2, "bases": [False, False, False],
              "home_score": 2, "outcome": "out"}, source_hash),
            ({**common, "source_event_id": "5-bottom-40", "relay_block_id": "pa4",
              "option_type": 13, "outs": 3, "bases": [False, False, False],
              "home_score": 2, "outcome": "out"}, source_hash),
            ({**common, "source_event_id": "6-bottom-10", "relay_block_id": "late",
              "option_type": 13, "inning": 6, "outs": 0,
              "bases": [False, False, False], "home_score": 3,
              "outcome": "home_run"}, source_hash),
        )

        labels = _handoff_labels_from_cache(
            "20240401-LG-HH", "LG", "HH",
            (pitcher("starter", True, 12), pitcher("reliever", False, 3)),
            relay,
        )

        self.assertEqual(len(labels), 1)
        self.assertEqual(
            (labels[0].team_id, labels[0].starter_outs, labels[0].bridge_outs,
             labels[0].official_bridge_runs, labels[0].source_sha256),
            ("LG", 12, 3, 2, (baseline_hash, source_hash)),
        )

    def test_handoff_label_stops_at_team_out_15_and_excludes_non_early_starters(self):
        def pitcher(player, starter, outs):
            return NormalizedPitcher(
                "LG", player, player, starter, outs, max(outs, 1), 10, 0, 0, 0, 0,
                outs, 0, None if starter else 5, 0, "starter" if starter else "long",
                ("rotation",) if starter else ("official-entry-inning-5",), "low",
            )

        source_hash = "sha256:" + "c" * 64
        common = {
            "game_id": "20240401-LG-HH", "inning": 5, "half": "bottom",
            "batting_team_id": "HH", "batter_id": "hitter", "event_at": None,
            "away_score": 0, "pitcher_id": "reliever",
            "bases": [False, False, False],
        }
        relay = (
            ({**common, "source_event_id": "5-bottom-10", "relay_block_id": "pitch",
              "option_type": 1, "outs": 1, "home_score": 0, "outcome": None}, source_hash),
            ({**common, "source_event_id": "5-bottom-20", "relay_block_id": "score",
              "option_type": 13, "outs": 1, "home_score": 1,
              "outcome": "single"}, source_hash),
            ({**common, "source_event_id": "5-bottom-30", "relay_block_id": "out",
              "option_type": 13, "outs": 2, "home_score": 1,
              "outcome": "out"}, source_hash),
            ({**common, "source_event_id": "5-bottom-40", "relay_block_id": "out2",
              "option_type": 13, "outs": 3, "home_score": 1,
              "outcome": "out"}, source_hash),
        )

        early = _handoff_labels_from_cache(
            "20240401-LG-HH", "LG", "HH",
            (pitcher("starter", True, 13), pitcher("reliever", False, 2)), relay,
        )
        complete = _handoff_labels_from_cache(
            "20240401-LG-HH", "LG", "HH",
            (pitcher("starter", True, 15), pitcher("reliever", False, 1)), relay,
        )

        self.assertEqual(
            (early[0].bridge_outs, early[0].official_bridge_runs), (2, 1)
        )
        self.assertEqual(complete, ())

    def test_re24_uses_runner_state_changes_between_plate_appearances(self):
        source_hash = "sha256:" + "a" * 64

        def row(sequence, block, *, outs, bases, score, outcome=None, pitcher="starter"):
            return ({
                "game_id": "20240401-LG-HH",
                "source_event_id": f"1-top-{sequence}",
                "relay_block_id": f"1-top-{block}",
                "option_type": 13 if outcome is not None else 14,
                "inning": 1,
                "half": "top",
                "outs": outs,
                "bases": bases,
                "description": f"state {sequence}",
                "batting_team_id": "LG",
                "pitcher_id": pitcher,
                "batter_id": f"batter-{block}",
                "event_at": None,
                "away_score": score,
                "home_score": 0,
                "outcome": outcome,
            }, source_hash)

        rows = (
            row(10, "pa1", outs=0, bases=[True, False, False], score=0, outcome="single"),
            row(11, "steal", outs=0, bases=[False, True, False], score=0),
            row(20, "pa2", outs=1, bases=[False, True, False], score=0, outcome="out"),
            row(21, "caught-stealing", outs=2, bases=[False, False, False], score=0),
            row(30, "pa3", outs=2, bases=[True, False, False], score=0, outcome="walk"),
            row(31, "wild-pitch", outs=2, bases=[False, True, False], score=0),
            row(32, "runner-score", outs=2, bases=[False, False, False], score=1),
            row(40, "pa4", outs=3, bases=[False, False, False], score=1, outcome="out"),
        )

        observations = _re_observations("LG", "LG", rows, (1,))

        self.assertEqual(
            [(item.outs, item.base_mask, item.runs_to_end) for item in observations],
            [(0, 0, 1), (0, 2, 1), (2, 0, 1), (2, 0, 0)],
        )
        self.assertTrue(all(item.source_hashes == (source_hash,) for item in observations))

    def test_segment_re24_consumes_runner_only_score_state_not_only_terminal_pas(self):
        source_hash = "sha256:" + "a" * 64
        batting = (
            {"team_id": "LG", "runs": 1, "hits": 1, "walks": 0, "hit_by_pitch": 0,
             "walks_hbp": 0, "home_runs": 0, "gdp": 0, "inning_runs": (1, 0, 0, 0, 0)},
            {"team_id": "HH", "runs": 0, "hits": 0, "walks": 0, "hit_by_pitch": 0,
             "walks_hbp": 0, "home_runs": 0, "gdp": 0, "inning_runs": (0, 0, 0, 0, 0)},
        )
        common = {"inning": 1, "outs": 0, "home_score": 0, "bases": (False, False, False)}
        rows = (
            ({**common, "source_event_id": "1-top-1", "half": "top", "batting_team_id": "LG",
              "away_score": 0, "option_type": 13, "outcome": "single", "bases": (True, False, False)}, source_hash),
            ({**common, "source_event_id": "1-top-2", "half": "top", "batting_team_id": "LG",
              "away_score": 1, "option_type": 24, "outcome": None}, source_hash),
            ({**common, "source_event_id": "1-bottom-1", "half": "bottom", "batting_team_id": "HH",
              "away_score": 1, "option_type": 13, "outcome": "out"}, source_hash),
        )

        segments = _segments_from_cache("20240401-LG-HH", "LG", "HH", batting, rows)
        lg = next(item for item in segments if item.team_id == "LG" and item.segment_id == "full_game")
        self.assertEqual([(item.base_mask, item.runs_to_end) for item in lg.re_observations], [(0, 1)])

    def test_re24_ignores_only_unchanged_administrative_rows_for_unplayed_half(self):
        source_hash = "sha256:" + "a" * 64
        played = ({
            "inning": 1, "option_type": 13, "outs": 1, "bases": (False, False, False),
            "away_score": 0, "home_score": 0, "outcome": "out",
        }, source_hash)
        administrative = ({
            "inning": 2, "option_type": None, "outs": 0, "bases": (False, False, False),
            "away_score": 0, "home_score": 0, "outcome": None,
        }, source_hash)

        observations = _re_observations("LG", "LG", (played, administrative), (0, None))
        self.assertEqual(len(observations), 1)

        changed = (dict(administrative[0], bases=(True, False, False)), source_hash)
        with self.assertRaisesRegex(TrainingDataError, "inning score is unavailable"):
            _re_observations("LG", "LG", (played, changed), (0, None))

    def test_re24_ignores_post_half_type99_game_summary_state_reset(self):
        source_hash = "sha256:" + "a" * 64
        terminal = ({
            "inning": 1, "option_type": 13, "outs": 3, "bases": (False, False, False),
            "away_score": 4, "home_score": 10, "outcome": "out", "source_event_id": "5-top-351",
        }, source_hash)
        summary = ({
            "inning": 1, "option_type": 99, "outs": 0, "bases": (False, False, False),
            "away_score": 4, "home_score": 10, "outcome": None, "source_event_id": "5-top-356",
        }, source_hash)

        observations = _re_observations("SSG", "SSG", (terminal, summary), (4,))
        self.assertEqual(len(observations), 1)

    def test_re24_splits_multiple_plate_appearances_in_one_official_relay_block(self):
        source_hash = "sha256:" + "c" * 64
        common = {
            "game_id": "20240401-LG-HH", "relay_block_id": "1-top-block-1",
            "inning": 1, "half": "top", "batting_team_id": "LG",
            "pitcher_id": "pitcher", "event_at": None, "away_score": 0, "home_score": 0,
        }
        rows = (
            ({**common, "source_event_id": "1-top-1", "option_type": 8, "outs": 0,
              "bases": [False, False, False], "description": "batter one", "batter_id": "b1", "outcome": None}, source_hash),
            ({**common, "source_event_id": "1-top-2", "option_type": 13, "outs": 1,
              "bases": [False, False, False], "description": "batter one out", "batter_id": "b1", "outcome": "out"}, source_hash),
            ({**common, "source_event_id": "1-top-3", "option_type": 1, "outs": 1,
              "bases": [False, False, False], "description": "batter two pitch", "batter_id": "b2", "outcome": None}, source_hash),
            ({**common, "source_event_id": "1-top-4", "option_type": 13, "outs": 2,
              "bases": [False, False, False], "description": "batter two out", "batter_id": "b2", "outcome": "out"}, source_hash),
        )

        observations = _re_observations("LG", "LG", rows, (0,))

        self.assertEqual(
            [(item.outs, item.base_mask, item.runs_to_end) for item in observations],
            [(0, 0, 0), (1, 0, 0)],
        )

    def test_bullpen_attributes_non_pa_outs_and_runs_before_pitching_change_to_starter(self):
        def pitcher(player, starter, outs):
            return NormalizedPitcher(
                "LG", player, player, starter, outs, max(outs, 1), 10, 0, 0, 0, 0, outs, 0,
                None if starter else 5, 0, "starter" if starter else "long",
                ("rotation",) if starter else ("official-entry-inning-5",), "low",
            )

        source_hash = "sha256:" + "b" * 64
        common = {
            "game_id": "20240401-LG-HH", "inning": 5, "half": "bottom",
            "batting_team_id": "HH", "batter_id": "hitter", "event_at": None,
            "away_score": 0, "home_score": 0,
        }
        relay = (
            ({**common, "source_event_id": "5-bottom-10", "relay_block_id": "5-bottom-pa1", "option_type": 13,
              "pitcher_id": "starter", "outs": 0, "bases": [True, False, False],
              "description": "single", "outcome": "single"}, source_hash),
            ({**common, "source_event_id": "5-bottom-11", "relay_block_id": "5-bottom-pickoff", "option_type": 14,
              "pitcher_id": "starter", "outs": 1, "bases": [False, False, False],
              "description": "pickoff", "outcome": None}, source_hash),
            ({**common, "source_event_id": "5-bottom-12", "relay_block_id": "5-bottom-wild-pitch", "option_type": 24,
              "pitcher_id": "starter", "outs": 1, "bases": [False, False, False], "home_score": 1,
              "description": "runner-only score", "outcome": None}, source_hash),
            ({**common, "source_event_id": "5-bottom-13", "relay_block_id": "5-bottom-change", "option_type": 2,
              "pitcher_id": "reliever", "outs": 1, "bases": [False, False, False], "home_score": 1,
              "description": "pitching change", "outcome": None}, source_hash),
            ({**common, "source_event_id": "5-bottom-20", "relay_block_id": "5-bottom-pa2", "option_type": 13,
              "pitcher_id": "reliever", "outs": 2, "bases": [False, False, False], "home_score": 1,
              "description": "out", "outcome": "out"}, source_hash),
            ({**common, "source_event_id": "5-bottom-30", "relay_block_id": "5-bottom-pa3", "option_type": 13,
              "pitcher_id": "reliever", "outs": 3, "bases": [False, False, False], "home_score": 1,
              "description": "out", "outcome": "out"}, source_hash),
        )
        batting = (
            {"team_id": "LG", "inning_runs": [0, 0, 0, 0, 0]},
            {"team_id": "HH", "inning_runs": [0, 0, 0, 0, 1]},
        )

        bullpen = _bullpens_from_cache(
            "20240401-LG-HH", "LG", "HH", batting,
            (pitcher("starter", True, 1), pitcher("reliever", False, 2)), relay,
        )

        lg = next(item for item in bullpen if item.team_id == "LG")
        self.assertEqual((lg.outs, lg.runs, lg.role_mixture), (2, 0, (("long", 1),)))

    def test_label_availability_policy_tightens_ordinary_finals_but_quarantines_ambiguity(self):
        first_pitch = datetime(2025, 4, 1, 18, 30, tzinfo=KST)
        last_pitch = datetime(2025, 4, 1, 21, 42, tzinfo=KST)

        ordinary = training_data_module._label_availability(
            first_pitch, (last_pitch,), timing_ambiguous=False,
        )
        ambiguous = training_data_module._label_availability(
            first_pitch, (last_pitch,), timing_ambiguous=True,
        )

        self.assertEqual(
            ordinary,
            (
                datetime(2025, 4, 2, 6, 0, tzinfo=KST),
                "next-local-0600-after-reliable-relay-v2",
                "inferred_next_day_0600",
            ),
        )
        self.assertEqual(
            ambiguous,
            (
                datetime(2025, 4, 3, 6, 0, tzinfo=KST),
                "next-local-0600-plus-24h-quarantine-v2",
                "quarantined_ambiguous_relay_timing",
            ),
        )
        self.assertLess(ordinary[0], datetime(2025, 4, 2, 18, 30, tzinfo=KST))
        self.assertGreater(ordinary[0], datetime(2025, 4, 1, 17, 0, tzinfo=KST))
        self.assertFalse(ordinary[0] < ordinary[0])

    def test_untimestamped_relay_tail_uses_official_order_and_final_timed_block(self):
        source_hash = "sha256:" + "1" * 64

        def row(sequence, option_type, *, block, event_at=None, outs=2, bases=(True, False, False), score=2, outcome=None):
            return ({
                "inning": 8, "half": "bottom", "source_event_id": f"8-bottom-{sequence}",
                "relay_block_id": block, "option_type": option_type, "event_at": event_at,
                "outs": outs, "bases": list(bases), "away_score": 1, "home_score": score,
                "outcome": outcome,
            }, source_hash)

        timed = row(200, 1, block="8-bottom-pa-20", event_at="2025-04-01T21:00:00+09:00")
        corroborated_terminal = row(
            201, 13, block="8-bottom-pa-20", outs=3, bases=(False, False, False), outcome="out",
        )
        later_untimed_pitch = row(210, 1, block="8-bottom-pa-21")
        later_runner_score = row(
            211, 24, block="8-bottom-runner-21", outs=3, bases=(False, False, False), score=3,
        )
        harmless_earlier_metadata = row(190, 7, block="8-bottom-review-19")
        correction_overlay = row(
            202, 13, block="8-bottom-correction-20", outs=3,
            bases=(False, False, False), outcome=None,
        )
        later_inning = ({
            **later_runner_score[0], "inning": 9, "half": "top",
            "source_event_id": "9-top-220", "relay_block_id": "9-top-pa-1",
        }, source_hash)

        cases = (
            ("ordinary timed PA terminal", (corroborated_terminal,), (timed,), False),
            ("same-inning untimed pitch", (corroborated_terminal,), (timed, later_untimed_pitch), True),
            ("same-inning runner state change", (corroborated_terminal, later_runner_score), (timed,), True),
            ("earlier metadata", (harmless_earlier_metadata, corroborated_terminal), (timed,), False),
            ("later unchanged correction overlay", (corroborated_terminal, correction_overlay), (timed,), False),
            ("later inning", (corroborated_terminal, later_inning), (timed,), True),
        )
        for label, relay, pitches, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(
                    training_data_module._has_ambiguous_untimed_tail((timed, *relay), pitches), expected,
                )

    def test_label_availability_rolls_to_next_local_day_and_preserves_strict_boundary(self):
        first_pitch = datetime(2025, 4, 1, 23, 50, tzinfo=KST)
        last_pitch = datetime(2025, 4, 2, 0, 15, tzinfo=KST)
        available_at, policy, quality = training_data_module._label_availability(
            first_pitch, (last_pitch,), timing_ambiguous=False,
        )

        self.assertEqual(available_at, datetime(2025, 4, 2, 6, 0, tzinfo=KST))
        self.assertEqual(policy, training_data_module.CACHE_LABEL_AVAILABILITY_POLICY)
        self.assertEqual(quality, "inferred_next_day_0600")
        self.assertFalse(available_at < available_at)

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

    def test_bullpen_ignores_post_half_type99_game_summary_state_reset(self):
        def pitcher(team, player, starter, outs):
            return NormalizedPitcher(
                team, player, player, starter, outs, max(outs, 1), 10, 0, 0, 0, 0, 1, 0,
                None if starter else 5, 0, "starter" if starter else "middle", (), "low",
            )

        pitchers = (
            pitcher("SSG", "ssg-starter", True, 15),
            pitcher("KIA", "kia-starter", True, 12),
            pitcher("KIA", "kia-relief", False, 3),
        )
        batting = (
            {"team_id": "SSG", "inning_runs": [1, 1, 1, 1, 0]},
            {"team_id": "KIA", "inning_runs": [2, 2, 2, 2, 2]},
        )
        common = {
            "game_id": "20240827-SSG-KIA", "inning": 5, "half": "top",
            "batting_team_id": "SSG", "pitcher_id": "kia-relief", "bases": [False, False, False],
            "away_score": 4, "home_score": 10, "batter_id": "fixture", "event_at": None,
        }
        relay = (
            ({**common, "source_event_id": "5-top-351", "option_type": 13, "outs": 3,
              "description": "out", "outcome": "out"}, "sha256:" + "a" * 64),
            ({**common, "source_event_id": "5-top-356", "option_type": 99, "outs": 0,
              "description": "summary", "outcome": None}, "sha256:" + "a" * 64),
        )

        bullpens = _bullpens_from_cache("20240827-SSG-KIA", "SSG", "KIA", batting, pitchers, relay)
        kia = next(row for row in bullpens if row.team_id == "KIA")
        self.assertEqual((kia.outs, kia.runs), (3, 0))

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
            self.assertEqual(games[0].label_available_at, datetime(2024, 4, 2, 6, 0, tzinfo=KST))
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
            "relay_block_id": "5-bottom-block-270",
        }
        rows = (
            ({**base, "source_event_id": "5-bottom-272"}, "sha256:" + "a" * 64),
            ({**base, "source_event_id": "5-bottom-273", "outs": 0, "outcome": None, "option_type": 1}, "sha256:" + "a" * 64),
            ({**base, "source_event_id": "5-bottom-274"}, "sha256:" + "a" * 64),
            ({**base, "source_event_id": "5-bottom-290", "relay_block_id": "5-bottom-block-290"}, "sha256:" + "a" * 64),
            ({**base, "source_event_id": "5-bottom-292", "relay_block_id": "5-bottom-block-292", "description": "later legitimate single"}, "sha256:" + "a" * 64),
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

    def test_terminal_dedup_drops_suppressed_prior_half_state_replay_after_header(self):
        source_hash = "sha256:" + "a" * 64
        terminal = {
            "game_id": "20240724-WO-OB", "source_event_id": "5-top-258", "inning": 5,
            "half": "top", "outs": 3, "bases": [False, False, False],
            "description": "도슨 : 우익수 플라이 아웃", "batting_team_id": "WO",
            "pitcher_id": "fixture-p", "batter_id": "53327", "away_score": 2,
            "home_score": 2, "outcome": "out", "option_type": 13,
        }
        header = {
            **terminal, "source_event_id": "5-bottom-259", "half": "bottom", "outs": 0,
            "batting_team_id": "OB", "batter_id": "66209", "description": "5회말 두산 공격",
            "outcome": None, "option_type": 0,
        }
        replay = {
            **terminal, "source_event_id": "5-bottom-260", "half": "bottom",
            "batting_team_id": "OB", "outcome": None, "option_type": 13,
        }

        deduplicated = _deduplicate_terminal_states(
            ((terminal, source_hash), (header, source_hash), (replay, source_hash)),
        )
        self.assertEqual([row["source_event_id"] for row, _ in deduplicated], ["5-top-258", "5-bottom-259"])

    def test_terminal_dedup_removes_interleaved_inning_prefix_replay_blocks(self):
        source_hash = "sha256:" + "a" * 64
        common = {
            "game_id": "20260513-NC-LT", "inning": 9, "half": "top", "batting_team_id": "NC",
            "away_score": 4, "home_score": 10, "bases": [False, False, False],
            "pitcher_id": "62528", "batter_id": "64022", "outcome": None,
        }
        rows = (
            ({**common, "source_event_id": "9-top-529", "relay_block_id": "9-top-block-529",
              "option_type": 0, "outs": 0, "description": "9회초 NC 공격"}, source_hash),
            ({**common, "source_event_id": "9-top-539", "relay_block_id": "9-top-block-530",
              "option_type": 13, "outs": 1, "description": "안중열 : 유격수 땅볼 아웃", "outcome": "out"}, source_hash),
            ({**common, "source_event_id": "9-top-541-2", "relay_block_id": "9-top-block-541",
              "option_type": 0, "outs": 0, "description": "9회초 NC 공격"}, source_hash),
            ({**common, "source_event_id": "9-top-542", "relay_block_id": "9-top-block-540",
              "option_type": 1, "outs": 1, "description": "2구 헛스윙", "batter_id": "50996"}, source_hash),
            ({**common, "source_event_id": "9-top-543-2", "relay_block_id": "9-top-block-542",
              "option_type": 2, "outs": 0, "description": "포수 손성빈 : 투수 김원중으로 교체"}, source_hash),
            ({**common, "source_event_id": "9-top-544-2", "relay_block_id": "9-top-block-542",
              "option_type": 2, "outs": 0, "description": "replayed substitution"}, source_hash),
        )

        deduplicated = _deduplicate_terminal_states(rows)
        self.assertEqual(
            [row["source_event_id"] for row, _ in deduplicated],
            ["9-top-529", "9-top-539", "9-top-542"],
        )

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
            self.assertTrue((root / "CURRENT").is_file())
            self.assertEqual(first.manifest_path.parent, second.manifest_path.parent)

            path = first.manifest_path.parent / "starter-appearance-v3.parquet"
            path.write_bytes(path.read_bytes() + b"tamper")
            with self.assertRaisesRegex(TrainingDataError, "hash"):
                read_training_dataset(root)
            with self.assertRaisesRegex(TrainingDataError, "hash"):
                write_training_dataset(dataset, root, builder_commit="1" * 40)

    def test_training_manifest_strictly_reconciles_provenance_and_summaries(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            write_training_dataset(dataset, root, builder_commit="1" * 40)
            manifest_path = write_training_dataset(
                dataset, root, builder_commit="1" * 40,
            ).manifest_path
            original = json.loads(manifest_path.read_text(encoding="utf-8"))

            cases = (
                ("builder format", lambda raw: raw.__setitem__("builder_commit", "fabricated"), "builder_commit"),
                ("fabricated builder", lambda raw: raw.__setitem__("builder_commit", "2" * 40), "schema fingerprint"),
                ("source union", lambda raw: raw.__setitem__("source_hashes", ["sha256:" + "f" * 64]), "source hashes"),
                ("minimum date", lambda raw: raw.__setitem__("min_game_date", "2024-01-01"), "date"),
                ("row count", lambda raw: raw["row_counts"].__setitem__("starter-appearance", True), "row_counts"),
                ("unavailable count", lambda raw: raw.__setitem__("unavailable_counts", {"fabricated": 1}), "unavailable"),
                ("excluded count", lambda raw: raw.__setitem__("excluded_counts", {"preseason": True}), "excluded"),
                ("fabricated excluded count", lambda raw: raw.__setitem__("excluded_counts", {"preseason": 999}), "schema fingerprint"),
                ("file hash fields", lambda raw: raw["file_hashes"].pop("starter-appearance-v3.parquet"), "file_hashes"),
                ("PyArrow writer version", lambda raw: raw["parquet_writer"].__setitem__("pyarrow_version", "0.0.0"), "writer version/options"),
                ("physical schema digest", lambda raw: raw.__setitem__("physical_schema_hash", "sha256:" + "f" * 64), "schema fingerprint"),
                ("file schema digest fields", lambda raw: raw["file_schema_hashes"].pop("starter-appearance-v3.parquet"), "schema fingerprint"),
                ("row-group count", lambda raw: raw["file_row_groups"].__setitem__("starter-appearance-v3.parquet", 999), "row-group"),
            )
            for label, mutate, message in cases:
                raw = json.loads(json.dumps(original))
                mutate(raw)
                manifest_path.write_text(
                    json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
                    encoding="utf-8",
                )
                (root / "CURRENT").write_bytes(training_data_module._pointer_data(
                    original["generation_id"], training_data_module._file_hash(manifest_path),
                ))
                with self.subTest(label=label), self.assertRaisesRegex(TrainingDataError, message):
                    read_training_dataset(root)

            manifest_path.write_text(
                json.dumps(original, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            (root / "CURRENT").write_bytes(training_data_module._pointer_data(
                original["generation_id"], training_data_module._file_hash(manifest_path),
            ))
            loaded = read_training_dataset(root, expected_builder_commit="1" * 40)
            self.assertEqual(loaded.builder_commit, "1" * 40)
            with self.assertRaisesRegex(TrainingDataError, "active builder"):
                read_training_dataset(root, expected_builder_commit="2" * 40)

    def test_generation_publication_is_retryable_batched_and_rejects_link_substitution(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            with patch.object(training_data_module, "_publish_current_pointer", side_effect=OSError("crash before commit")):
                with self.assertRaisesRegex(OSError, "crash before commit"):
                    write_training_dataset(dataset, root, builder_commit="1" * 40)
            self.assertFalse((root / "CURRENT").exists())

            with patch.object(training_data_module, "PARQUET_BATCH_ROWS", 3):
                publication = write_training_dataset(dataset, root, builder_commit="1" * 40)
            manifest = json.loads(publication.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["logical_schema_version"], "3.0")
            self.assertRegex(manifest["logical_schema_hash"], r"^sha256:[0-9a-f]{64}$")
            self.assertRegex(manifest["physical_schema_hash"], r"^sha256:[0-9a-f]{64}$")
            self.assertEqual(manifest["parquet_writer"]["pyarrow_version"], training_data_module.pa.__version__)
            self.assertGreater(manifest["file_row_groups"]["starter-appearance-v3.parquet"], 1)

            target = publication.manifest_path.parent / "starter-appearance-v3.parquet"
            hardlink = target.with_name("hardlinked.parquet")
            os.link(target, hardlink)
            with self.assertRaisesRegex(TrainingDataError, "hardlink"):
                read_training_dataset(root)
            hardlink.unlink()

            pointer = root / "CURRENT"
            pointer_bytes = pointer.read_bytes()
            pointer.unlink()
            pointer.symlink_to(publication.manifest_path.parent.name)
            with self.assertRaisesRegex(TrainingDataError, "CURRENT"):
                read_training_dataset(root)
            pointer.unlink()
            pointer.write_bytes(pointer_bytes)
            self.assertEqual(read_training_dataset(root).training_hash, dataset.training_hash)

    def test_obsolete_lock_symlink_is_removed_and_ancestor_components_reject_symlinks(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "training"
            root.mkdir()
            external = base / "external-lock"
            external.write_bytes(b"unchanged")
            (root / ".publication.lock").symlink_to(external)
            write_training_dataset(dataset, root, builder_commit="1" * 40)
            self.assertEqual(external.read_bytes(), b"unchanged")
            self.assertFalse((root / ".publication.lock").exists())

            real_parent = base / "real-parent"
            real_parent.mkdir()
            alias = base / "alias"
            alias.symlink_to(real_parent, target_is_directory=True)
            with self.assertRaisesRegex(TrainingDataError, "ancestr|symlink"):
                write_training_dataset(dataset, alias / "training", builder_commit="1" * 40)

    def test_recreating_obsolete_lock_file_cannot_split_directory_lock_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            root.mkdir()
            lock_path = root / ".publication.lock"
            lock_path.write_bytes(b"legacy")
            acquired = threading.Event()
            attempted = threading.Event()

            def second_lock():
                attempted.set()
                with training_store_module.publication_lock(root):
                    acquired.set()

            with ThreadPoolExecutor(max_workers=1) as pool:
                with training_store_module.publication_lock(root):
                    lock_path.unlink(missing_ok=True)
                    lock_path.write_bytes(b"replacement")
                    future = pool.submit(second_lock)
                    self.assertTrue(attempted.wait(1))
                    self.assertFalse(acquired.wait(0.1))
                future.result(timeout=1)
                self.assertTrue(acquired.is_set())

    def test_directory_lock_allows_readers_and_serializes_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            root.mkdir()
            second_reader = threading.Event()
            writer_attempted = threading.Event()
            writer_acquired = threading.Event()

            def read_lock():
                with training_store_module.publication_read_lock(root):
                    second_reader.set()

            def write_lock():
                writer_attempted.set()
                with training_store_module.publication_lock(root):
                    writer_acquired.set()

            with ThreadPoolExecutor(max_workers=2) as pool:
                with training_store_module.publication_read_lock(root):
                    reader = pool.submit(read_lock)
                    writer = pool.submit(write_lock)
                    self.assertTrue(second_reader.wait(1))
                    self.assertTrue(writer_attempted.wait(1))
                    self.assertFalse(writer_acquired.wait(0.1))
                reader.result(timeout=1)
                writer.result(timeout=1)
                self.assertTrue(writer_acquired.is_set())

    def test_root_replacement_immediately_before_current_commit_fails_closed(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"

            def replace_before(stage, handle):
                if stage == "before":
                    root.rename(root.with_name("displaced-before"))
                    root.mkdir()

            with patch.object(
                training_data_module, "_publication_root_hook", side_effect=replace_before,
                create=True,
            ), self.assertRaisesRegex(TrainingDataError, "root.*changed"):
                write_training_dataset(dataset, root, builder_commit="1" * 40)
            self.assertFalse((root / "CURRENT").exists())

    def test_root_replacement_after_current_write_fails_before_success_return(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"

            def replace_after(stage, handle):
                if stage == "after":
                    root.rename(root.with_name("displaced-after"))
                    root.mkdir()

            with patch.object(
                training_data_module, "_publication_root_hook", side_effect=replace_after,
                create=True,
            ), self.assertRaisesRegex(TrainingDataError, "root.*changed"):
                write_training_dataset(dataset, root, builder_commit="1" * 40)
            self.assertFalse((root / "CURRENT").exists())

    def test_reader_root_replacement_before_return_fails_closed(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            write_training_dataset(dataset, root, builder_commit="1" * 40)

            def replace_reader(handle):
                root.rename(root.with_name("displaced-reader"))
                root.mkdir()

            with patch.object(
                training_data_module, "_reader_root_hook", side_effect=replace_reader,
                create=True,
            ), self.assertRaisesRegex(TrainingDataError, "root.*changed"):
                read_training_dataset(root)
            self.assertFalse((root / "CURRENT").exists())

    def test_reader_rejects_file_swapped_after_hash_before_decode(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            publication = write_training_dataset(dataset, root, builder_commit="1" * 40)
            target = publication.manifest_path.parent / "starter-appearance-v3.parquet"
            replacement = target.with_name("replacement.parquet")
            replacement.write_bytes(target.read_bytes())
            original_hash = training_data_module._hash_open_descriptor
            swapped = False

            def swap_after_hash(descriptor):
                nonlocal swapped
                digest = original_hash(descriptor)
                if not swapped and os.fstat(descriptor).st_ino == target.stat().st_ino:
                    backup = target.with_name("original.parquet")
                    target.replace(backup)
                    replacement.replace(target)
                    swapped = True
                return digest

            with patch.object(training_data_module, "_hash_open_descriptor", side_effect=swap_after_hash):
                with self.assertRaisesRegex(TrainingDataError, "changed during secure read"):
                    read_training_dataset(root)

    def test_locked_training_snapshot_cannot_mix_pointer_metadata_and_rows(self):
        first = build_training_rows(
            load_normalized_history(FIXTURE), regular_season_only=True,
        )
        second = replace(first.with_rows(first.all_rows[:-1]), builder_commit=None)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            other = Path(tmp) / "other"
            first_publication = write_training_dataset(
                first, root, builder_commit="1" * 40,
            )
            second_publication = write_training_dataset(
                second, other, builder_commit="2" * 40,
            )
            second_generation = second_publication.manifest_path.parent
            shutil.copytree(
                second_generation, root / "generations" / second_generation.name,
            )
            (root / "CURRENT").rename(root / "current")
            second_pointer = (
                json.dumps(
                    {
                        "generation_id": second_generation.name,
                        "manifest_hash": "sha256:" + hashlib.sha256(
                            second_publication.manifest_path.read_bytes()
                        ).hexdigest(),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode()
            swapped = False

            def swap_current(opened):
                nonlocal swapped
                if swapped:
                    return
                temporary = root / ".next-current"
                temporary.write_bytes(second_pointer)
                temporary.replace(root / "current")
                swapped = True

            with patch.object(
                training_data_module, "_training_snapshot_hook",
                side_effect=swap_current,
                create=True,
            ):
                snapshot = training_data_module.read_training_generation_snapshot(
                    root / "current"
                )

            self.assertEqual(
                snapshot.generation_id,
                first_publication.manifest_path.parent.name,
            )
            self.assertEqual(snapshot.dataset.training_hash, first.training_hash)
            self.assertNotEqual(snapshot.dataset.training_hash, second.training_hash)

    def test_training_reader_preflights_footer_bounds_before_arrow_decode(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            write_training_dataset(dataset, root, builder_commit="1" * 40)
            cases = (
                ("row-group uncompressed", "MAX_PARQUET_ROW_GROUP_UNCOMPRESSED_BYTES", 1, "row-group"),
                ("column values", "MAX_PARQUET_COLUMN_VALUES", 0, "column.*values"),
                ("many row groups", "MAX_PARQUET_ROW_GROUPS", 0, "row-group|file_row_groups"),
            )
            for label, limit, value, message in cases:
                with self.subTest(label=label), patch.object(training_data_module, limit, value), patch.object(
                    training_data_module.pq.ParquetFile, "iter_batches",
                    side_effect=AssertionError("decoder must not run before footer preflight"),
                ) as decoder:
                    with self.assertRaisesRegex(TrainingDataError, message):
                        read_training_dataset(root)
                    decoder.assert_not_called()

    def test_cli_deep_validation_is_constrained_and_rejects_corrupt_parquet(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            publication = write_training_dataset(dataset, root, builder_commit="1" * 40)
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli_main(["validate-training-data", str(root)])
            self.assertEqual(code, 0)
            self.assertIn(dataset.training_hash, stdout.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())

            target = publication.manifest_path.parent / "starter-appearance-v3.parquet"
            target.write_bytes(target.read_bytes()[:128])
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli_main(["validate-training-data", str(root)])
            self.assertNotEqual(code, 0)
            self.assertIn("error:", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())

    def test_reproducible_dependencies_pin_the_exact_parquet_runtime(self):
        requirements = (Path(__file__).parents[2] / "requirements.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn("pyarrow==25.0.0", requirements)
        self.assertNotIn("pyarrow", requirements)

    def test_same_content_concurrent_writers_share_one_committed_generation(self):
        dataset = build_training_rows(load_normalized_history(FIXTURE), regular_season_only=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "training"
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = tuple(pool.map(
                    lambda _: write_training_dataset(dataset, root, builder_commit="1" * 40),
                    range(2),
                ))
            self.assertEqual(results[0], results[1])
            self.assertEqual(len(tuple((root / "generations").glob("g-*"))), 1)
            self.assertEqual(read_training_dataset(root).training_hash, dataset.training_hash)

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
