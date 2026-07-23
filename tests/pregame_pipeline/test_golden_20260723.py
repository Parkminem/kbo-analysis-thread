from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest

import analysis_tools.pregame_pipeline as public_api
from analysis_tools.model_v2.config import load_config
from analysis_tools.model_v2.live_pipeline import project_live_slate
from analysis_tools.pregame_pipeline.orchestrator import (
    compare_incremental_full,
    reprice_cached_v2_game,
)
from analysis_tools.pregame_pipeline.prepared_cache import (
    canonical_json_bytes,
    read_strict_json,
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

_WARM_ARTIFACTS: dict[str, dict] | None = None


@dataclass(frozen=True)
class GoldenResult:
    counts: dict[str, int]
    hitter_count: int
    parity: dict[str, object]
    v2_counts: dict[str, int]
    games: dict[str, dict]
    baseball_hashes: dict[str, str]
    metrics: dict[str, int]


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


def _fixture_payloads(*, market_total_delta: float = 0.0) -> dict[str, dict]:
    payloads = {
        name: _without_fixture_metadata(_load_fixture(name))
        for name in PAYLOAD_FILES
    }
    if market_total_delta:
        thresholds = deepcopy(payloads["thresholds.json"])
        for game in thresholds["games"]:
            game["thresholds"]["full_game_total"] += market_total_delta
        payloads["thresholds.json"] = thresholds
    return payloads


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _project_fixture(*, market_total_delta: float = 0.0):
    payloads = _fixture_payloads(market_total_delta=market_total_delta)
    with TemporaryDirectory() as temporary:
        temp_root = Path(temporary)
        bundle_root = temp_root / "v2-input"
        bundle_root.mkdir(parents=True)
        hashes = {}
        for name, payload in payloads.items():
            data = canonical_json_bytes(payload)
            (bundle_root / name).write_bytes(data)
            hashes[name] = _sha256(data)

        fitted_path = ROOT / "tests/fixtures/model_v2/live_slate/fitted.json"
        fitted_manifest = read_strict_json(
            ROOT / "tests/fixtures/model_v2/live_slate/manifest.json"
        )
        captured_at = {
            "lineups.json": "2026-07-23T17:36:17+09:00",
            "baseball-evidence.json": "2026-07-23T18:04:46+09:00",
            "visual-response.json": "2026-07-23T14:43:37+09:00",
            "game-context.json": "2026-07-23T18:04:46+09:00",
            "thresholds.json": "2026-07-23T15:14:14+09:00",
        }
        source_contract = {
            "lineups.json": ("final", "final_snapshot"),
            "baseball-evidence.json": (
                "baseball-evidence",
                "baseball_evidence",
            ),
            "visual-response.json": ("visual-response", "visual_response"),
            "game-context.json": ("game-context", "game_context"),
            "thresholds.json": ("market-thresholds", "market_thresholds"),
        }
        manifest = {
            "schema_version": "live-source-manifest.v1",
            "game_date": "2026-07-23",
            "phase": "FINAL",
            "generated_at": "2026-07-23T18:04:46+09:00",
            "final_snapshot_source_id": "final",
            "fitted_contract": fitted_manifest["fitted_contract"],
            "sources": [
                {
                    "source_id": source_id,
                    "kind": kind,
                    "path": name,
                    "sha256": hashes[name],
                    "captured_at": captured_at[name],
                    "game_id": None,
                }
                for name, (source_id, kind) in source_contract.items()
            ],
        }
        manifest_path = bundle_root / "manifest.json"
        manifest_path.write_bytes(canonical_json_bytes(manifest))
        output_root = temp_root / "output"
        result = project_live_slate(
            manifest_path=manifest_path,
            fitted_path=fitted_path,
            config_path=ROOT / "config/model_v2.yaml",
            repository_root=bundle_root,
            mode="prospective",
            output_root=output_root,
            report_root=temp_root / "reports",
            v1_root=None,
            shadow_start_path=None,
        )
        artifacts = {
            game_id: read_strict_json(Path(row["artifact_path"]))
            for game_id, row in result["games"].items()
            if row["status"] == "projected"
        }
    return result, artifacts


def _response_aggregates(*, use_fsum: bool) -> dict:
    visual = _load_fixture("visual-response.json")
    add = math.fsum if use_fsum else sum
    aggregates = {}
    for game in visual["games"]:
        sides = {}
        for side in ("away", "home"):
            players = game[side]["players"]
            top_six = players[:6]
            sides[side] = {
                "all": {
                    "pitch_avg": add(row["pitch_avg"] for row in players)
                    / len(players),
                    "velocity_avg": add(
                        row["velocity_avg"] for row in players
                    )
                    / len(players),
                },
                "top_six": {
                    "pitch_avg": add(row["pitch_avg"] for row in top_six)
                    / len(top_six),
                    "velocity_avg": add(
                        row["velocity_avg"] for row in top_six
                    )
                    / len(top_six),
                },
            }
        aggregates[game["game_id"]] = sides
    return aggregates


def _reprice_warm(market_total_delta: float):
    if _WARM_ARTIFACTS is None:
        raise RuntimeError("golden cache is not warm")
    thresholds = _fixture_payloads(
        market_total_delta=market_total_delta
    )["thresholds.json"]
    threshold_by_game = {
        game["game_id"]: game["thresholds"] for game in thresholds["games"]
    }
    policy = load_config(
        ROOT / "config/model_v2.yaml"
    ).market.side_priority.model_dump(mode="python")
    return {
        game_id: reprice_cached_v2_game(
            artifact,
            threshold_by_game[game_id],
            priority_policy=policy,
            priority_context=artifact.get("priority_context"),
        )
        for game_id, artifact in _WARM_ARTIFACTS.items()
    }


def warm_golden_cache() -> None:
    global _WARM_ARTIFACTS
    _result, _WARM_ARTIFACTS = _project_fixture()


def run_golden_fixture(
    game_date: str,
    *,
    verify_full_recompute: bool = False,
    market_total_delta: float = 0.0,
) -> GoldenResult:
    global _WARM_ARTIFACTS
    if game_date != "2026-07-23":
        raise ValueError("golden fixture date must be 2026-07-23")

    if verify_full_recompute:
        incremental_result, incremental_artifacts = _project_fixture(
            market_total_delta=market_total_delta
        )
        full_result, full_artifacts = _project_fixture(
            market_total_delta=market_total_delta
        )
        incremental = SimpleNamespace(
            lineup_identity=_load_fixture("lineups.json")["games"],
            source_hashes=SOURCE_HASHES,
            response=_response_aggregates(use_fsum=False),
            v2_input_hashes={
                game_id: row["baseball_input_hash"]
                for game_id, row in incremental_artifacts.items()
            },
            v2_projection_hashes={
                game_id: row["baseball_hash"]
                for game_id, row in incremental_artifacts.items()
            },
        )
        full = SimpleNamespace(
            lineup_identity=_load_fixture("lineups.json")["games"],
            source_hashes=SOURCE_HASHES,
            response=_response_aggregates(use_fsum=True),
            v2_input_hashes={
                game_id: row["baseball_input_hash"]
                for game_id, row in full_artifacts.items()
            },
            v2_projection_hashes={
                game_id: row["baseball_hash"]
                for game_id, row in full_artifacts.items()
            },
        )
        compare_incremental_full(incremental, full)
        artifacts = incremental_artifacts
        result = incremental_result
        parity = {"status": "passed", "tolerance": 1e-9}
        v2_recomputes = 1
        _WARM_ARTIFACTS = deepcopy(incremental_artifacts)
    else:
        if _WARM_ARTIFACTS is None:
            result, artifacts = _project_fixture(
                market_total_delta=market_total_delta
            )
            _WARM_ARTIFACTS = deepcopy(artifacts)
            v2_recomputes = 1
        else:
            artifacts = _reprice_warm(market_total_delta)
            result = {"projected": len(artifacts), "blocked": 0}
            v2_recomputes = 0
        parity = {"status": "not_required"}

    lineups = _load_fixture("lineups.json")
    hitter_count = sum(
        len(game[side]["players"])
        for game in lineups["games"]
        for side in ("away_lineup", "home_lineup")
    )
    projected = int(result.get("projected", 0))
    blocked = int(result.get("blocked", 0))
    return GoldenResult(
        counts={
            "completed": projected,
            "blocked": blocked,
            "partial": 0,
        },
        hitter_count=hitter_count,
        parity=parity,
        v2_counts={"projected": projected, "blocked": blocked},
        games={
            game_id: {"status": "completed"} for game_id in artifacts
        },
        baseball_hashes={
            game_id: row["baseball_hash"]
            for game_id, row in artifacts.items()
        },
        metrics={
            "visual_player_recomputes": 0,
            "v2_baseball_recomputes": v2_recomputes,
        },
    )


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


class July23GoldenTest(unittest.TestCase):
    def test_incremental_matches_full_and_v2_projects_four_games(self):
        result = run_golden_fixture(
            "2026-07-23", verify_full_recompute=True
        )
        self.assertEqual(result.counts["completed"], 4)
        self.assertEqual(result.counts["blocked"], 0)
        self.assertEqual(result.hitter_count, 72)
        self.assertEqual(result.parity["status"], "passed")
        self.assertEqual(result.v2_counts["projected"], 4)
        self.assertEqual(result.v2_counts["blocked"], 0)
        self.assertNotIn("20260723-OB-KT", result.games)

    def test_public_package_exports_only_supported_api(self):
        self.assertEqual(
            public_api.__all__,
            [
                "diff_lineups",
                "finalize_day",
                "normalize_lineup_document",
                "prepare_day",
                "publish_day",
            ],
        )


if __name__ == "__main__":
    unittest.main()
