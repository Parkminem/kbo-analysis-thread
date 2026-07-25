from datetime import datetime
import json
from pathlib import Path
import unittest

from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.pregame_pipeline.publisher import verify_checksums
from tests.pregame_operations.july24_fixture import (
    EXPECTED_FINAL_TREE,
    July24Fixture,
    load_fixture_manifest,
    load_source_values,
)

EXPECTED_OPERATIONAL_VALUE_HASHES = {
    "starters": (
        "sha256:a428d95412700ada2f806ff1b0a6984393ed338ff27ab55e3c00b85d45594cd7"
    ),
    "bullpens": (
        "sha256:fa707b34428047ad786e02af30fb3ff16b41f4685a3ed400f7d99101069dc669"
    ),
    "cycles": (
        "sha256:e14e920a1be37bdcaf5dbad4af43156a0e0f9bd3f4e0df3d18b15a4c51038164"
    ),
    "markets": (
        "sha256:33706fd11d20b316d8ff66a17a581fd900c3d79a0bdf8a6e8cccfd4cf6bf5cb8"
    ),
    "contexts": (
        "sha256:b79ee50816486063fbf588209812589a3289bfbe4d40691f1c732a248eac026a"
    ),
}


def _rate_values(row):
    return [
        row["traffic"]["rate"],
        row["traffic"]["opportunities"],
        row["damage"]["rate"],
        row["damage"]["opportunities"],
    ]


def _generated_operational_values(descriptor):
    baseball_sides = [
        game[side]
        for game in descriptor["baseball_evidence"]["games"]
        for side in ("away", "home")
    ]
    starters = []
    bullpens = []
    cycles = []
    for side in baseball_sides:
        starter = side["starter"]["profile"]
        starters.append(
            [
                starter["team_id"],
                starter["handedness"],
                starter["role"],
                starter["appearances"],
                starter["outs"],
                starter["batters_faced"],
                starter["hits"],
                starter["walks_hbp"],
                starter["home_runs"],
                starter["strikeouts"],
                starter["runs"],
                starter["pitch_mix_opportunities"],
                starter["source_as_of"],
                [
                    [row["pitch_type"], row["usage"]]
                    for row in starter["full_pitch_mix"]
                ],
                [
                    [
                        row["pitch_type"],
                        row["usage"],
                        row["velocity_kph"],
                    ]
                    for row in starter["top3_velocity_mix"]
                ],
            ]
        )
        bullpen = side["bullpen"]
        bullpens.append(
            [
                bullpen["team_id"],
                bullpen["effective_date"],
                bullpen["roster_size"],
                bullpen["season_profile_coverage"],
                [
                    [
                        reliever["role_tier"],
                        reliever["source_tier"],
                        reliever["component_quality"],
                        reliever["appearances"],
                        reliever["high_leverage_appearances"],
                        reliever["save_opportunities"],
                        reliever["season_era"],
                        reliever["season_source_date"],
                        [
                            [
                                appearance["days_ago"],
                                appearance["pitches"],
                                appearance["runs"],
                            ]
                            for appearance in reliever[
                                "recent_appearances"
                            ]
                        ],
                    ]
                    for reliever in bullpen["relievers"]
                ],
            ]
        )
        cycle = side["batting_cycle"]
        cycles.append(
            [
                cycle["team_id"],
                cycle["source_as_of"],
                *_rate_values(cycle["overall"]["season"]),
                *_rate_values(cycle["overall"]["windows"]["30day"]),
                *_rate_values(cycle["overall"]["windows"]["7day"]),
                *_rate_values(cycle["overall"]["windows"]["3day"]),
                *_rate_values(cycle["opposing_hand"]["season"]),
                *_rate_values(
                    cycle["opposing_hand"]["windows"]["30day"]
                ),
                *_rate_values(
                    cycle["opposing_hand"]["windows"]["7day"]
                ),
            ]
        )

    markets = []
    for game in descriptor["market_thresholds"]["games"]:
        thresholds = game["thresholds"]
        provenance = game["provenance"]
        favorite_side = (
            "away"
            if thresholds["side"]["team_id"] == game["away_team_id"]
            else "home"
        )
        markets.append(
            [
                game["game_id"],
                thresholds["full_game_total"],
                thresholds["first_five_total"],
                favorite_side,
                thresholds["full_game_handicap"]["line"],
                provenance["fetched_at"],
                provenance["sources"]["betman"]["fetched_at"],
                provenance["sources"]["oddsportal"]["fetched_at"],
            ]
        )

    contexts = []
    for game in descriptor["game_context"]["games"]:
        context = game["context"]
        park = context["park_factor"]
        contexts.append(
            [
                game["game_id"],
                context["roof_state"],
                context["first_pitch"],
                park["version"],
                park["effective_at"],
                park["traffic_multiplier"],
                park["xbh_multiplier"],
                park["hr_multiplier"],
                context["source_timestamps"]["park_factor"],
                context["source_hashes"],
            ]
        )
    return {
        "starters": starters,
        "bullpens": bullpens,
        "cycles": cycles,
        "markets": markets,
        "contexts": contexts,
    }


