from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import analysis_tools.pregame_pipeline as public_api
from analysis_tools.pregame_pipeline import orchestrator as orchestrator_module
from analysis_tools.pregame_pipeline.orchestrator import (
    PipelineOptions,
    finalize_day,
    prepare_day,
)
from analysis_tools.pregame_pipeline.prepared_cache import (
    PreparedCache,
    atomic_replace,
    canonical_json_bytes,
    read_strict_json,
)
from analysis_tools.pregame_pipeline.response import compute_player_response
from tests.pregame_pipeline.test_real_local_integration import (
    NoRefresh,
    RealLocalJuly23IntegrationTest,
)


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = Path(__file__).with_name("fixtures") / "2026-07-23"
GAME_IDS = (
    "20260723-HH-KIA",
    "20260723-NC-LG",
    "20260723-SS-WO",
    "20260723-SSG-LT",
)
SOURCE_HASHES = {
    "confirmed_lineups": (
        "sha256:872515ed13145f5e0ef696b7a3617a94e6f375e57359e20491bf86faa9d4059c"
    ),
    "market_lines": (
        "sha256:ff17eecded9eaf8cb695ef6201419d0491851a575345e4c3340df5fe1010a6be"
    ),
    "visual_policy": (
        "sha256:44bca0335ac121aa902846cb7df5a95d6617b3c7ae05b6b386a4bfe2f4b6ecae"
    ),
    "v2_baseball_evidence": (
        "sha256:af63c0b3fcba00ddbcc210a601ed1ed0e8c5ca8664c0003be22f68585aab1e4c"
    ),
    "v2_visual_response": (
        "sha256:5592d990712311c9dc17e80be939101ccc8fdb10efa5e0a9b6ec53177f6bdfb6"
    ),
    "v2_game_context": (
        "sha256:26ef352b147f51e505b576d076e1a86609126ceebf154bce76c63e45a06af7c0"
    ),
    "v2_thresholds": (
        "sha256:5e6e5aa4eb1096fe392a7a27997ee53e8800ab2b3700c9fe5767410a75c49bad"
    ),
}
PAYLOAD_FILES = (
    "lineups.json",
    "baseball-evidence.json",
    "visual-response.json",
    "game-context.json",
    "thresholds.json",
)
FORBIDDEN_FIXTURE_KEYS = {
    "authorization",
    "cookie",
    "cookies",
    "html",
    "raw_page",
    "session",
    "session_id",
    "token",
}
RAW_SOURCE_HASHES = {
    (
        "cache/visualbaseball/2026-07-09/confirmed/raw/"
        "batter_savant_local_confirmed.json"
    ): "sha256:322ede2d8007c71d710727851fff0466a1723630c9dc445226f4b405944fead4",
    (
        "cache/visualbaseball/2026-07-18/prelineup/raw/"
        "visual_api_raw.json"
    ): "sha256:2b3ff8c2cc9728f0c2c9a0df9f8fde9b1197136e2788decc3d605bc2faf069b0",
    (
        "cache/visualbaseball/2026-07-21/prelineup/raw/"
        "expected_lineup_batter_addendum.json"
    ): "sha256:2980fb653186efc331a4302b432d9e79a6225c9ea91beb4c8790a8511e93424a",
    (
        "cache/visualbaseball/2026-07-22/confirmed/raw/"
        "confirmed_addendum.json"
    ): "sha256:72c7127e2373423e2e295190c03f2a2fac3725dc7f286ccb761e040b3c550dee",
    (
        "cache/visualbaseball/2026-07-23/prelineup/"
        "expected_response.json"
    ): "sha256:3f200191d39689aa47168ab092390ff58cba626d2a561ce8a771ea7c839f5764",
}

_GOLDEN_TEMPORARY: TemporaryDirectory | None = None
_GOLDEN_OPTIONS: PipelineOptions | None = None
_GOLDEN_FINAL_PATH: Path | None = None


