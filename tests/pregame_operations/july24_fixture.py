"""Deterministic, sanitized July 24 operations fixture support."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from analysis_tools.pregame_operations.cli import (
    _DescriptorOperationFactory,
    _verified_frozen_input_hash,
    main as operations_main,
)
from analysis_tools.pregame_operations.visual import build_visual_manifest
from analysis_tools.pregame_pipeline.prepared_cache import canonical_json_bytes
from tests.model_v2.live_test_support import (
    batting_cycle,
    bullpen_profile,
    fitted_artifact,
    hitter_profiles,
    write_artifact,
)


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = Path(__file__).with_name("fixtures") / "2026-07-24"
MANIFEST_PATH = FIXTURE_ROOT / "fixture-manifest.json"
GAME_DATE = date(2026, 7, 24)
OBSERVED_AT = "2026-07-24T16:00:00+09:00"
CAPTURED_AT = "2026-07-24T17:30:00+09:00"
OPERATION_AT = "2026-07-24T17:40:00+09:00"
FIRST_PITCH = "2026-07-24T18:30:00+09:00"
STATISTICS_THROUGH = "2026-07-23"
FORBIDDEN_FIXTURE_KEYS = frozenset(
    {
        "authorization",
        "cookie",
        "cookies",
        "password",
        "session",
        "session_id",
        "token",
    }
)
POSTGAME_KEYS = frozenset(
    {
        "actual_score",
        "final_score",
        "game_result",
        "outcome",
        "postgame",
        "winner",
    }
)


def _expected_final_tree(game_ids: tuple[str, ...]) -> frozenset[str]:
    fixed = {
        "FINALIZED",
        "PUBLICATION-BUILD.json",
        "SHA256SUMS",
        "derived/analysis-packet.json",
        "derived/analysis-packet.md",
        f"derived/v2-output/{GAME_DATE.isoformat()}/slate.json",
        "final-review.md",
        "final-snapshot.json",
        "pipeline-run.json",
        "sources/runtime/config-snapshot.yaml",
        "sources/runtime/fitted-artifact.json",
        "v2-input/SHA256SUMS",
        "v2-input/baseball-evidence.json",
        "v2-input/final-snapshot.json",
        "v2-input/game-context.json",
        "v2-input/manifest.json",
        "v2-input/thresholds.json",
        "v2-input/visual-response.json",
        "v2-prospective-supplement.md",
    }
    fixed.update(f"sources/v1/{game_id}.json" for game_id in game_ids)
    fixed.update(
        f"derived/v2-output/{GAME_DATE.isoformat()}/{game_id}.json"
        for game_id in game_ids
    )
    return frozenset(fixed)


def load_fixture_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


EXPECTED_FINAL_TREE = _expected_final_tree(
    tuple(load_fixture_manifest()["game_ids"])
)


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _visual_profile_vectors(manifest: dict) -> dict[str, tuple]:
    rows = {
        row[0]: tuple(row[1:])
        for team_rows in manifest["source_snapshot"][
            "visual_profile_vectors"
        ].values()
        for row in team_rows
    }
    if len(rows) != 83:
        raise ValueError("sanitized Visual profile vector count is invalid")
    return rows


def _source_artifact_hash(manifest: dict, source_id: str) -> str:
    matches = [
        row["sha256"]
        for row in manifest["source_snapshot"]["artifacts"]
        if row["source_id"] == source_id
    ]
    if len(matches) != 1:
        raise ValueError(f"fixture source identity is invalid: {source_id}")
    return matches[0]


def _raw_profile(
    player_id: str,
    vectors: dict[str, tuple],
) -> dict:
    source_player_id = player_id.removeprefix("EXPECTED-")
    try:
        (
            pitch_avg,
            pitch_opportunities,
            velocity_avg,
            velocity_opportunities,
        ) = vectors[source_player_id]
    except KeyError as error:
        raise ValueError(
            f"sanitized Visual vector unavailable: {source_player_id}"
        ) from error
    return {
        "player_id": player_id,
        "name": f"Sanitized {player_id}",
        "season": 2026,
        "observed_at": OBSERVED_AT,
        "stuffStats": [
            {
                "stuff": "fastball",
                "total": pitch_opportunities,
                "avg": pitch_avg,
            },
        ],
        "velocityAvg": [
            {"label": "~120", "abs": 0, "avg": velocity_avg},
            {"label": "120~135", "abs": 0, "avg": velocity_avg},
            {
                "label": "135~150",
                "abs": velocity_opportunities,
                "avg": velocity_avg,
            },
            {"label": "150+", "abs": 0, "avg": velocity_avg},
        ],
    }


def _starter_profile(team_id: str, game_id: str, hand: str) -> dict:
    full_mix = [
        {"pitch_type": "fastball", "usage": 0.52, "velocity_kph": 148.0},
        {"pitch_type": "slider", "usage": 0.28, "velocity_kph": 137.0},
        {"pitch_type": "forkball", "usage": 0.20, "velocity_kph": 134.0},
    ]
    return {
        "starter_id": f"{team_id}-SP",
        "player_id": f"{team_id}-SP",
        "team_id": team_id,
        "name": f"{team_id} Starter",
        "handedness": hand,
        "game_id": game_id,
        "observed_at": OBSERVED_AT,
        "role": "established_starter",
        "appearances": 12,
        "outs": 198,
        "batters_faced": 274,
        "hits": 61,
        "walks_hbp": 21,
        "home_runs": 7,
        "strikeouts": 72,
        "runs": 25,
        "pitch_mix_opportunities": 960,
        "full_pitch_mix": deepcopy(full_mix),
        "top_three_velocity_mix": deepcopy(full_mix),
    }


def _source_provenance(
    source_kind: str,
    *,
    content_hash: str,
) -> dict:
    return {
        "selected_sources": [
            {
                "source_kind": source_kind,
                "path": (
                    f"sanitized/{GAME_DATE.isoformat()}/{source_kind}.json"
                ),
                "observed_at": OBSERVED_AT,
                "statistics_through": STATISTICS_THROUGH,
                "content_hash": content_hash,
                "freshness_status": "fresh",
            }
        ]
    }


def _lineup_player(team_id: str, slot: int, *, expected: bool) -> dict:
    final_id = f"{team_id}-H{slot}"
    return {
        "slot": slot,
        "player_id": f"EXPECTED-{final_id}" if expected else final_id,
        "name": f"{team_id} Hitter {slot}",
        "position": "CF",
    }


def _lineup_document(
    manifest: dict,
    *,
    phase: str,
    changed_ids: frozenset[str],
) -> dict:
    expected = phase == "EXPECTED"
    reordered_ids = frozenset(
        manifest["delta"]["reordered_only_player_ids"]
    )
    games = []
    for index, game_id in enumerate(manifest["game_ids"]):
        away = manifest["team_ids"][index * 2]
        home = manifest["team_ids"][index * 2 + 1]

        def lineup(team_id):
            source_slots = list(range(1, 10))
            reordered_slots = [
                slot
                for slot in source_slots
                if f"{team_id}-H{slot}" in reordered_ids
            ]
            if expected and reordered_slots:
                rotated = reordered_slots[1:] + reordered_slots[:1]
                replacements = dict(zip(reordered_slots, rotated))
                source_slots = [
                    replacements.get(slot, slot) for slot in source_slots
                ]
            rows = []
            for slot, source_slot in enumerate(source_slots, start=1):
                row = _lineup_player(
                    team_id,
                    source_slot,
                    expected=(
                        expected
                        and f"{team_id}-H{source_slot}" in changed_ids
                    ),
                )
                row["slot"] = slot
                rows.append(row)
            return rows

        games.append(
            {
                "game_id": game_id,
                "away": away,
                "home": home,
                "away_lineup": lineup(away),
                "home_lineup": lineup(home),
                "away_starter": {
                    "player_id": f"{away}-SP",
                    "name": f"{away} Starter",
                    "hand": "L",
                },
                "home_starter": {
                    "player_id": f"{home}-SP",
                    "name": f"{home} Starter",
                    "hand": "R",
                },
                "scheduled_first_pitch": FIRST_PITCH,
                "venue": f"SANITIZED-PARK-{index + 1}",
            }
        )
    return {
        "game_date": GAME_DATE.isoformat(),
        "captured_at": (
            "2026-07-24T12:00:00+09:00"
            if expected
            else CAPTURED_AT
        ),
        "phase": phase,
        "games": games,
    }


def _baseball_side(
    team_id: str,
    starter_id: str,
    game_id: str,
    hand: str,
    changed_ids: set[str],
) -> dict:
    profiles = deepcopy(hitter_profiles(team_id=team_id))
    expected_rows = []
    for row in profiles["players"]:
        if row["player_id"] in changed_ids:
            expected = deepcopy(row)
            expected["player_id"] = "EXPECTED-" + row["player_id"]
            expected_rows.append(expected)
    profiles["players"].extend(expected_rows)
    profiles["generated_at"] = OBSERVED_AT
    bullpen = deepcopy(bullpen_profile(team_id))
    bullpen["effective_date"] = OBSERVED_AT
    for reliever in bullpen["relievers"]:
        reliever["recent_appearances"] = [
            {
                "game_date": f"2026-07-{23 - index:02d}",
                "pitches": pitches,
                "runs": reliever["recent_runs"][index],
            }
            for index, pitches in enumerate(reliever["recent_pitches"])
        ]
    cycle = deepcopy(batting_cycle(team_id))
    return {
        "hitters": profiles,
        "starter": {
            "identity": {
                "player_id": starter_id,
                "team_id": team_id,
                "name": f"{team_id} Starter",
                "handedness": hand,
            },
            "profile": _starter_profile(team_id, game_id, hand),
        },
        "bullpen": bullpen,
        "batting_cycle": cycle,
    }


def _baseball_game(game: dict, changed_ids: set[str]) -> dict:
    return {
        "schema_version": "baseball-evidence.v1",
        "game_id": game["game_id"],
        "away_team_id": game["away"],
        "home_team_id": game["home"],
        "away": _baseball_side(
            game["away"],
            game["away_starter"]["player_id"],
            game["game_id"],
            game["away_starter"]["hand"],
            changed_ids,
        ),
        "home": _baseball_side(
            game["home"],
            game["home_starter"]["player_id"],
            game["game_id"],
            game["home_starter"]["hand"],
            changed_ids,
        ),
    }


def _market_game(game: dict) -> dict:
    return {
        "schema_version": "market-thresholds.v1",
        "game_id": game["game_id"],
        "away_team_id": game["away"],
        "home_team_id": game["home"],
        "thresholds": {
            "full_game_total": 8.5,
            "first_five_total": 4.5,
            "full_game_handicap": {
                "team_id": game["home"],
                "line": -1.5,
            },
            "side": {"team_id": game["home"]},
        },
        "provenance": {
            "fetched_at": OBSERVED_AT,
            "sources": {
                "betman": {"fetched_at": OBSERVED_AT},
                "oddsportal": {"fetched_at": OBSERVED_AT},
            },
        },
    }


def _context_game(game: dict, *, source_hash: str) -> dict:
    return {
        "schema_version": "game-context.v1",
        "game_id": game["game_id"],
        "away_team_id": game["away"],
        "home_team_id": game["home"],
        "context": {
            "venue_id": game["venue"],
            "roof_state": "open",
            "first_pitch": FIRST_PITCH,
            "park_factor": {
                "version": "park-factor.v1",
                "effective_at": OBSERVED_AT,
                "traffic_multiplier": 1.0,
                "xbh_multiplier": 1.0,
                "hr_multiplier": 1.0,
            },
            "weather": {
                "temperature_c": 27.0,
            },
            "source_timestamps": {
                "park_factor": OBSERVED_AT,
                "weather": OBSERVED_AT,
            },
            "source_hashes": [source_hash],
        },
    }


def _approved_exclusion_manifest(rows: list[dict]) -> list[dict]:
    return [
        {
            "player_id": row["player_id"],
            "reason": row["reason"],
            "game_ids": [row["game_id"]],
        }
        for row in rows
    ]


def _player_game_ids(final_document: dict) -> dict[str, tuple[str, ...]]:
    result = {}
    for game in final_document["games"]:
        for side in ("away_lineup", "home_lineup"):
            for player in game[side]:
                result[player["player_id"]] = (game["game_id"],)
    return result


def _operation_descriptor(
    manifest: dict,
    expected_document: dict,
    final_document: dict,
) -> tuple[dict, dict]:
    exclusions = deepcopy(manifest["visual"]["approved_exclusions"])
    excluded_ids = {row["player_id"] for row in exclusions}
    changed_ids = set(manifest["delta"]["changed_final_player_ids"])
    profile_vectors = _visual_profile_vectors(manifest)
    all_player_ids = tuple(
        player["player_id"]
        for game in final_document["games"]
        for side in ("away_lineup", "home_lineup")
        for player in game[side]
    )
    raw_profiles = {
        player_id: _raw_profile(player_id, profile_vectors)
        for player_id in all_player_ids
        if player_id not in excluded_ids
    }
    initially_ready = {
        player_id: profile
        for player_id, profile in raw_profiles.items()
        if player_id not in changed_ids
    }
    expected_game_ids = _player_game_ids(expected_document)
    for final_player_id in sorted(changed_ids):
        expected_player_id = f"EXPECTED-{final_player_id}"
        initially_ready[expected_player_id] = _raw_profile(
            expected_player_id,
            profile_vectors,
        )
    player_game_ids = _player_game_ids(final_document)
    player_game_ids.update(expected_game_ids)
    visual_manifest = build_visual_manifest(
        initially_ready,
        player_game_ids=player_game_ids,
        game_first_pitches={
            game["game_id"]: game["scheduled_first_pitch"]
            for game in final_document["games"]
        },
        approved_exclusions=_approved_exclusion_manifest(exclusions),
    )
    starter_profiles = {
        starter["player_id"]: _starter_profile(
            team_id,
            game["game_id"],
            starter["hand"],
        )
        for game in final_document["games"]
        for team_id, starter in (
            (game["away"], game["away_starter"]),
            (game["home"], game["home_starter"]),
        )
    }
    descriptor = {
        "schema_version": "pregame-operation-inputs.v1",
        "game_date": GAME_DATE.isoformat(),
        "reliable_player_ids": sorted(raw_profiles),
        "visual_manifest": visual_manifest,
        "raw_visual_profiles": raw_profiles,
        "starter_profiles": starter_profiles,
        "baseball_evidence": {
            "schema_version": "baseball-evidence-bundle.v1",
            "game_date": GAME_DATE.isoformat(),
            "observed_at": OBSERVED_AT,
            "games": [
                _baseball_game(game, changed_ids)
                for game in final_document["games"]
            ],
            "source_provenance": _source_provenance(
                "statiz",
                content_hash=_source_artifact_hash(
                    manifest, "baseball_evidence_frozen_source"
                ),
            ),
        },
        "market_thresholds": {
            "schema_version": "market-thresholds-bundle.v1",
            "game_date": GAME_DATE.isoformat(),
            "observed_at": OBSERVED_AT,
            "games": [
                _market_game(game) for game in final_document["games"]
            ],
            "source_provenance": _source_provenance(
                "market",
                content_hash=_source_artifact_hash(
                    manifest, "market_frozen_source"
                ),
            ),
        },
        "game_context": {
            "schema_version": "game-context-bundle.v1",
            "game_date": GAME_DATE.isoformat(),
            "observed_at": OBSERVED_AT,
            "games": [
                _context_game(
                    game,
                    source_hash=_source_artifact_hash(
                        manifest, "game_context_frozen_source"
                    ),
                )
                for game in final_document["games"]
            ],
            "source_provenance": _source_provenance(
                "park_weather",
                content_hash=_source_artifact_hash(
                    manifest, "game_context_frozen_source"
                ),
            ),
        },
        "approved_exclusions": exclusions,
    }
    return descriptor, raw_profiles


def _walk(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key).casefold(), item
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


@dataclass(frozen=True)
class FixtureRun:
    status: str
    counts: dict[str, int]
    v2_counts: dict[str, int]
    parity: dict
    published_root: Path | None
    staging_root: Path | None
    targeted_player_ids: tuple[str, ...]
    reordered_player_queries: int
    external_fetch_count: int
    v2_compute_count: int
    metrics: dict


class _CountingProvider:
    def __init__(self, delegate, counter):
        self.delegate = delegate
        self.counter = counter
        self._lock = threading.Lock()

    def _record(self, player_ids):
        player_ids = tuple(player_ids)
        with self._lock:
            self.counter["external"] += len(player_ids)
            self.counter["player_ids"].extend(player_ids)

    def fetch_many(self, player_ids, *, timeout_seconds):
        self._record(player_ids)
        return self.delegate.fetch_many(
            player_ids, timeout_seconds=timeout_seconds
        )

    def fetch_one(self, player_id, *, timeout_seconds):
        self._record((player_id,))
        return self.delegate.fetch_one(
            player_id,
            timeout_seconds=timeout_seconds,
        )


class _FixtureFactory:
    def __init__(self, counter, *, provider_wrapper=None):
        self.counter = counter
        self.provider_wrapper = provider_wrapper
        self.delegate = _DescriptorOperationFactory(
            clock=lambda: datetime.fromisoformat(OPERATION_AT),
            monotonic_clock=time.perf_counter,
        )

    def build(self, context, *, phase, v1_capture_root=None):
        options = self.delegate.build(
            context,
            phase=phase,
            v1_capture_root=v1_capture_root,
        )
        provider = options.visual_provider
        if self.provider_wrapper is not None:
            provider = self.provider_wrapper(provider)
        return replace(
            options,
            visual_provider=_CountingProvider(
                provider, self.counter
            ),
        )


class July24Fixture:
    def __init__(self, manifest, temporary):
        self.manifest = deepcopy(manifest)
        self._temporary = temporary
        self.root = Path(temporary.name)
        self.expected_path = self.root / "inputs" / "expected-lineups.json"
        self.final_path = self.root / "inputs" / "confirmed-lineups.json"
        self.inputs_path = (
            self.root
            / "cache"
            / "pregame"
            / GAME_DATE.isoformat()
            / "operation-inputs.json"
        )
        changed = frozenset(
            self.manifest["delta"]["changed_final_player_ids"]
        )
        self.expected_document = _lineup_document(
            self.manifest,
            phase="EXPECTED",
            changed_ids=changed,
        )
        self.final_document = _lineup_document(
            self.manifest,
            phase="FINAL",
            changed_ids=changed,
        )
        self.descriptor, self.raw_profiles = _operation_descriptor(
            self.manifest,
            self.expected_document,
            self.final_document,
        )
        self._write_repository()

    @classmethod
    def from_manifest(cls, manifest):
        temporary = tempfile.TemporaryDirectory()
        return cls(manifest, temporary)

    @classmethod
    def create(cls):
        return cls.from_manifest(load_fixture_manifest())

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.cleanup()

    def cleanup(self):
        self._temporary.cleanup()

    @property
    def final_player_ids(self):
        return tuple(
            player["player_id"]
            for game in self.final_document["games"]
            for side in ("away_lineup", "home_lineup")
            for player in game[side]
        )

    @property
    def raw_ready_player_ids(self):
        return tuple(sorted(self.raw_profiles))

    @property
    def frozen_hashes(self):
        return {
            "expected_lineups": _sha256_bytes(
                canonical_json_bytes(self.expected_document)
            ),
            "confirmed_lineups": _sha256_bytes(
                canonical_json_bytes(self.final_document)
            ),
            "operation_inputs": _sha256_bytes(
                canonical_json_bytes(self.descriptor)
            ),
        }

    @property
    def forbidden_fixture_keys(self):
        return tuple(
            key
            for key, _value in _walk(self.manifest)
            if key in FORBIDDEN_FIXTURE_KEYS
        )

    @property
    def contains_mutable_cache_paths(self):
        return any(
            isinstance(value, str)
            and (
                value.startswith("cache/")
                or "/cache/" in value
            )
            for _key, value in _walk(self.manifest)
        )

    @property
    def contains_postgame_outcomes(self):
        return any(key in POSTGAME_KEYS for key, _value in _walk(self.manifest))

    def prepare_warm_sources(self):
        return self._run_cli(
            "prepare",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            "--expected-lineups",
            str(self.expected_path),
        )

    def run_until_awaiting_v1(self, *, provider_wrapper=None):
        result = self._run_cli(
            "final",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            "--expected-lineups",
            str(self.expected_path),
            "--lineups",
            str(self.final_path),
            provider_wrapper=provider_wrapper,
        )
        if result.status != "awaiting_v1":
            raise AssertionError(
                f"fixture expected awaiting_v1, got {result.status}"
            )
        return result

    def resume_with_valid_v1(self, prepared):
        slate_path = self._write_v1_slate(prepared, name="v1-slate.json")
        return self._run_cli(
            "resume",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            "--v1-slate",
            str(slate_path),
        )

    def resume_with_invalid_v1(self, prepared):
        slate_path = self._write_v1_slate(
            prepared,
            name="invalid-v1-slate.json",
            frozen_hash="sha256:" + "f" * 64,
        )
        return self._run_cli(
            "resume",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
            "--v1-slate",
            str(slate_path),
            allow_invalid=True,
        )

    def _write_v1_slate(self, prepared, *, name, frozen_hash=None):
        slate_path = self.root / "inputs" / name
        staging = Path(prepared.staging_root)
        if frozen_hash is None:
            frozen_hash = _verified_frozen_input_hash(staging)
        games = []
        for index, game in enumerate(self.final_document["games"]):
            side = game["away"]
            games.append(
                {
                    "game_id": game["game_id"],
                    "side": side,
                    "run_line": {"team_id": side, "line": -1.5},
                    "first_five": side,
                    "totals": {
                        "full_game": "under",
                        "first_five": "over",
                    },
                    "explicit_score": [5 + index, 2 + index],
                    "priority_scores": [
                        {
                            "product": "full_game_side",
                            "selection": f"{side} win",
                            "score": 80 + index,
                        }
                    ],
                    "narrative": f"{side} retains the prospective edge.",
                }
            )
        slate_path.parent.mkdir(parents=True, exist_ok=True)
        slate_path.write_bytes(
            canonical_json_bytes(
                {
                    "schema_version": "v1-pregame-slate.v1",
                    "game_date": GAME_DATE.isoformat(),
                    "frozen_input_hash": frozen_hash,
                    "generated_at": "2026-07-24T17:35:00+09:00",
                    "games": games,
                }
            )
        )
        return slate_path

    def run_confirmed_operation(self, *, previous=None):
        if previous is not None or self._published_root().is_dir():
            return self._run_cli(
                "final",
                "--date",
                GAME_DATE.isoformat(),
                "--repo",
                str(self.root),
                "--expected-lineups",
                str(self.expected_path),
                "--lineups",
                str(self.final_path),
            )
        prepared = self.run_until_awaiting_v1()
        resumed = self.resume_with_valid_v1(prepared)
        return replace(
            resumed,
            targeted_player_ids=prepared.targeted_player_ids,
            reordered_player_queries=prepared.reordered_player_queries,
            external_fetch_count=(
                prepared.external_fetch_count
                + resumed.external_fetch_count
            ),
            v2_compute_count=(
                prepared.v2_compute_count + resumed.v2_compute_count
            ),
        )

    def resume_completed_operation(self):
        return self._run_cli(
            "resume",
            "--date",
            GAME_DATE.isoformat(),
            "--repo",
            str(self.root),
        )

    def _published_root(self):
        return (
            self.root
            / "data"
            / "pregame"
            / GAME_DATE.isoformat()
            / "final"
        )

    def _write_repository(self):
        self.expected_path.parent.mkdir(parents=True, exist_ok=True)
        self.inputs_path.parent.mkdir(parents=True, exist_ok=True)
        self.expected_path.write_bytes(
            canonical_json_bytes(self.expected_document)
        )
        self.final_path.write_bytes(canonical_json_bytes(self.final_document))
        self.inputs_path.write_bytes(canonical_json_bytes(self.descriptor))
        expected_visual = {
            player_id: deepcopy(row)
            for player_id, row in self.descriptor["visual_manifest"][
                "players"
            ].items()
            if player_id.startswith("EXPECTED-")
        }
        prospective_path = (
            self.root
            / "cache"
            / "visualbaseball"
            / GAME_DATE.isoformat()
            / "prelineup"
            / "expected-raw.json"
        )
        prospective_path.parent.mkdir(parents=True, exist_ok=True)
        prospective_path.write_bytes(
            canonical_json_bytes(
                {
                    "schema_version": "raw-response-evidence.v1",
                    "source_kind": "visual_batter",
                    "game_date": GAME_DATE.isoformat(),
                    "observed_at": "2026-07-24T15:59:00+09:00",
                    "batters": expected_visual,
                    "starters": {},
                    "approved_exclusions": [],
                }
            )
        )
        write_artifact(
            self.root / "data" / "fitted" / "v2-initial.json",
            fitted_artifact(),
        )
        config_target = self.root / "config" / "model_v2.yaml"
        config_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "config" / "model_v2.yaml", config_target)
        versions_target = self.root / "analysis-model" / "versions"
        versions_target.mkdir(parents=True, exist_ok=True)
        for name in ("v1-frozen.json", "v1-frozen.md"):
            shutil.copyfile(
                ROOT / "analysis-model" / "versions" / name,
                versions_target / name,
            )
        self._write_expected_response_envelope()

    def _write_expected_response_envelope(self):
        exclusions = {
            row["player_id"]: row
            for row in self.manifest["visual"]["approved_exclusions"]
        }
        teams = {}
        for game in self.expected_document["games"]:
            for side, opponent_side in (
                ("away", "home"),
                ("home", "away"),
            ):
                team_id = game[side]
                teams[team_id] = {
                    "game_id": game["game_id"],
                    "opposing_starter": game[f"{opponent_side}_starter"],
                    "players": [],
                    "excluded_samples": [
                        {
                            "player_id": player["player_id"],
                            "name": player["name"],
                            "reason": exclusions[player["player_id"]][
                                "reason"
                            ],
                        }
                        for player in game[f"{side}_lineup"]
                        if player["player_id"] in exclusions
                    ],
                }
        path = (
            self.root
            / "cache"
            / "visualbaseball"
            / GAME_DATE.isoformat()
            / "prelineup"
            / "expected_response.json"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            canonical_json_bytes(
                {
                    "schema_version": "visual-response-expected.v3",
                    "game_date": GAME_DATE.isoformat(),
                    "phase": "EXPECTED",
                    "observed_at": OBSERVED_AT,
                    "teams": teams,
                }
            )
        )

    def _run_cli(
        self,
        *arguments,
        allow_invalid=False,
        provider_wrapper=None,
    ):
        counter = {"external": 0, "player_ids": [], "v2": 0}
        factory = _FixtureFactory(
            counter,
            provider_wrapper=provider_wrapper,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        from analysis_tools.pregame_pipeline import orchestrator

        real_project = orchestrator.project_live_slate

        def counted_project(*args, **kwargs):
            counter["v2"] += 1
            return real_project(*args, **kwargs)

        with (
            patch.object(
                orchestrator,
                "project_live_slate",
                side_effect=counted_project,
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = operations_main(
                list(arguments),
                factory=factory,
                clock=lambda: datetime.fromisoformat(OPERATION_AT),
            )
        payload = json.loads(stdout.getvalue())
        if allow_invalid and payload.get("status") == "invalid_contract":
            if code != 2:
                raise AssertionError(
                    f"invalid V1 returned exit {code}: {payload}"
                )
            return SimpleNamespace(
                status="invalid_contract",
                v2_compute_count=counter["v2"],
            )
        expected_codes = {
            "prepared": 0,
            "awaiting_v1": 3,
            "complete": 0,
        }
        if (
            payload.get("status") not in expected_codes
            or code != expected_codes[payload["status"]]
        ):
            raise AssertionError(
                f"unexpected CLI exit {code}: {payload}; {stderr.getvalue()}"
            )
        if payload.get("status") == "invalid_contract":
            raise AssertionError(
                f"fixture CLI contract failed: {payload}; {stderr.getvalue()}"
            )
        reused = set(payload.get("reused_stages", ()))
        targeted_player_ids = tuple(sorted(set(counter["player_ids"])))
        reordered_ids = set(
            self.manifest["delta"]["reordered_only_player_ids"]
        )
        return FixtureRun(
            status=payload["status"],
            counts=payload["games"],
            v2_counts=payload["v2_counts"],
            parity=payload["parity"],
            published_root=(
                Path(payload["published_root"])
                if payload.get("published_root")
                else None
            ),
            staging_root=(
                Path(payload["staging_root"])
                if payload.get("staging_root")
                else None
            ),
            targeted_player_ids=targeted_player_ids,
            reordered_player_queries=len(
                set(targeted_player_ids) & reordered_ids
            ),
            external_fetch_count=counter["external"],
            v2_compute_count=counter["v2"],
            metrics={
                "v2_recomputes_after_resume": (
                    0 if "analysis" in reused else counter["v2"]
                )
            },
        )


class DelayedProvider:
    def __init__(self, *, delay: float, count: int):
        self.delay = float(delay)
        self.player_ids = tuple(f"P{index:02d}" for index in range(count))
        self.max_in_flight = 0
        self._in_flight = 0
        self._lock = threading.Lock()
        self._delegate = None

    def bind(self, delegate):
        self._delegate = delegate
        return self

    def fetch_one(self, player_id, *, timeout_seconds):
        with self._lock:
            self._in_flight += 1
            self.max_in_flight = max(
                self.max_in_flight, self._in_flight
        )
        try:
            time.sleep(self.delay)
            if self._delegate is None:
                return {"player_id": player_id}
            return self._delegate.fetch_one(
                player_id,
                timeout_seconds=timeout_seconds,
            )
        finally:
            with self._lock:
                self._in_flight -= 1

    def fetch_many(self, player_ids, *, timeout_seconds):
        return {
            player_id: self.fetch_one(
                player_id,
                timeout_seconds=timeout_seconds,
            )
            for player_id in player_ids
        }