class July24FixtureContractTest(unittest.TestCase):
    def test_manifest_has_exact_sanitized_source_counts_and_hashes(self):
        manifest = load_fixture_manifest()
        with July24Fixture.from_manifest(manifest) as fixture:
            self.assertEqual(len(manifest["game_ids"]), 5)
            self.assertEqual(len(fixture.final_player_ids), 90)
            self.assertEqual(len(set(fixture.final_player_ids)), 90)
            self.assertEqual(len(fixture.raw_ready_player_ids), 83)
            self.assertEqual(
                len(manifest["visual"]["approved_exclusions"]), 7
            )
            self.assertEqual(len(manifest["starter_ids"]), 10)
            self.assertEqual(len(manifest["market_game_ids"]), 5)
            self.assertEqual(len(manifest["bullpen_team_ids"]), 10)
            self.assertEqual(len(manifest["cycle_team_ids"]), 10)
            self.assertEqual(
                fixture.frozen_hashes,
                manifest["expected_frozen_hashes"],
            )
            artifacts = manifest["source_snapshot"]["artifacts"]
            artifact_hashes = {
                row["source_id"]: row["sha256"] for row in artifacts
            }
            self.assertEqual(
                set(artifact_hashes),
                {
                    "baseball_evidence_frozen_source",
                    "bullpen_pregame_cache",
                    "confirmed_lineups_frozen_source",
                    "confirmed_visual_delta_cache",
                    "expected_lineups_cache",
                    "expected_visual_response_cache",
                    "final_snapshot",
                    "final_visual_response",
                    "game_context_frozen_source",
                    "market_cache",
                    "market_frozen_source",
                    "publication_build",
                },
            )
            self.assertTrue(
                all(
                    value.startswith("sha256:")
                    and len(value) == len("sha256:") + 64
                    and value != "sha256:" + "a" * 64
                    for value in artifact_hashes.values()
                )
            )
            self.assertEqual(
                artifact_hashes["market_cache"],
                artifact_hashes["market_frozen_source"],
            )
            self.assertTrue(
                all(
                    "/" not in row["artifact_name"]
                    and "\\" not in row["artifact_name"]
                    for row in artifacts
                )
            )
            self.assertEqual(
                manifest["source_snapshot"]["visual_profile_derivation"],
                {
                    "source_id": "final_visual_response",
                    "mapping": (
                        "document_order_to_sorted_sanitized_"
                        "raw_ready_player_ids"
                    ),
                    "fields": [
                        "pitch_avg",
                        "pitch_opportunities",
                        "velocity_avg",
                        "velocity_opportunities",
                    ],
                },
            )
            visual_vectors = [
                tuple(vector)
                for vectors in manifest["source_snapshot"][
                    "visual_profile_vectors"
                ].values()
                for vector in vectors
            ]
            self.assertEqual(len(visual_vectors), 83)
            self.assertEqual(
                {vector[0] for vector in visual_vectors},
                set(fixture.raw_ready_player_ids),
            )
            self.assertGreater(
                len({tuple(vector[1:]) for vector in visual_vectors}),
                70,
            )
            self.assertFalse(fixture.forbidden_fixture_keys)
            self.assertFalse(fixture.contains_mutable_cache_paths)
            self.assertFalse(fixture.contains_postgame_outcomes)

    def test_operational_values_are_source_backed_and_immutable(self):
        manifest = load_fixture_manifest()
        source_values = load_source_values()
        artifacts = {
            row["source_id"]: row["sha256"]
            for row in manifest["source_snapshot"]["artifacts"]
        }

        self.assertEqual(
            source_values["schema_version"],
            "pregame-operation-source-values.v1",
        )
        self.assertEqual(source_values["game_date"], "2026-07-24")
        self.assertEqual(
            set(source_values["lanes"]),
            set(EXPECTED_OPERATIONAL_VALUE_HASHES),
        )
        for lane_name, expected_hash in (
            EXPECTED_OPERATIONAL_VALUE_HASHES.items()
        ):
            lane = source_values["lanes"][lane_name]
            self.assertEqual(
                lane["source_sha256"],
                artifacts[lane["source_id"]],
            )
            self.assertEqual(lane["values_sha256"], expected_hash)
            self.assertEqual(
                canonical_json_hash(lane["values"]),
                expected_hash,
            )

        with July24Fixture.from_manifest(manifest) as fixture:
            baseball_games = fixture.descriptor["baseball_evidence"]["games"]
            baseball_sides = [
                game[side]
                for game in baseball_games
                for side in ("away", "home")
            ]
            market_games = fixture.descriptor["market_thresholds"]["games"]
            context_games = fixture.descriptor["game_context"]["games"]
            generated_values = _generated_operational_values(
                fixture.descriptor
            )
            self.assertEqual(
                {
                    lane_name: canonical_json_hash(values)
                    for lane_name, values in generated_values.items()
                },
                EXPECTED_OPERATIONAL_VALUE_HASHES,
            )

            self.assertEqual(
                [
                    side["starter"]["profile"]["appearances"]
                    for side in baseball_sides
                ],
                [5, 17, 18, 29, 17, 6, 1, 17, 14, 19],
            )
            self.assertEqual(
                [
                    side["bullpen"]["roster_size"]
                    for side in baseball_sides
                ],
                [7, 8, 7, 9, 4, 8, 8, 5, 9, 10],
            )
            self.assertEqual(
                [
                    side["batting_cycle"]["overall"]["season"][
                        "traffic"
                    ]["rate"]
                    for side in baseball_sides
                ],
                [
                    0.364,
                    0.322,
                    0.355,
                    0.354,
                    0.358,
                    0.339,
                    0.371,
                    0.344,
                    0.317,
                    0.344,
                ],
            )
            self.assertEqual(
                [
                    (
                        game["thresholds"]["full_game_total"],
                        game["thresholds"]["first_five_total"],
                        (
                            "away"
                            if game["thresholds"]["side"]["team_id"]
                            == game["away_team_id"]
                            else "home"
                        ),
                    )
                    for game in market_games
                ],
                [
                    (9.5, 5.5, "away"),
                    (10.5, 5.5, "away"),
                    (9.5, 5.5, "away"),
                    (8.5, 4.5, "away"),
                    (8.5, 4.5, "home"),
                ],
            )
            self.assertEqual(
                [
                    game["context"]["park_factor"][
                        "traffic_multiplier"
                    ]
                    for game in context_games
                ],
                [
                    1.0544886348460163,
                    0.9989315953951762,
                    0.9773498223777345,
                    0.9913479385586719,
                    1.0121798124949921,
                ],
            )