def _load_fixture(name: str) -> dict:
    return read_strict_json(FIXTURE_ROOT / name, label=f"golden {name}")


def _without_fixture_metadata(value):
    if isinstance(value, dict):
        return {
            key: _without_fixture_metadata(item)
            for key, item in value.items()
            if not key.startswith("_fixture_")
        }
    if isinstance(value, list):
        return [_without_fixture_metadata(item) for item in value]
    return value


def _reset_golden_repository():
    global _GOLDEN_TEMPORARY, _GOLDEN_OPTIONS, _GOLDEN_FINAL_PATH
    if _GOLDEN_TEMPORARY is not None:
        _GOLDEN_TEMPORARY.cleanup()
    _GOLDEN_TEMPORARY = TemporaryDirectory()
    repository_root = Path(_GOLDEN_TEMPORARY.name)
    writer = RealLocalJuly23IntegrationTest()
    expected_path, final_path = writer._write_lineups(repository_root)
    writer._write_frozen_sources(repository_root)
    writer._write_raw_response_evidence(repository_root)
    writer._write_response_envelopes(repository_root)
    writer._write_exact_bullpen_usage(repository_root)
    _GOLDEN_OPTIONS = PipelineOptions(
        repository_root=repository_root,
        game_date=date(2026, 7, 23),
        lineup_path=None,
        expected_lineup_path=expected_path,
        v1_root=None,
        fitted_path=(
            ROOT / "tests/fixtures/model_v2/live_slate/fitted.json"
        ),
        config_path=ROOT / "config/model_v2.yaml",
        verify_full_recompute=False,
        targeted_refresher=NoRefresh(),
        clock=lambda: datetime.fromisoformat(
            "2026-07-23T17:15:00+09:00"
        ),
    )
    _GOLDEN_FINAL_PATH = final_path
    prepare_day(_GOLDEN_OPTIONS)


def _set_market_delta(delta):
    if _GOLDEN_OPTIONS is None:
        raise RuntimeError("golden repository is unavailable")
    cache = PreparedCache(
        _GOLDEN_OPTIONS.repository_root / "cache" / "pregame"
    )
    market = cache.read(date(2026, 7, 23), "market").payload
    baseline = {
        row["game_id"]: row["thresholds"]
        for row in _without_fixture_metadata(
            _load_fixture("thresholds.json")
        )["games"]
    }
    market["games"] = baseline
    for thresholds in market["games"].values():
        thresholds["full_game_total"] += delta
    cache.write(date(2026, 7, 23), "market", market)


def _disable_forced_parity_gate():
    if _GOLDEN_OPTIONS is None:
        raise RuntimeError("golden repository is unavailable")
    path = (
        _GOLDEN_OPTIONS.repository_root
        / "cache"
        / "pregame"
        / "shared"
        / "parity-state.json"
    )
    atomic_replace(
        path,
        canonical_json_bytes(
            {
                "schema_version": "pregame-parity-state.v1",
                "passed_final_dates": [
                    f"2026-07-{day:02d}" for day in range(1, 6)
                ],
            }
        ),
    )


def warm_golden_cache() -> None:
    _reset_golden_repository()
    run_golden_fixture("2026-07-23", verify_full_recompute=True)
    _disable_forced_parity_gate()


def run_golden_fixture(
    game_date: str,
    *,
    verify_full_recompute: bool = False,
    market_total_delta: float = 0.0,
):
    if game_date != "2026-07-23":
        raise ValueError("golden fixture date must be 2026-07-23")
    if verify_full_recompute or _GOLDEN_OPTIONS is None:
        _reset_golden_repository()
    if _GOLDEN_OPTIONS is None or _GOLDEN_FINAL_PATH is None:
        raise RuntimeError("golden repository is unavailable")
    _set_market_delta(market_total_delta)
    result = finalize_day(
        replace(
            _GOLDEN_OPTIONS,
            lineup_path=_GOLDEN_FINAL_PATH,
            verify_full_recompute=verify_full_recompute,
        )
    )
    if result.parity["status"] == "passed":
        _disable_forced_parity_gate()
    return result


def _fixture_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key.casefold()
            yield from _fixture_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _fixture_keys(item)


class July23FixtureContractTest(unittest.TestCase):
    def test_fixture_is_bounded_and_preserves_original_provenance(self):
        manifest = _load_fixture("fixture-manifest.json")
        self.assertEqual(manifest["schema_version"], "pregame-golden-fixture.v1")
        self.assertEqual(manifest["game_date"], "2026-07-23")
        self.assertEqual(tuple(manifest["expected_game_ids"]), GAME_IDS)
        self.assertEqual(manifest["expected_hitter_count"], 72)
        self.assertEqual(manifest["source_hashes"], SOURCE_HASHES)
        self.assertEqual(
            manifest["raw_response_fixture"],
            {
                "approved_exclusion_count": 10,
                "batter_row_count": 62,
                "file": "raw-response.json",
                "source_files": RAW_SOURCE_HASHES,
                "starter_mix_count": 8,
            },
        )
        self.assertEqual(
            manifest["excluded_games"],
            [
                {
                    "game_id": "20260723-OB-KT",
                    "reason": "officially_cancelled_before_final_snapshot",
                }
            ],
        )

        expected = set(GAME_IDS)
        first_pitches = {
            game["game_id"]: datetime.fromisoformat(
                game["scheduled_first_pitch"]
            )
            for game in _load_fixture("lineups.json")["games"]
        }
        for name in PAYLOAD_FILES:
            payload = _load_fixture(name)
            self.assertEqual(
                {game["game_id"] for game in payload["games"]},
                expected,
                name,
            )
            for game in payload["games"]:
                self.assertTrue(game["_fixture_source_hashes"], name)
                self.assertTrue(
                    set(game["_fixture_source_hashes"])
                    <= set(SOURCE_HASHES.values()),
                    name,
                )
                self.assertLess(
                    datetime.fromisoformat(game["_fixture_captured_at"]),
                    first_pitches[game["game_id"]],
                    name,
                )
            self.assertFalse(
                FORBIDDEN_FIXTURE_KEYS & set(_fixture_keys(payload)),
                name,
            )
            self.assertNotIn(
                "20260723-OB-KT",
                json.dumps(payload, ensure_ascii=False),
                name,
            )

        lineups = _load_fixture("lineups.json")
        hitter_ids = [
            player["player_id"]
            for game in lineups["games"]
            for side in ("away_lineup", "home_lineup")
            for player in game[side]["players"]
        ]
        self.assertEqual(len(hitter_ids), 72)
        self.assertEqual(len(set(hitter_ids)), 72)
        baseball = _load_fixture("baseball-evidence.json")
        baseball_hitter_ids = {
            player["player_id"]
            for game in baseball["games"]
            for side in ("away", "home")
            for player in game[side]["hitters"]["players"]
        }
        visual = _load_fixture("visual-response.json")
        visual_hitter_ids = {
            player["player_id"]
            for game in visual["games"]
            for side in ("away", "home")
            for player in game[side]["players"]
        }
        self.assertEqual(baseball_hitter_ids, set(hitter_ids))
        self.assertTrue(visual_hitter_ids <= set(hitter_ids))

    def test_forkball_and_sweeper_are_retained(self):
        baseball = _load_fixture("baseball-evidence.json")
        pitch_types = {
            pitch["pitch_type"]
            for game in baseball["games"]
            for side in ("away", "home")
            for pitch in game[side]["starter"]["profile"]["pitch_mix"]
        }
        self.assertTrue({"forkball", "sweeper"} <= pitch_types)

    def test_raw_response_fixture_recomputes_all_sixty_two_rows(self):
        raw = _load_fixture("raw-response.json")
        visual = _load_fixture("visual-response.json")
        lineups = {
            game["game_id"]: game
            for game in _load_fixture("lineups.json")["games"]
        }
        self.assertEqual(
            raw["schema_version"], "raw-response-evidence.v1"
        )
        self.assertEqual(raw["game_date"], "2026-07-23")
        self.assertEqual(
            {
                row["path"]: row["sha256"]
                for row in raw["source_files"]
            },
            RAW_SOURCE_HASHES,
        )
        self.assertEqual(len(raw["batters"]), 62)
        self.assertEqual(len(raw["starters"]), 8)
        self.assertEqual(len(raw["approved_exclusions"]), 10)
        self.assertEqual(
            sum(
                "opportunity_metadata" in batter
                for batter in raw["batters"].values()
            ),
            3,
        )
        expected_ids = {
            player["player_id"]
            for game in visual["games"]
            for side in ("away", "home")
            for player in game[side]["players"]
        }
        self.assertEqual(set(raw["batters"]), expected_ids)
        self.assertFalse(
            FORBIDDEN_FIXTURE_KEYS & set(_fixture_keys(raw))
        )

        recomputed = 0
        for game in visual["games"]:
            lineup = lineups[game["game_id"]]
            for side in ("away", "home"):
                opponent = lineup[
                    "home_starter" if side == "away" else "away_starter"
                ]
                starter = raw["starters"][opponent["player_id"]]
                for frozen in game[side]["players"]:
                    computed = compute_player_response(
                        raw["batters"][frozen["player_id"]],
                        starter,
                    )
                    self.assertLessEqual(
                        abs(computed.pitch_avg - frozen["pitch_avg"]),
                        0.000500001,
                        frozen["player_id"],
                    )
                    self.assertLessEqual(
                        abs(
                            computed.velocity_avg
                            - frozen["velocity_avg"]
                        ),
                        0.000500001,
                        frozen["player_id"],
                    )
                    self.assertEqual(
                        computed.pitch_opportunities,
                        frozen["pitch_opportunities"],
                    )
                    self.assertEqual(
                        computed.velocity_opportunities,
                        frozen["velocity_opportunities"],
                    )
                    recomputed += 1
        self.assertEqual(recomputed, 62)