class July24GoldenTest(unittest.TestCase):
    def test_v1_timestamp_follows_sources_and_analysis(self):
        with July24Fixture.create() as fixture:
            prepared = fixture.run_until_awaiting_v1()
            v1_path = fixture._write_v1_slate(
                prepared,
                name="temporal-v1-slate.json",
            )
            v1_slate = json.loads(v1_path.read_text(encoding="utf-8"))
            pipeline_run = json.loads(
                (
                    Path(prepared.staging_root) / "pipeline-run.json"
                ).read_text(encoding="utf-8")
            )

            source_times = [
                datetime.fromisoformat(lane["observed_at"])
                for lane in fixture.source_values["lanes"].values()
            ]
            source_times.extend(
                datetime.fromisoformat(profile["observed_at"])
                for profile in fixture.raw_profiles.values()
            )
            source_times.append(
                datetime.fromisoformat(
                    fixture.final_document["captured_at"]
                )
            )
            analysis_at = datetime.fromisoformat(
                pipeline_run["generated_at"]
            )
            v1_generated_at = datetime.fromisoformat(
                v1_slate["generated_at"]
            )
            first_pitch = min(
                datetime.fromisoformat(game["scheduled_first_pitch"])
                for game in fixture.final_document["games"]
            )

            self.assertTrue(
                all(
                    value.utcoffset() is not None
                    for value in (
                        *source_times,
                        analysis_at,
                        v1_generated_at,
                        first_pitch,
                    )
                )
            )
            self.assertLessEqual(max(source_times), analysis_at)
            self.assertLessEqual(analysis_at, v1_generated_at)
            self.assertLess(v1_generated_at, first_pitch)

    def test_confirmed_operation_publishes_all_five_games(self):
        with July24Fixture.create() as fixture:
            result = fixture.run_confirmed_operation()
            resumed = fixture.resume_completed_operation()

            self.assertEqual(
                result.counts,
                {"completed": 5, "partial": 0, "blocked": 0},
            )
            self.assertEqual(
                result.v2_counts,
                {"projected": 5, "blocked": 0, "market_partial": 0},
            )
            self.assertEqual(result.parity["status"], "passed")
            self.assertTrue(verify_checksums(result.published_root))
            review = (
                Path(result.published_root) / "final-review.md"
            ).read_text(encoding="utf-8")
            self.assertIn("# KBO 확정 라인업 정밀분석", review)
            checksum_rows = (
                Path(result.published_root) / "SHA256SUMS"
            ).read_text(encoding="ascii")
            self.assertIn("  final-review.md\n", checksum_rows)
            self.assertEqual(
                resumed.metrics["v2_recomputes_after_resume"],
                0,
            )
            self.assertEqual(resumed.external_fetch_count, 0)
            self.assertEqual(resumed.v2_compute_count, 0)
            tree = {
                path.relative_to(result.published_root).as_posix()
                for path in Path(result.published_root).rglob("*")
                if path.is_file()
            }
            self.assertEqual(tree, EXPECTED_FINAL_TREE)


if __name__ == "__main__":
    unittest.main()