class July23GoldenTest(unittest.TestCase):
    def test_incremental_matches_full_and_v2_projects_four_games(self):
        result = run_golden_fixture(
            "2026-07-23", verify_full_recompute=True
        )
        self.assertEqual(result.counts["completed"], 4)
        self.assertEqual(result.counts["blocked"], 0)
        self.assertEqual(result.counts["partial"], 0)
        self.assertEqual(result.hitter_count, 72)
        self.assertEqual(result.parity["status"], "passed")
        self.assertEqual(result.v2_counts["projected"], 4)
        self.assertEqual(result.v2_counts["blocked"], 0)
        self.assertEqual(result.v2_counts["market_partial"], 0)
        self.assertEqual(
            result.metrics["parity_response_recomputes"], 62
        )
        self.assertNotIn("20260723-OB-KT", result.games)

    def test_full_parity_fails_when_raw_response_path_raises(self):
        with patch.object(
            orchestrator_module,
            "compute_player_response",
            side_effect=ValueError("raw response sentinel"),
        ) as compute:
            result = run_golden_fixture(
                "2026-07-23", verify_full_recompute=True
            )

        self.assertGreater(compute.call_count, 0)
        self.assertEqual(result.status, "parity_failure")
        self.assertEqual(result.parity["status"], "failed")

    def test_public_package_exports_only_supported_api(self):
        self.assertEqual(
            public_api.__all__,
            [
                "diff_lineups",
                "finalize_day",
                "normalize_lineup_document",
                "normalize_starter_profile",
                "prepare_day",
                "publish_day",
            ],
        )


if __name__ == "__main__":
    unittest.main()
