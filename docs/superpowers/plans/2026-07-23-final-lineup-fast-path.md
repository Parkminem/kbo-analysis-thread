# KBO Confirmed-Lineup Fast Path Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a cache-first `prepare`/`finalize`/`publish` pipeline that turns one confirmed-lineup input into the existing KBO V1/V2 pregame artifacts with full-recompute parity, per-game failure isolation, and an operational warm-path target of 90 seconds.

**Architecture:** Add a focused `analysis_tools.pregame_pipeline` package around the existing Naver, Visual Baseball, market, and V2 APIs. `prepare` creates content-addressed source/player/starter/bullpen indexes; `finalize` normalizes the confirmed slate, computes only invalidated response cells, freezes one source bundle, and runs V2; `publish` validates externally produced frozen V1 captures and atomically publishes the review package. V1 scoring rules remain outside this package because the repository currently exposes V1 capture and validation, not a V1 scoring engine.

**Tech Stack:** Python 3.14 standard library, existing `requests`, `pydantic`, `analysis_tools.model_v2`, `VisualBaseballCache`, `MarketLinesCache`, `unittest`

## Global Constraints

- Warm confirmed-lineup processing target: 90 seconds or less when common caches are prepared.
- Cold or partially missing cache target: 5 minutes or less when required sources respond.
- Local fixture finalize target: 15 seconds or less.
- Pitch and velocity AVG parity tolerance: `1e-9`.
- Use every Visual Baseball pitch field available, including forkball and sweeper.
- Betman supplies totals; OddsPortal supplies side context and fixed full-game `+/-1.5` run lines; prices never enter model features.
- A market-only change must not change the baseball prediction hash.
- One game's source or identity failure must not block another game.
- Every source record must carry `observed_at`, `statistics_through`, `content_hash`, and `freshness_status`.
- FINAL inputs and outputs must be captured strictly before scheduled first pitch.
- Existing V1 rules, sample exclusions, conversion gates, and V2 fitted artifact remain unchanged.
- Existing defense, catcher, park-factor, roof-state, and available pregame-weather context must pass through unchanged; a missing context component is a visible partial-quality flag, not a silent neutral value.
- Do not add a package or modify dependency files without explicit user approval.
- Do not modify the currently dirty V2 model-core files as part of this feature.
- Use `.venv/bin/python -m unittest`; the workspace does not provide `pytest`.

---

## File Structure

Create these focused modules:

- `analysis_tools/pregame_pipeline/contracts.py`: immutable canonical lineup, source, delta, issue, and run-metric value objects.
- `analysis_tools/pregame_pipeline/lineups.py`: normalize expected/final lineup documents and calculate slate deltas.
- `analysis_tools/pregame_pipeline/source_index.py`: metadata-driven local source discovery, freshness checks, and numeric boundary normalization.
- `analysis_tools/pregame_pipeline/prepared_cache.py`: content-addressed prepared indexes and atomic JSON persistence.
- `analysis_tools/pregame_pipeline/response.py`: starter fingerprints, batter/starter response keys, targeted response computation, and team aggregation.
- `analysis_tools/pregame_pipeline/bullpen.py`: season bullpen ledger construction and empty-roster fallback.
- `analysis_tools/pregame_pipeline/bundle.py`: date-independent frozen V2 source-bundle assembly.
- `analysis_tools/pregame_pipeline/v1_adapter.py`: frozen V1 capture discovery and validation without adding a scoring layer.
- `analysis_tools/pregame_pipeline/publisher.py`: create-once run publication, checksums, and FINAL marker.
- `analysis_tools/pregame_pipeline/orchestrator.py`: stage execution, per-game error isolation, parity verification, and timing.
- `analysis_tools/pregame_pipeline/__init__.py`: supported public imports only.
- `tools/pregame_pipeline.py`: thin command-line entry point.

Add tests under `tests/pregame_pipeline/` and keep `tools/build_daily_v2_bundle.py` as a compatibility wrapper after the new generic builder is proven.

---

### Task 1: Canonical Contracts, Lineup Normalization, and Delta Calculation

**Files:**
- Create: `analysis_tools/pregame_pipeline/__init__.py`
- Create: `analysis_tools/pregame_pipeline/contracts.py`
- Create: `analysis_tools/pregame_pipeline/lineups.py`
- Create: `tests/pregame_pipeline/__init__.py`
- Create: `tests/pregame_pipeline/test_lineups.py`

**Interfaces:**
- Consumes: JSON mappings from `cache/kbo_YYYY-MM-DD_expected_lineups.json`, `data/pregame/YYYY-MM-DD/sources/confirmed-lineups.json`, normalized Naver lineup rows, and optional prepared starter fallbacks keyed by game ID.
- Produces: `normalize_lineup_document(value, *, game_date, phase, starter_fallbacks=None) -> CanonicalSlate` and `diff_lineups(expected, final) -> SlateDelta`.

- [ ] **Step 1: Write failing canonical-lineup and delta tests**

```python
# tests/pregame_pipeline/test_lineups.py
import unittest
from datetime import date

from analysis_tools.pregame_pipeline.lineups import (
    diff_lineups,
    normalize_lineup_document,
)


class LineupNormalizationTest(unittest.TestCase):
    def test_normalizes_final_lineup_and_rejects_duplicate_slots(self):
        payload = {
            "game_date": "2026-07-23",
            "captured_at": "2026-07-23T17:36:17+09:00",
            "games": [{
                "game_id": "20260723-NC-LG",
                "away": "NC",
                "home": "LG",
                "away_starter": {"player_id": "56966", "name": "테일러", "hand": "R"},
                "home_starter": {"player_id": "55348", "name": "웰스", "hand": "L"},
                "away_lineup": [
                    {"slot": slot, "player_id": f"A{slot}", "name": f"A{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
                "home_lineup": [
                    {"slot": slot, "player_id": f"H{slot}", "name": f"H{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
            }],
        }
        slate = normalize_lineup_document(
            payload, game_date=date(2026, 7, 23), phase="FINAL"
        )
        self.assertEqual(slate.games[0].away.players[0].player_id, "A1")
        self.assertTrue(slate.games[0].away.final_lineup)

        payload["games"][0]["home_lineup"][8]["slot"] = 8
        with self.assertRaisesRegex(ValueError, "slots must be exactly 1 through 9"):
            normalize_lineup_document(
                payload, game_date=date(2026, 7, 23), phase="FINAL"
            )

    def test_delta_distinguishes_reorder_new_batter_starter_and_market(self):
        expected = self._slate(home_order=("H1", "H2"), home_starter="SP1")
        final = self._slate(home_order=("H2", "NEW"), home_starter="SP2")
        delta = diff_lineups(expected, final)
        game = delta.games["20260723-NC-LG"]
        self.assertEqual(game.reordered_player_ids, ("H2",))
        self.assertEqual(game.added_player_ids, ("NEW",))
        self.assertEqual(game.removed_player_ids, ("H1",))
        self.assertTrue(game.starter_changed)
        self.assertTrue(game.recompute_both_team_responses)

    def test_final_batting_order_can_use_prepared_starter_fallback(self):
        payload = self._payload_without_starters()
        slate = normalize_lineup_document(
            payload,
            game_date=date(2026, 7, 23),
            phase="FINAL",
            starter_fallbacks={"20260723-NC-LG": {
                "away_starter": {"player_id": "ASP", "name": "Away", "hand": "R"},
                "home_starter": {"player_id": "HSP", "name": "Home", "hand": "L"},
            }},
        )
        self.assertEqual(slate.games[0].away_starter.player_id, "ASP")
        self.assertEqual(slate.games[0].home_starter.player_id, "HSP")

    def _slate(self, *, home_order, home_starter):
        # The helper supplies seven unchanged players so every lineup remains complete.
        home_ids = (*home_order, "H3", "H4", "H5", "H6", "H7", "H8", "H9")
        return normalize_lineup_document({
            "game_date": "2026-07-23",
            "captured_at": "2026-07-23T17:00:00+09:00",
            "games": [{
                "game_id": "20260723-NC-LG",
                "away": "NC",
                "home": "LG",
                "away_starter": {"player_id": "ASP", "name": "Away", "hand": "R"},
                "home_starter": {"player_id": home_starter, "name": "Home", "hand": "L"},
                "away_lineup": [
                    {"slot": slot, "player_id": f"A{slot}", "name": f"A{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
                "home_lineup": [
                    {"slot": slot, "player_id": player_id, "name": player_id, "position": "CF"}
                    for slot, player_id in enumerate(home_ids, 1)
                ],
            }],
        }, game_date=date(2026, 7, 23), phase="FINAL")

    def _payload_without_starters(self):
        return {
            "game_date": "2026-07-23",
            "captured_at": "2026-07-23T17:00:00+09:00",
            "games": [{
                "game_id": "20260723-NC-LG",
                "away": "NC",
                "home": "LG",
                "away_lineup": [
                    {"slot": slot, "player_id": f"A{slot}", "name": f"A{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
                "home_lineup": [
                    {"slot": slot, "player_id": f"H{slot}", "name": f"H{slot}", "position": "CF"}
                    for slot in range(1, 10)
                ],
            }],
        }


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests and confirm the new package is absent**

Run: `.venv/bin/python -m unittest tests.pregame_pipeline.test_lineups -v`

Expected: `ModuleNotFoundError: No module named 'analysis_tools.pregame_pipeline'`.

- [ ] **Step 3: Implement immutable contracts**

```python
# analysis_tools/pregame_pipeline/contracts.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class CanonicalPlayer:
    slot: int
    player_id: str
    name: str
    position: str
    bats: str | None = None


@dataclass(frozen=True)
class CanonicalStarter:
    player_id: str
    name: str
    hand: str


@dataclass(frozen=True)
class CanonicalTeamLineup:
    team_id: str
    team_name: str
    final_lineup: bool
    players: tuple[CanonicalPlayer, ...]


@dataclass(frozen=True)
class CanonicalGame:
    game_id: str
    away: CanonicalTeamLineup
    home: CanonicalTeamLineup
    away_starter: CanonicalStarter
    home_starter: CanonicalStarter
    scheduled_first_pitch: datetime | None
    venue: str | None


@dataclass(frozen=True)
class CanonicalSlate:
    game_date: date
    phase: str
    captured_at: datetime
    games: tuple[CanonicalGame, ...]


@dataclass(frozen=True)
class GameDelta:
    game_id: str
    added_player_ids: tuple[str, ...]
    removed_player_ids: tuple[str, ...]
    reordered_player_ids: tuple[str, ...]
    starter_changed: bool
    recompute_both_team_responses: bool


@dataclass(frozen=True)
class SlateDelta:
    games: dict[str, GameDelta]


@dataclass(frozen=True)
class PipelineIssue:
    stage: str
    reason: str
    retry: str
    quality_impact: str
    game_id: str | None = None
    player_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "game_id": self.game_id,
            "player_id": self.player_id,
            "reason": self.reason,
            "retry": self.retry,
            "quality_impact": self.quality_impact,
        }
```

- [ ] **Step 4: Implement strict normalization and delta rules**

```python
# analysis_tools/pregame_pipeline/lineups.py
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from .contracts import (
    CanonicalGame,
    CanonicalPlayer,
    CanonicalSlate,
    CanonicalStarter,
    CanonicalTeamLineup,
    GameDelta,
    SlateDelta,
)

TEAM_IDS = {
    "한화": "HH", "KIA": "KIA", "NC": "NC", "LG": "LG", "SSG": "SSG",
    "롯데": "LT", "삼성": "SS", "키움": "WO", "두산": "OB", "KT": "KT",
    "kt": "KT",
}
POSITION_IDS = {
    "지명타자": "DH", "포수": "C", "1루수": "1B", "2루수": "2B",
    "3루수": "3B", "유격수": "SS", "좌익수": "LF", "중견수": "CF",
    "우익수": "RF",
}


def normalize_lineup_document(
    value: Mapping[str, Any],
    *,
    game_date: date,
    phase: str,
    starter_fallbacks: Mapping[str, Mapping[str, Any]] | None = None,
) -> CanonicalSlate:
    if str(value.get("game_date")) != game_date.isoformat():
        raise ValueError("lineup game_date does not match requested date")
    canonical_phase = phase.upper()
    if canonical_phase not in {"EXPECTED", "FINAL"}:
        raise ValueError("phase must be EXPECTED or FINAL")
    captured_at = datetime.fromisoformat(
        str(value.get("captured_at", value.get("generated_at")))
    )
    if captured_at.utcoffset() is None:
        raise ValueError("captured_at must be timezone-aware")
    lineup_index = value.get("lineups", {})
    games = tuple(
        _normalize_game(
            row,
            canonical_phase,
            lineup_index,
            game_date,
            (starter_fallbacks or {}).get(str(row.get("game_id")), {}),
        )
        for row in value["games"]
    )
    game_ids = [game.game_id for game in games]
    if len(game_ids) != len(set(game_ids)):
        raise ValueError("game IDs must be unique")
    return CanonicalSlate(game_date, canonical_phase, captured_at, games)


def diff_lineups(expected: CanonicalSlate, final: CanonicalSlate) -> SlateDelta:
    expected_games = {game.game_id: game for game in expected.games}
    rows = {}
    for game in final.games:
        previous = expected_games.get(game.game_id)
        if previous is None:
            rows[game.game_id] = GameDelta(
                game.game_id,
                tuple(player.player_id for side in (game.away, game.home) for player in side.players),
                (),
                (),
                True,
                True,
            )
            continue
        old = _slot_map(previous)
        new = _slot_map(game)
        added = tuple(sorted(set(new) - set(old)))
        removed = tuple(sorted(set(old) - set(new)))
        reordered = tuple(sorted(
            player_id for player_id in set(old) & set(new) if old[player_id] != new[player_id]
        ))
        starter_changed = (
            previous.away_starter.player_id != game.away_starter.player_id
            or previous.home_starter.player_id != game.home_starter.player_id
        )
        rows[game.game_id] = GameDelta(
            game.game_id, added, removed, reordered, starter_changed, starter_changed
        )
    return SlateDelta(rows)
```

Add these exact helpers in the same file:

```python
def _text(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} must be non-empty")
    return text


def _normalize_starter(raw: Mapping[str, Any], label: str) -> CanonicalStarter:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} is unavailable")
    hand = _text(raw.get("hand", raw.get("handedness")), f"{label}.hand").upper()
    if hand not in {"L", "R"}:
        raise ValueError(f"{label}.hand must be L or R")
    return CanonicalStarter(
        _text(raw.get("player_id"), f"{label}.player_id"),
        _text(raw.get("name"), f"{label}.name"),
        hand,
    )


def _normalize_team(
    *,
    team_name: str,
    rows: Sequence[Mapping[str, Any]],
    phase: str,
) -> CanonicalTeamLineup:
    players = tuple(sorted(
        (
            CanonicalPlayer(
                int(row["slot"]),
                _text(row.get("player_id"), f"{team_name}.player_id"),
                _text(row.get("name"), f"{team_name}.name"),
                POSITION_IDS.get(
                    _text(row.get("position"), f"{team_name}.position"),
                    _text(row.get("position"), f"{team_name}.position"),
                ),
                str(row["bats"]).upper() if row.get("bats") else None,
            )
            for row in rows
        ),
        key=lambda player: player.slot,
    ))
    if tuple(player.slot for player in players) != tuple(range(1, 10)):
        raise ValueError(f"{team_name}: slots must be exactly 1 through 9")
    player_ids = tuple(player.player_id for player in players)
    if len(set(player_ids)) != 9:
        raise ValueError(f"{team_name}: player IDs must be unique")
    return CanonicalTeamLineup(
        TEAM_IDS.get(team_name, team_name),
        team_name,
        phase == "FINAL",
        players,
    )


def _normalize_game(
    raw: Mapping[str, Any],
    phase: str,
    lineup_index: Mapping[str, Any],
    game_date: date,
    starter_fallback: Mapping[str, Any],
) -> CanonicalGame:
    away_name = _text(raw.get("away"), "away team")
    home_name = _text(raw.get("home"), "home team")
    away_rows = raw.get("away_lineup")
    home_rows = raw.get("home_lineup")
    if away_rows is None:
        away_rows = lineup_index[away_name]["players"]
    if home_rows is None:
        home_rows = lineup_index[home_name]["players"]
    first_pitch = raw.get("scheduled_first_pitch")
    if first_pitch is None and raw.get("first_pitch"):
        first_pitch = f"{game_date.isoformat()}T{raw['first_pitch']}:00+09:00"
    scheduled = datetime.fromisoformat(first_pitch) if first_pitch else None
    return CanonicalGame(
        game_id=_text(raw.get("game_id"), "game_id"),
        away=_normalize_team(team_name=away_name, rows=away_rows, phase=phase),
        home=_normalize_team(team_name=home_name, rows=home_rows, phase=phase),
        away_starter=_normalize_starter(
            raw.get("away_starter", starter_fallback.get("away_starter")),
            "away_starter",
        ),
        home_starter=_normalize_starter(
            raw.get("home_starter", starter_fallback.get("home_starter")),
            "home_starter",
        ),
        scheduled_first_pitch=scheduled,
        venue=raw.get("park", raw.get("venue")),
    )


def _slot_map(game: CanonicalGame) -> dict[str, tuple[str, int]]:
    return {
        player.player_id: (side.team_id, player.slot)
        for side in (game.away, game.home)
        for player in side.players
    }
```

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_pipeline.test_lineups -v`

Expected: two tests pass.

```bash
git add analysis_tools/pregame_pipeline/__init__.py analysis_tools/pregame_pipeline/contracts.py analysis_tools/pregame_pipeline/lineups.py tests/pregame_pipeline/__init__.py tests/pregame_pipeline/test_lineups.py
git commit -m "feat: add canonical pregame lineup contracts"
```

---

### Task 2: Metadata-Driven Source Discovery and Freshness

**Files:**
- Create: `analysis_tools/pregame_pipeline/source_index.py`
- Create: `tests/pregame_pipeline/test_source_index.py`

**Interfaces:**
- Consumes: `Path` repository root, `date`, candidate JSON files, and first-pitch cutoff.
- Produces: `normalize_optional_number(value, *, cast)`, `discover_sources(repo_root, game_date) -> tuple[SourceRecord, ...]`, and `select_fresh_source(records, *, kind, cutoff, minimum_statistics_through=None) -> SourceRecord`.

- [ ] **Step 1: Write failing tests for blank numbers, metadata selection, and causal cutoff**

```python
# tests/pregame_pipeline/test_source_index.py
import json
import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.source_index import (
    discover_sources,
    normalize_optional_number,
    select_fresh_source,
)


class SourceIndexTest(unittest.TestCase):
    def test_blank_numeric_fields_become_none_at_boundary(self):
        self.assertIsNone(normalize_optional_number("", cast=int))
        self.assertIsNone(normalize_optional_number(None, cast=float))
        self.assertEqual(normalize_optional_number("17", cast=int), 17)

    def test_selects_metadata_not_filename_and_rejects_post_pitch_capture(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            source_root = root / "data" / "pregame" / "2026-07-23" / "sources"
            source_root.mkdir(parents=True)
            for name, observed_at, through in (
                ("misleading-old-name.json", "2026-07-23T17:00:00+09:00", "2026-07-22"),
                ("looks-new.json", "2026-07-23T19:00:00+09:00", "2026-07-23"),
            ):
                (source_root / name).write_text(json.dumps({
                    "source_kind": "statiz_batters",
                    "observed_at": observed_at,
                    "statistics_through": through,
                    "payload": {"rows": []},
                }), encoding="utf-8")
            records = discover_sources(root, date(2026, 7, 23))
            selected = select_fresh_source(
                records,
                kind="statiz_batters",
                cutoff=datetime.fromisoformat("2026-07-23T18:30:00+09:00"),
                minimum_statistics_through=date(2026, 7, 22),
            )
            self.assertEqual(selected.path.name, "misleading-old-name.json")
            self.assertEqual(selected.freshness_status, "fresh")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the test and confirm the import fails**

Run: `.venv/bin/python -m unittest tests.pregame_pipeline.test_source_index -v`

Expected: import error for `source_index`.

- [ ] **Step 3: Implement bounded discovery and source records**

Add this contract to `contracts.py`:

```python
@dataclass(frozen=True)
class SourceRecord:
    source_kind: str
    path: Path
    observed_at: datetime
    statistics_through: date | None
    content_hash: str
    freshness_status: str
```

Implement `source_index.py` with:

```python
SOURCE_PATTERNS = {
    "confirmed_lineups": ("data/pregame/{date}/sources/*.json",),
    "statiz_batters": ("data/pregame/{date}/sources/*.json", "cache/statiz*.json"),
    "batting_cycle": ("data/pregame/{date}/sources/*.json", "cache/team_batting_cycle_*.json"),
    "bullpen": ("data/pregame/{date}/sources/*.json", "cache/team_bullpen_*.json"),
    "market": ("data/pregame/{date}/sources/market-lines.json", "cache/market-lines/{date}.json"),
    "visual_batter": ("data/pregame/{date}/sources/*visual*.json", "cache/visualbaseball/{date}/**/*.json"),
    "defense_catcher": ("data/pregame/{date}/sources/*defense*.json", "cache/*defense_catcher*.json"),
    "park_weather": ("data/pregame/{date}/sources/*weather*.json", "cache/*park_weather*.json"),
}


def normalize_optional_number(value, *, cast):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return cast(value)


def select_fresh_source(records, *, kind, cutoff, minimum_statistics_through=None):
    candidates = [
        record for record in records
        if record.source_kind == kind
        and record.observed_at < cutoff
        and (kind != "market" or record.observed_at.date() == cutoff.date())
        and (
            minimum_statistics_through is None
            or record.statistics_through is not None
            and record.statistics_through >= minimum_statistics_through
        )
    ]
    if not candidates:
        raise LookupError(f"fresh source unavailable: {kind}")
    selected = max(candidates, key=lambda record: (
        record.statistics_through or date.min,
        record.observed_at,
        record.content_hash,
    ))
    return replace(selected, freshness_status="fresh")
```

Add the required imports and discovery implementation:

```python
from dataclasses import replace
import hashlib
import json
from pathlib import Path

from .contracts import SourceRecord

MAX_SOURCE_BYTES = 16 * 1024 * 1024


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _source_kind(payload, path):
    explicit = payload.get("source_kind")
    if explicit:
        return str(explicit)
    schema = str(payload.get("schema_version", ""))
    if "market" in schema or {"betman", "oddsportal"} & set(payload):
        return "market"
    if "visual" in schema or "visualbaseball" in path.as_posix():
        return "visual_batter"
    if "cycle" in schema or "teams" in payload and "cycle" in path.name:
        return "batting_cycle"
    if "bullpen" in schema or "teams" in payload and "bullpen" in path.name:
        return "bullpen"
    if "defense" in schema or "catcher" in schema:
        return "defense_catcher"
    if "park" in schema or "weather" in schema:
        return "park_weather"
    if "lineup" in schema or "games" in payload and "lineup" in path.name:
        return "confirmed_lineups"
    if "statiz" in path.name and "rows" in payload:
        return "statiz_batters"
    raise ValueError(f"source kind unavailable: {path}")


def _date_value(value):
    if value in (None, ""):
        return None
    text = str(value)
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return date.fromisoformat(text[:10])


def _observed_at(payload):
    for key in ("observed_at", "captured_at", "generated_at", "fetched_at"):
        if payload.get(key):
            observed = datetime.fromisoformat(str(payload[key]))
            if observed.utcoffset() is None:
                raise ValueError(f"{key} must be timezone-aware")
            return observed
    raise ValueError("source observed_at metadata is required")


def discover_sources(repo_root, game_date):
    records = []
    paths = set()
    for patterns in SOURCE_PATTERNS.values():
        for pattern in patterns:
            paths.update(repo_root.glob(pattern.format(date=game_date.isoformat())))
    for path in sorted(paths):
        if not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
            continue
        raw = path.read_bytes()
        payload = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_object
        )
        if not isinstance(payload, dict):
            continue
        kind = _source_kind(payload, path)
        through = _date_value(
            payload.get("statistics_through", payload.get("through_date"))
        )
        records.append(SourceRecord(
            source_kind=kind,
            path=path,
            observed_at=_observed_at(payload),
            statistics_through=through,
            content_hash="sha256:" + hashlib.sha256(raw).hexdigest(),
            freshness_status="unverified",
        ))
    return tuple(sorted(
        records,
        key=lambda row: (row.source_kind, row.observed_at, row.content_hash),
    ))
```

- [ ] **Step 4: Add explicit freshness tests for every required source kind**

Extend `test_source_index.py` with cases proving:

```python
def test_market_requires_same_day_and_cycles_require_previous_official_day(self):
    cutoff = datetime.fromisoformat("2026-07-23T18:30:00+09:00")
    records = (
        SourceRecord(
            "market", Path("market.json"), cutoff - timedelta(days=1),
            None, "sha256:" + "a" * 64, "unverified",
        ),
        SourceRecord(
            "batting_cycle", Path("cycle.json"), cutoff - timedelta(minutes=10),
            date(2026, 7, 22), "sha256:" + "b" * 64, "unverified",
        ),
        SourceRecord(
            "visual_batter", Path("visual.json"), cutoff - timedelta(days=2),
            date(2026, 7, 22), "sha256:" + "c" * 64, "unverified",
        ),
    )
    with self.assertRaisesRegex(LookupError, "fresh source unavailable: market"):
        select_fresh_source(
            records, kind="market",
            cutoff=datetime.fromisoformat("2026-07-23T00:01:00+09:00"),
        )
    cycle = select_fresh_source(
        records, kind="batting_cycle", cutoff=cutoff,
        minimum_statistics_through=date(2026, 7, 22),
    )
    visual = select_fresh_source(
        records, kind="visual_batter", cutoff=cutoff,
        minimum_statistics_through=date(2026, 7, 22),
    )
    self.assertEqual(cycle.content_hash, "sha256:" + "b" * 64)
    self.assertEqual(visual.content_hash, "sha256:" + "c" * 64)
```

Add imports for `timedelta` and `SourceRecord` to the test module.

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_pipeline.test_source_index -v`

Expected: all source-index tests pass.

```bash
git add analysis_tools/pregame_pipeline/contracts.py analysis_tools/pregame_pipeline/source_index.py tests/pregame_pipeline/test_source_index.py
git commit -m "feat: discover fresh pregame sources by metadata"
```

---

### Task 3: Prepared Cache and Content-Addressed Indexes

**Files:**
- Create: `analysis_tools/pregame_pipeline/prepared_cache.py`
- Create: `tests/pregame_pipeline/test_prepared_cache.py`

**Interfaces:**
- Consumes: canonical expected slate, selected `SourceRecord` values, player/starter/bullpen/market mappings.
- Produces: `PreparedCache.write(game_date, name, payload) -> PreparedArtifact`, `PreparedCache.read(game_date, name) -> PreparedArtifact`, and `build_prepared_state(...) -> dict[str, Any]`.

- [ ] **Step 1: Write failing durability, hash, and idempotency tests**

```python
# tests/pregame_pipeline/test_prepared_cache.py
import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.prepared_cache import PreparedCache


class PreparedCacheTest(unittest.TestCase):
    def test_write_is_canonical_idempotent_and_detects_corruption(self):
        with TemporaryDirectory() as raw:
            cache = PreparedCache(Path(raw))
            first = cache.write(date(2026, 7, 23), "player-index", {"b": 2, "a": 1})
            second = cache.write(date(2026, 7, 23), "player-index", {"a": 1, "b": 2})
            self.assertEqual(first.content_hash, second.content_hash)
            first.path.write_text(json.dumps({
                "schema_version": "pregame-prepared.v1",
                "content_hash": first.content_hash,
                "payload": {"a": 9, "b": 2},
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "prepared cache hash mismatch"):
                cache.read(date(2026, 7, 23), "player-index")

    def test_rejects_path_components(self):
        with TemporaryDirectory() as raw:
            cache = PreparedCache(Path(raw))
            with self.assertRaisesRegex(ValueError, "unsafe prepared cache name"):
                cache.write(date(2026, 7, 23), "../escape", {})


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest tests.pregame_pipeline.test_prepared_cache -v`

Expected: import error for `prepared_cache`.

- [ ] **Step 3: Implement canonical atomic cache writes**

```python
# analysis_tools/pregame_pipeline/prepared_cache.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

_SAFE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,63}$")


@dataclass(frozen=True)
class PreparedArtifact:
    path: Path
    content_hash: str
    payload: dict[str, Any]


def canonical_json_bytes(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")


class PreparedCache:
    def __init__(self, root: Path):
        self.root = root

    def path_for(self, game_date: date, name: str) -> Path:
        if not _SAFE_NAME.fullmatch(name):
            raise ValueError("unsafe prepared cache name")
        return self.root / game_date.isoformat() / "prepared" / f"{name}.json"

    def write(self, game_date: date, name: str, payload: dict[str, Any]) -> PreparedArtifact:
        path = self.path_for(game_date, name)
        data = canonical_json_bytes(payload)
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        envelope = canonical_json_bytes({
            "schema_version": "pregame-prepared.v1",
            "content_hash": digest,
            "payload": payload,
        })
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            handle.write(envelope)
            handle.flush()
            os.fsync(handle.fileno())
            temp = Path(handle.name)
        os.replace(temp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return PreparedArtifact(path, digest, payload)

    def read(self, game_date: date, name: str) -> PreparedArtifact:
        path = self.path_for(game_date, name)
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("prepared cache exceeds size limit")
        envelope = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object,
        )
        if envelope.get("schema_version") != "pregame-prepared.v1":
            raise ValueError("prepared cache schema mismatch")
        payload = envelope.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("prepared cache payload must be an object")
        digest = "sha256:" + hashlib.sha256(
            canonical_json_bytes(payload)
        ).hexdigest()
        if digest != envelope.get("content_hash"):
            raise ValueError("prepared cache hash mismatch")
        return PreparedArtifact(path, digest, payload)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def atomic_replace(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
        temp = Path(handle.name)
    os.replace(temp, path)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def read_strict_json(path: Path) -> dict[str, Any]:
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("JSON cache exceeds size limit")
    payload = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_unique_object,
    )
    if not isinstance(payload, dict):
        raise ValueError("JSON cache root must be an object")
    return payload
```

- [ ] **Step 4: Implement the prepared-state index contract**

`build_prepared_state` must write exactly these names and return their hashes:

```python
PREPARED_NAMES = (
    "source-index",
    "player-index",
    "starter-index",
    "bullpen-index",
    "market",
    "expected-lineups",
    "expected-response",
    "timing",
)


def build_prepared_state(cache, game_date, payloads):
    missing = set(PREPARED_NAMES) - set(payloads)
    extra = set(payloads) - set(PREPARED_NAMES)
    if missing or extra:
        raise ValueError(
            f"prepared payload set mismatch: missing={sorted(missing)} extra={sorted(extra)}"
        )
    return {
        name: cache.write(game_date, name, payloads[name]).content_hash
        for name in PREPARED_NAMES
    }
```

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_pipeline.test_prepared_cache -v`

Expected: all prepared-cache tests pass.

```bash
git add analysis_tools/pregame_pipeline/prepared_cache.py tests/pregame_pipeline/test_prepared_cache.py
git commit -m "feat: persist content-addressed pregame indexes"
```

---

### Task 4: Starter Fingerprints and Incremental Response Cache

**Files:**
- Create: `analysis_tools/pregame_pipeline/response.py`
- Create: `tests/pregame_pipeline/test_response.py`

**Interfaces:**
- Consumes: Visual batter `stuffStats`/`velocityAvg`, full starter pitch mix, `CanonicalSlate`, `SlateDelta`.
- Produces: `starter_fingerprint(starter_profile) -> str`, `response_key(...) -> str`, `compute_player_response(...) -> PlayerResponse`, `plan_response_work(...) -> ResponseWorkPlan`, and `aggregate_team_response(...) -> dict[str, Any]`.

- [ ] **Step 1: Write failing pitch/velocity parity and invalidation tests**

```python
# tests/pregame_pipeline/test_response.py
import unittest

from analysis_tools.pregame_pipeline.response import (
    compute_player_response,
    plan_response_work,
    starter_fingerprint,
)


class ResponseCacheTest(unittest.TestCase):
    def test_weights_fork_and_sweeper_and_velocity_bands(self):
        batter = {
            "player_id": "66606",
            "stuffStats": [
                {"stuff": "포크", "avg": 0.217, "total": 23},
                {"stuff": "스위퍼", "avg": 0.300, "total": 10},
            ],
            "velocityAvg": [
                {"label": "135~150", "avg": 0.280, "abs": 40},
                {"label": "150+", "avg": 0.333, "abs": 12},
            ],
        }
        starter = {
            "player_id": "SP1",
            "pitch_mix": [
                {"pitch_type": "포크", "usage": 0.60, "velocity_kph": 142.0},
                {"pitch_type": "스위퍼", "usage": 0.40, "velocity_kph": 151.0},
            ],
        }
        result = compute_player_response(batter, starter)
        self.assertAlmostEqual(result.pitch_avg, 0.2502, places=12)
        self.assertAlmostEqual(result.velocity_avg, 0.3012, places=12)
        self.assertEqual(result.pitch_types, ("스위퍼", "포크"))

    def test_reorder_reaggregates_without_recomputing_players(self):
        work = plan_response_work(
            final_player_ids=("P2", "P1"),
            added_player_ids=(),
            starter_changed=False,
            cached_player_ids=frozenset({"P1", "P2"}),
        )
        self.assertEqual(work.compute_player_ids, ())
        self.assertTrue(work.aggregate_team)

    def test_starter_change_recomputes_every_final_batter(self):
        work = plan_response_work(
            final_player_ids=("P1", "P2"),
            added_player_ids=(),
            starter_changed=True,
            cached_player_ids=frozenset({"P1", "P2"}),
        )
        self.assertEqual(work.compute_player_ids, ("P1", "P2"))
```

- [ ] **Step 2: Run tests and confirm failure**

Run: `.venv/bin/python -m unittest tests.pregame_pipeline.test_response -v`

Expected: import error for `response`.

- [ ] **Step 3: Implement deterministic response computation**

```python
# analysis_tools/pregame_pipeline/response.py
from dataclasses import asdict, dataclass
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from .prepared_cache import atomic_replace, canonical_json_bytes, read_strict_json


@dataclass(frozen=True)
class PlayerResponse:
    player_id: str
    pitch_avg: float
    velocity_avg: float
    pitch_opportunities: int
    velocity_opportunities: int
    pitch_types: tuple[str, ...]
    velocity_bands: tuple[str, ...]


@dataclass(frozen=True)
class ResponseWorkPlan:
    compute_player_ids: tuple[str, ...]
    aggregate_team: bool


def velocity_band(speed: float) -> str:
    if speed < 120:
        return "~120"
    if speed < 135:
        return "120~135"
    if speed < 150:
        return "135~150"
    return "150+"


def starter_fingerprint(starter_profile: dict[str, Any]) -> str:
    payload = {
        "player_id": starter_profile["player_id"],
        "pitch_mix": sorted(
            starter_profile["pitch_mix"],
            key=lambda row: (row["pitch_type"], row["velocity_kph"]),
        ),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def plan_response_work(
    *, final_player_ids, added_player_ids, starter_changed, cached_player_ids
):
    requested = (
        tuple(final_player_ids)
        if starter_changed
        else tuple(
            player_id
            for player_id in final_player_ids
            if player_id in set(added_player_ids) or player_id not in cached_player_ids
        )
    )
    return ResponseWorkPlan(requested, True)


def compute_player_response(batter, starter):
    stuff = {
        str(row["stuff"]): (float(row["avg"]), int(row["total"]))
        for row in batter.get("stuffStats", ())
    }
    velocity = {
        str(row["label"]): (float(row["avg"]), int(row["abs"]))
        for row in batter.get("velocityAvg", ())
    }
    pitch_sum = pitch_weight = velocity_sum = velocity_weight = 0.0
    used_pitch = set()
    used_velocity = set()
    for pitch in starter["pitch_mix"]:
        usage = float(pitch["usage"])
        if not math.isfinite(usage) or usage < 0:
            raise ValueError("starter pitch usage must be finite and nonnegative")
        pitch_type = str(pitch["pitch_type"])
        band = velocity_band(float(pitch["velocity_kph"]))
        if pitch_type in stuff:
            pitch_sum += usage * stuff[pitch_type][0]
            pitch_weight += usage
            used_pitch.add(pitch_type)
        if band in velocity:
            velocity_sum += usage * velocity[band][0]
            velocity_weight += usage
            used_velocity.add(band)
    if pitch_weight <= 0 or velocity_weight <= 0:
        raise ValueError("response coverage is empty")
    if any(stuff[label][1] <= 0 for label in used_pitch):
        raise ValueError("pitch response samples must be positive")
    if any(velocity[label][1] <= 0 for label in used_velocity):
        raise ValueError("velocity response samples must be positive")
    return PlayerResponse(
        player_id=str(batter["player_id"]),
        pitch_avg=pitch_sum / pitch_weight,
        velocity_avg=velocity_sum / velocity_weight,
        pitch_opportunities=sum(stuff[label][1] for label in used_pitch),
        velocity_opportunities=sum(velocity[label][1] for label in used_velocity),
        pitch_types=tuple(sorted(used_pitch)),
        velocity_bands=tuple(sorted(used_velocity)),
    )
```

`velocity_band` is the sole accepted velocity-label mapper; Visual rows outside its four canonical labels are ignored and an empty covered set raises the explicit coverage error.

- [ ] **Step 4: Implement content-addressed response storage and aggregation**

Add:

```python
def response_key(*, batter_id, starter_fingerprint, visual_source_hash):
    raw = f"{batter_id}\0{starter_fingerprint}\0{visual_source_hash}".encode()
    return hashlib.sha256(raw).hexdigest()


def aggregate_team_response(players, slots):
    ordered = [players[player_id] for _, player_id in sorted(slots.items())]
    top_six = ordered[:6]
    return {
        "all": {
            "pitch_avg": sum(row.pitch_avg for row in ordered) / len(ordered),
            "velocity_avg": sum(row.velocity_avg for row in ordered) / len(ordered),
        },
        "top_six": {
            "pitch_avg": sum(row.pitch_avg for row in top_six) / len(top_six),
            "velocity_avg": sum(row.velocity_avg for row in top_six) / len(top_six),
        },
    }
```

Add this storage surface, importing `atomic_replace`, `canonical_json_bytes`, and `read_strict_json` from `prepared_cache.py`:

```python
class ResponseCache:
    def __init__(self, root: Path):
        self.root = root

    def path_for(self, game_date: date, key: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("invalid response cache key")
        return (
            self.root / game_date.isoformat() / "prepared"
            / "responses" / f"{key}.json"
        )

    def write(self, game_date, key, response, *, source_hashes):
        payload = {
            "schema_version": "player-response.v1",
            "cache_key": key,
            "source_hashes": sorted(source_hashes),
            "response": asdict(response),
        }
        atomic_replace(self.path_for(game_date, key), canonical_json_bytes(payload))
        return self.path_for(game_date, key)

    def read(self, game_date, key):
        payload = read_strict_json(self.path_for(game_date, key))
        if payload.get("schema_version") != "player-response.v1":
            raise ValueError("response cache schema mismatch")
        if payload.get("cache_key") != key:
            raise ValueError("response cache key mismatch")
        row = payload["response"]
        return PlayerResponse(
            player_id=row["player_id"],
            pitch_avg=float(row["pitch_avg"]),
            velocity_avg=float(row["velocity_avg"]),
            pitch_opportunities=int(row["pitch_opportunities"]),
            velocity_opportunities=int(row["velocity_opportunities"]),
            pitch_types=tuple(row["pitch_types"]),
            velocity_bands=tuple(row["velocity_bands"]),
        )
```

Team aggregation uses lineup order for `top_six`; the nine-player overall mean includes every final player exactly once.

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_pipeline.test_response -v`

Expected: all response tests pass.

```bash
git add analysis_tools/pregame_pipeline/response.py tests/pregame_pipeline/test_response.py
git commit -m "feat: cache incremental batter starter responses"
```

---

### Task 5: Bullpen Ledger and Empty-Roster Fallback

**Files:**
- Create: `analysis_tools/pregame_pipeline/bullpen.py`
- Create: `tests/pregame_pipeline/test_bullpen.py`
- Modify: `tests/model_v2/test_daily_replay_bundle.py`

**Interfaces:**
- Consumes: normalized Naver record snapshots before target date, frozen bullpen role caches, optional current preview bullpen rows.
- Produces: `build_bullpen_ledger(record_paths, *, season, cutoff) -> dict`, `update_bullpen_ledger(existing, record_paths, *, cutoff) -> dict`, `write_bullpen_ledger(...) -> Path`, and `build_team_bullpen_profile(...) -> dict`.

- [ ] **Step 1: Write failing blank-field and fallback tests**

```python
# tests/pregame_pipeline/test_bullpen.py
import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.bullpen import (
    build_bullpen_ledger,
    build_team_bullpen_profile,
    update_bullpen_ledger,
)


class BullpenLedgerTest(unittest.TestCase):
    def test_blank_naver_numbers_do_not_abort_ledger(self):
        with TemporaryDirectory() as raw:
            path = Path(raw) / "20260722-HH-KIA" / "record.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"payload": {"result": {"recordData": {
                "pitchersBoxscore": {"away": [{
                    "name": "테스트", "pcode": "P1", "gameCount": "",
                    "s": "", "era": "", "bf": "12", "r": "",
                }], "home": []}
            }}}}), encoding="utf-8")
            ledger = build_bullpen_ledger(
                [path], season=2026, cutoff=date(2026, 7, 23)
            )
        self.assertEqual(ledger["pitchers"]["P1"]["recent_appearances"][0]["pitches"], 12)
        self.assertIsNone(ledger["pitchers"]["P1"]["season_era"])

    def test_empty_current_roster_uses_latest_official_team_roster(self):
        ledger = {
            "teams": {"HH": {"latest_roster_player_ids": ["P1"]}},
            "pitchers": {"P1": {
                "name": "마무리", "team_id": "HH", "appearances": 40,
                "saves": 18, "holds": 0, "source_tier": "S",
                "recent_appearances": [{"game_date": "2026-07-22", "pitches": 14}],
            }},
        }
        profile = build_team_bullpen_profile(
            team_id="HH", current_roster=[], ledger=ledger,
            effective_date=date(2026, 7, 22),
        )
        self.assertEqual(profile["roster_source"], "latest_official")
        self.assertEqual(profile["relievers"][0]["role_tier"], "core")

    def test_processed_game_is_not_parsed_again(self):
        with TemporaryDirectory() as raw:
            path = Path(raw) / "20260722-HH-KIA" / "record.json"
            path.parent.mkdir()
            path.write_text("not-json", encoding="utf-8")
            existing = {
                "schema_version": "bullpen-ledger.v1",
                "season": 2026,
                "through_date": "2026-07-22",
                "processed_game_ids": ["20260722-HH-KIA"],
                "source_notes": {},
                "teams": {},
                "pitchers": {},
            }
            updated = update_bullpen_ledger(
                existing, [path], cutoff=date(2026, 7, 23)
            )
        self.assertEqual(updated, existing)
```

- [ ] **Step 2: Run tests and confirm failure**

Run: `.venv/bin/python -m unittest tests.pregame_pipeline.test_bullpen -v`

Expected: import error for `bullpen`.

- [ ] **Step 3: Implement one-pass season ledger construction**

```python
# analysis_tools/pregame_pipeline/bullpen.py
def optional_nonnegative_int(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    parsed = int(value)
    if parsed < 0:
        raise ValueError("bullpen numeric field must be nonnegative")
    return parsed


def role_tier(source_tier):
    if source_tier in {"S", "A"}:
        return "core"
    if source_tier == "B":
        return "bridge"
    return "middle"


def build_bullpen_ledger(record_paths, *, season, cutoff):
    pitchers = {}
    teams = {}
    seen_games = set()
    for path in sorted(record_paths, key=lambda item: str(item)):
        game_id = path.parent.name
        match = re.match(
            r"^(?P<day>\d{8})-(?P<away>[A-Z0-9]+)-(?P<home>[A-Z0-9]+)",
            game_id,
        )
        if match is None or game_id in seen_games:
            continue
        game_day = datetime.strptime(match.group("day"), "%Y%m%d").date()
        if game_day.year != season or game_day >= cutoff:
            continue
        seen_games.add(game_id)
        payload = read_strict_json(path)
        record = payload.get("payload", payload).get("result", {}).get(
            "recordData", {}
        )
        boxes = record.get("pitchersBoxscore", {})
        for side, team_id in (
            ("away", match.group("away")),
            ("home", match.group("home")),
        ):
            roster = []
            for row in boxes.get(side, ()):
                player_id = str(row.get("pcode", "")).strip()
                if not player_id:
                    continue
                roster.append(player_id)
                item = pitchers.setdefault(player_id, {
                    "name": str(row.get("name", player_id)),
                    "team_id": team_id,
                    "appearances": 0,
                    "saves": 0,
                    "holds": 0,
                    "season_era": None,
                    "source_tier": "non_core",
                    "source_date": None,
                    "recent_appearances": [],
                })
                if item["source_date"] is None or game_day.isoformat() >= item["source_date"]:
                    appearances = optional_nonnegative_int(row.get("gameCount"))
                    saves = optional_nonnegative_int(row.get("s"))
                    holds = optional_nonnegative_int(row.get("hld"))
                    era = row.get("era")
                    item.update({
                        "name": str(row.get("name", item["name"])),
                        "team_id": team_id,
                        "appearances": appearances if appearances is not None else item["appearances"],
                        "saves": saves if saves is not None else item["saves"],
                        "holds": holds if holds is not None else item["holds"],
                        "season_era": (
                            float(era) if era not in (None, "") else item["season_era"]
                        ),
                        "source_date": game_day.isoformat(),
                    })
                pitches = optional_nonnegative_int(row.get("bf"))
                if pitches is not None and (cutoff - game_day).days <= 7:
                    item["recent_appearances"].append({
                        "game_date": game_day.isoformat(),
                        "pitches": pitches,
                        "runs": optional_nonnegative_int(row.get("r")) or 0,
                    })
            teams[team_id] = {
                "latest_roster_player_ids": roster,
                "roster_game_date": game_day.isoformat(),
            }
    for item in pitchers.values():
        item["recent_appearances"].sort(key=lambda row: row["game_date"])
        dates = [date.fromisoformat(row["game_date"]) for row in item["recent_appearances"]]
        item["consecutive_days"] = _trailing_consecutive_days(dates)
    return {
        "schema_version": "bullpen-ledger.v1",
        "season": season,
        "through_date": (cutoff - timedelta(days=1)).isoformat(),
        "processed_game_ids": sorted(seen_games),
        "source_notes": {
            "pitch_count_field": "Naver pitchersBoxscore.bf",
            "blank_numeric_policy": "null_at_collection_boundary",
        },
        "teams": teams,
        "pitchers": pitchers,
    }


def _trailing_consecutive_days(days):
    unique = sorted(set(days))
    if not unique:
        return 0
    count = 1
    for newer, older in zip(reversed(unique), reversed(unique[:-1])):
        if newer - older != timedelta(days=1):
            break
        count += 1
    return count


def update_bullpen_ledger(existing, record_paths, *, cutoff):
    processed = set(existing.get("processed_game_ids", ()))
    new_paths = tuple(
        path for path in record_paths if path.parent.name not in processed
    )
    if not new_paths:
        return copy.deepcopy(existing)
    delta = build_bullpen_ledger(
        new_paths, season=int(existing["season"]), cutoff=cutoff
    )
    return _merge_ledgers(existing, delta)


def _merge_ledgers(existing, delta):
    merged = copy.deepcopy(existing)
    merged["through_date"] = max(
        existing["through_date"], delta["through_date"]
    )
    merged["processed_game_ids"] = sorted(
        set(existing.get("processed_game_ids", ()))
        | set(delta.get("processed_game_ids", ()))
    )
    for team_id, row in delta["teams"].items():
        previous = merged["teams"].get(team_id)
        if previous is None or row["roster_game_date"] >= previous["roster_game_date"]:
            merged["teams"][team_id] = copy.deepcopy(row)
    for player_id, row in delta["pitchers"].items():
        previous = merged["pitchers"].get(player_id)
        if previous is None:
            merged["pitchers"][player_id] = copy.deepcopy(row)
            continue
        recent = {
            appearance["game_date"]: appearance
            for appearance in (
                *previous.get("recent_appearances", ()),
                *row.get("recent_appearances", ()),
            )
        }
        if (row.get("source_date") or "") >= (previous.get("source_date") or ""):
            replacement = copy.deepcopy(row)
        else:
            replacement = copy.deepcopy(previous)
        replacement["recent_appearances"] = [
            recent[key] for key in sorted(recent)
        ]
        replacement["consecutive_days"] = _trailing_consecutive_days(
            [date.fromisoformat(key) for key in recent]
        )
        merged["pitchers"][player_id] = replacement
    return merged
```

Add imports for `copy`, `date`, `datetime`, `timedelta`, `re`, and `read_strict_json`. The resulting contract is:

```json
{
  "schema_version": "bullpen-ledger.v1",
  "season": 2026,
  "through_date": "2026-07-22",
  "processed_game_ids": [],
  "teams": {},
  "pitchers": {}
}
```

- [ ] **Step 4: Implement create-once ledger persistence and profile fallback**

```python
def write_bullpen_ledger(repo_root, ledger):
    path = (
        Path(repo_root) / "cache" / "pregame" / "shared"
        / f"bullpen-ledger-{int(ledger['season'])}.json"
    )
    atomic_replace(path, canonical_json_bytes(ledger))
    return path


def build_team_bullpen_profile(
    *, team_id, current_roster, ledger, effective_date
):
    if current_roster:
        player_ids = tuple(str(row["player_id"]) for row in current_roster)
        roster_source = "current_preview"
    else:
        player_ids = tuple(
            ledger["teams"].get(team_id, {}).get(
                "latest_roster_player_ids", ()
            )
        )
        roster_source = "latest_official"
    relievers = []
    for player_id in player_ids:
        sample = ledger["pitchers"].get(player_id)
        if sample is None:
            continue
        source_tier = sample.get("source_tier", "non_core")
        relievers.append({
            "player_id": player_id,
            "name": sample["name"],
            "role_tier": role_tier(source_tier),
            "source_tier": source_tier,
            "appearances": sample["appearances"],
            "save_opportunities": sample["saves"],
            "holds": sample["holds"],
            "season_era": sample["season_era"],
            "recent_appearances": list(sample["recent_appearances"]),
            "consecutive_days": int(sample.get("consecutive_days", 0)),
        })
    if not relievers:
        raise ValueError(f"bullpen evidence unavailable: {team_id}")
    return {
        "team_id": team_id,
        "effective_date": effective_date.isoformat(),
        "roster_source": roster_source,
        "roster_size": len(relievers),
        "relievers": relievers,
    }


def merge_role_evidence(ledger, roles_by_player_id):
    merged = copy.deepcopy(ledger)
    for player_id, role in roles_by_player_id.items():
        pitcher = merged["pitchers"].get(str(player_id))
        if pitcher is None:
            continue
        pitcher["source_tier"] = str(role.get("tier", "non_core"))
        holds = optional_nonnegative_int(role.get("holds", role.get("hld")))
        if holds is not None:
            pitcher["holds"] = holds
    return merged
```

Import `copy`, `Path`, `atomic_replace`, and `canonical_json_bytes`. Call `merge_role_evidence` before profile construction; do not infer core status from a pitcher's name.

- [ ] **Step 5: Redirect the compatibility helper and run tests**

Change `tools/build_daily_v2_bundle.py::index_naver_pitcher_history` to call the new ledger parser and adapt its return shape only for legacy callers. Update `tests/model_v2/test_daily_replay_bundle.py` so blank strings are included in its Naver fixture and no exception is expected.

Run:

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_bullpen tests.model_v2.test_daily_replay_bundle -v
```

Expected: all bullpen and compatibility tests pass.

```bash
git add analysis_tools/pregame_pipeline/bullpen.py tests/pregame_pipeline/test_bullpen.py tools/build_daily_v2_bundle.py tests/model_v2/test_daily_replay_bundle.py
git commit -m "feat: add durable bullpen usage ledger"
```

---

### Task 6: Date-Independent Frozen Bundle and V1 Validation Boundary

**Files:**
- Create: `analysis_tools/pregame_pipeline/bundle.py`
- Create: `analysis_tools/pregame_pipeline/v1_adapter.py`
- Create: `tests/pregame_pipeline/support.py`
- Create: `tests/pregame_pipeline/test_bundle.py`
- Create: `tests/pregame_pipeline/test_v1_adapter.py`
- Modify: `tools/build_daily_v2_bundle.py`

**Interfaces:**
- Consumes: canonical FINAL slate, selected source records, prepared indexes, response cache, `data/fitted/v2-initial.json`, and optional directory of existing `v1-shadow-input.v1`/capture files.
- Produces: `build_frozen_bundle(inputs, output_root) -> FrozenBundle`, `load_v1_root(root, *, game_ids, frozen_input_hash) -> V1InputSet`, and a manifest accepted by `project_live_slate`.

- [ ] **Step 1: Write failing tests that prove dates are not hardcoded**

```python
# tests/pregame_pipeline/test_bundle.py
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.bundle import build_frozen_bundle


class FrozenBundleTest(unittest.TestCase):
    def test_builds_from_supplied_sources_without_20260721_paths(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            result = build_frozen_bundle(
                inputs=make_minimal_bundle_inputs("2026-08-01", root),
                output_root=root / "bundle",
            )
            manifest_text = result.manifest_path.read_text(encoding="utf-8")
            self.assertIn('"game_date":"2026-08-01"', manifest_text)
            self.assertNotIn("2026-07-21", manifest_text)
            self.assertEqual(result.game_count, 1)

```

Create `tests/pregame_pipeline/support.py` and implement `make_minimal_bundle_inputs` by importing `final_lineup`, `hitter_profiles`, `starter_profile`, `bullpen_profile`, `batting_cycle`, and `visual_players` from `tests.model_v2.live_test_support`. Map those stable builders into `FrozenBundleInputs`:

```python
def make_minimal_bundle_inputs(game_date, root):
    game_id = game_date.replace("-", "") + "-AWAY-HOME"
    captured_at = datetime.fromisoformat(f"{game_date}T16:00:00+09:00")
    away_players = tuple(
        CanonicalPlayer(
            row["slot"], row["player_id"], row["name"], row.get("position", "UNK")
        )
        for row in final_lineup("AWAY")["players"]
    )
    home_players = tuple(
        CanonicalPlayer(
            row["slot"], row["player_id"], row["name"], row.get("position", "UNK")
        )
        for row in final_lineup("HOME")["players"]
    )
    slate = CanonicalSlate(
        date.fromisoformat(game_date),
        "FINAL",
        captured_at,
        (CanonicalGame(
            game_id,
            CanonicalTeamLineup("AWAY", "Away", True, away_players),
            CanonicalTeamLineup("HOME", "Home", True, home_players),
            CanonicalStarter("AWAY-SP", "Away Starter", "R"),
            CanonicalStarter("HOME-SP", "Home Starter", "L"),
            datetime.fromisoformat(f"{game_date}T18:30:00+09:00"),
            "JAMSIL",
        ),),
    )
    return FrozenBundleInputs(
        final_slate=slate,
        hitter_profiles={
            row["player_id"]: row
            for team in (
                hitter_profiles(team_id="AWAY"),
                hitter_profiles(team_id="HOME"),
            )
            for row in team["players"]
        },
        starter_profiles={
            "AWAY-SP": starter_profile("AWAY"),
            "HOME-SP": starter_profile("HOME"),
        },
        bullpen_profiles={
            "AWAY": bullpen_profile("AWAY"),
            "HOME": bullpen_profile("HOME"),
        },
        batting_cycles={
            "AWAY": batting_cycle("AWAY"),
            "HOME": batting_cycle("HOME"),
        },
        visual_responses=_player_response_map(
            visual_players(team_id="AWAY"),
            visual_players(team_id="HOME"),
        ),
        contexts={game_id: {
            "venue_id": "JAMSIL",
            "first_pitch": f"{game_date}T18:30:00+09:00",
        }},
        thresholds={game_id: {
            "full_game_total": 8.5,
            "first_five_total": 4.5,
            "full_game_handicap": {"team_id": "HOME", "line": -1.5},
            "side": {"team_id": "HOME"},
        }},
        source_records=source_records(captured_at),
        fitted_path=write_artifact(
            Path(root) / "fitted.json", fitted_artifact()
        ),
    )
```

Define `_player_response_map` by converting each stable Visual test player into `PlayerResponse` with the single pitch/velocity row and its opportunity count. Define `source_records(captured_at)` as five `SourceRecord` values named `final`, `baseball-evidence`, `visual-response`, `game-context`, and `market-thresholds`, each using a distinct deterministic SHA-256. Import `write_artifact` and `fitted_artifact` from `tests.model_v2.live_test_support`.

- [ ] **Step 2: Write failing V1 boundary tests**

```python
# tests/pregame_pipeline/test_v1_adapter.py
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.v1_adapter import load_v1_root


class V1AdapterTest(unittest.TestCase):
    def test_missing_v1_is_reported_without_synthesizing_a_pick(self):
        with TemporaryDirectory() as raw:
            result = load_v1_root(
                Path(raw),
                game_ids=("20260723-NC-LG",),
                frozen_input_hash="sha256:" + "a" * 64,
            )
        self.assertEqual(result.available_game_ids, ())
        self.assertEqual(result.missing_game_ids, ("20260723-NC-LG",))

    def test_rejects_capture_bound_to_another_frozen_input(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            write_valid_v1_fixture(
                root, game_id="20260723-NC-LG",
                frozen_input_hash="sha256:" + "b" * 64,
            )
            with self.assertRaisesRegex(ValueError, "frozen input hash mismatch"):
                load_v1_root(
                    root,
                    game_ids=("20260723-NC-LG",),
                    frozen_input_hash="sha256:" + "a" * 64,
                )
```

Implement `write_valid_v1_fixture` by loading `tests/fixtures/model_v2/v1_categorical_output.json`, replacing `game_id`, setting `scheduled_first_pitch` to `2026-07-23T18:30:00+09:00`, setting `generated_at` to `2026-07-23T17:00:00+09:00`, setting `artifact_store.stored_at` to `2026-07-23T17:00:05+09:00`, assigning the supplied hash to `narrative.source_hash`, and writing canonical JSON under `<root>/<game_id>.json`. This keeps the existing `v1-shadow-input.v1` contract and does not create a new pick schema.

- [ ] **Step 3: Run tests and confirm failure**

Run:

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_bundle tests.pregame_pipeline.test_v1_adapter -v
```

Expected: import errors for `bundle` and `v1_adapter`.

- [ ] **Step 4: Generalize bundle construction**

Define these public value objects:

```python
@dataclass(frozen=True)
class FrozenBundleInputs:
    final_slate: CanonicalSlate
    hitter_profiles: dict[str, dict[str, Any]]
    starter_profiles: dict[str, dict[str, Any]]
    bullpen_profiles: dict[str, dict[str, Any]]
    batting_cycles: dict[str, dict[str, Any]]
    visual_responses: dict[str, PlayerResponse]
    contexts: dict[str, dict[str, Any]]
    thresholds: dict[str, dict[str, Any]]
    source_records: tuple[SourceRecord, ...]
    fitted_path: Path


@dataclass(frozen=True)
class FrozenBundle:
    root: Path
    manifest_path: Path
    frozen_input_hash: str
    game_count: int
```

Move the reusable transformations from `tools/build_daily_v2_bundle.py` into `bundle.py`: innings conversion, hitter stabilization, starter profile mapping, batting-cycle scope, game context, thresholds, and the five V2 input payloads. Every source path and `statistics_through` value must come from `FrozenBundleInputs`; no date literal may appear in production code.

Each `contexts[game_id]` mapping contains `park_factor`, `roof_state`, optional weather, and team-keyed defense/catcher evidence. Copy those fields into the V2 baseball/context input without changing weights; when one component is absent, append its exact key to the game's `data_quality.missing_context` list.

Write `final-snapshot.json`, `baseball-evidence.json`, `visual-response.json`, `game-context.json`, `thresholds.json`, `manifest.json`, and `SHA256SUMS` with canonical JSON bytes. Define `frozen_input_hash` as the SHA-256 of the sorted `(filename, file_sha256)` pairs excluding `manifest.json` and `SHA256SUMS`.

- [ ] **Step 5: Implement the V1 file-backed adapter**

```python
@dataclass(frozen=True)
class V1InputSet:
    root: Path
    available_game_ids: tuple[str, ...]
    missing_game_ids: tuple[str, ...]


def load_v1_root(root, *, game_ids, frozen_input_hash):
    available = []
    missing = []
    for game_id in game_ids:
        path = _single_v1_candidate(root, game_id)
        if path is None:
            missing.append(game_id)
            continue
        payload = validate_v1_for_comparison(read_strict_json(path))
        if payload["narrative"]["source_hash"] != frozen_input_hash:
            raise ValueError(f"{game_id}: frozen input hash mismatch")
        available.append(game_id)
    return V1InputSet(Path(root), tuple(available), tuple(missing))


def _single_v1_candidate(root, game_id):
    root = Path(root).resolve(strict=True)
    candidates = [root / f"{game_id}.json", *root.glob(f"*/{game_id}.json")]
    existing = []
    for candidate in candidates:
        if not candidate.exists():
            continue
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("V1 input escapes V1 root")
        existing.append(resolved)
    unique = tuple(dict.fromkeys(existing))
    if len(unique) > 1:
        raise ValueError(f"multiple V1 inputs exist: {game_id}")
    return unique[0] if unique else None
```

Import `read_strict_json` from `prepared_cache.py` and use it in place of `_read_strict_json` in the snippet. This adapter validates existing V1 output only. It must never infer a side, run line, total, first-five pick, score, or priority. Missing V1 produces a structured `v1_input_required` state so Codex can create the normal analysis from the generated frozen packet before publication.

- [ ] **Step 6: Convert the old script to a compatibility wrapper**

Keep its CLI arguments, but replace `build_bundle` with a call into the new source-selection and bundle APIs. Add a deprecation message to stderr that names `tools/pregame_pipeline.py finalize`. Preserve imports used by `tests/model_v2/test_daily_replay_bundle.py`.

- [ ] **Step 7: Run tests and commit**

Run:

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_bundle tests.pregame_pipeline.test_v1_adapter tests.model_v2.test_daily_replay_bundle -v
```

Expected: all tests pass.

```bash
git add analysis_tools/pregame_pipeline/bundle.py analysis_tools/pregame_pipeline/v1_adapter.py tests/pregame_pipeline/test_bundle.py tests/pregame_pipeline/test_v1_adapter.py tools/build_daily_v2_bundle.py
git commit -m "feat: build date-independent frozen pregame bundles"
```

---

### Task 7: Orchestrator, Targeted Refresh, and V2 Execution

**Files:**
- Create: `analysis_tools/pregame_pipeline/orchestrator.py`
- Create: `tests/pregame_pipeline/test_orchestrator.py`

**Interfaces:**
- Consumes: repository root, date, lineup path, optional V1 root, fitted/config paths, and existing source adapters.
- Produces: `prepare_day(options) -> PipelineRun` and `finalize_day(options) -> PipelineRun`.

- [ ] **Step 1: Write failing per-game isolation and market-only invalidation tests**

```python
# tests/pregame_pipeline/test_orchestrator.py
import unittest

from analysis_tools.pregame_pipeline.orchestrator import finalize_day


class OrchestratorTest(unittest.TestCase):
    def test_one_game_identity_failure_does_not_block_other_game(self):
        result = finalize_day(make_options(
            fixture="one-invalid-one-valid", verify_full_recompute=False
        ))
        self.assertEqual(result.counts, {"completed": 1, "blocked": 1, "partial": 0})
        self.assertEqual(result.games["20260723-NC-LG"]["status"], "completed")
        self.assertEqual(result.games["20260723-HH-KIA"]["status"], "blocked")

    def test_market_only_delta_reuses_baseball_projection(self):
        first = finalize_day(make_options(fixture="market-v1"))
        second = finalize_day(make_options(fixture="market-v2"))
        self.assertEqual(first.baseball_hashes, second.baseball_hashes)
        self.assertNotEqual(first.threshold_hashes, second.threshold_hashes)
        self.assertEqual(second.metrics["v2_baseball_recomputes"], 0)
```

- [ ] **Step 2: Run tests and confirm failure**

Run:

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_orchestrator -v
```

Expected: import error for `orchestrator`.

- [ ] **Step 3: Implement stage timing and targeted refresh contracts**

```python
@dataclass(frozen=True)
class PipelineOptions:
    repository_root: Path
    game_date: date
    lineup_path: Path | None
    expected_lineup_path: Path | None
    v1_root: Path | None
    fitted_path: Path
    config_path: Path
    verify_full_recompute: bool
    max_cold_seconds: float = 300.0


@dataclass(frozen=True)
class RefreshResult:
    records: tuple[SourceRecord, ...]
    issues: tuple[PipelineIssue, ...]


@dataclass(frozen=True)
class RefreshRequest:
    source_kind: str
    game_ids: tuple[str, ...]
    player_ids: tuple[str, ...]


@dataclass(frozen=True)
class PipelineRun:
    status: str
    run_id: str
    game_date: date
    staging_root: Path
    games: dict[str, dict[str, Any]]
    counts: dict[str, int]
    metrics: dict[str, Any]
    parity: dict[str, Any]
    baseball_hashes: dict[str, str]
    threshold_hashes: dict[str, str]
    v2_counts: dict[str, int]
    hitter_count: int


class TargetedRefresher(Protocol):
    def refresh(
        self,
        *,
        source_kind: str,
        game_ids: tuple[str, ...],
        player_ids: tuple[str, ...],
    ) -> RefreshResult:
        ...
```

Implement `DefaultTargetedRefresher.refresh` with these branches:

1. Naver calls existing `NaverSourceAdapter.cache_date_result`.
2. Market calls existing `fetch_or_load_market_lines` once for the requested date.
3. Statiz or Visual Baseball cache misses return a `PipelineIssue` with `retry="operator_source_session"` and affect only the listed players/games; they do not launch 72 browser pages.

Use this result shape for branch 3:

```python
return RefreshResult(
    records=(),
    issues=tuple(
        PipelineIssue(
            stage=f"{source_kind}_delta",
            game_id=game_id,
            player_id=player_id,
            reason="player_cache_miss",
            retry="operator_source_session",
            quality_impact=f"partial_{source_kind}_player",
        )
        for game_id in game_ids
        for player_id in player_ids or (None,)
    ),
)
```

Wrap each stage with:

```python
@contextmanager
def measured_stage(metrics, name, clock=time.perf_counter):
    started_at = datetime.now(KST).isoformat(timespec="milliseconds")
    started = clock()
    row = {"name": name, "started_at": started_at, "status": "running"}
    metrics.setdefault("stages", []).append(row)
    try:
        yield row
    except Exception:
        row["status"] = "failed"
        raise
    else:
        row["status"] = "completed"
    finally:
        row["elapsed_seconds"] = round(clock() - started, 6)
        row["ended_at"] = datetime.now(KST).isoformat(timespec="milliseconds")
```

The metrics root also carries `cache`, `targeted_refreshes`, `lineup_deltas`, `v1_seconds`, `v2_seconds`, `parity`, and `limitations`.

Enforce the cold-path deadline and two-attempt policy with:

```python
def refresh_with_budget(
    refresher, request, *, deadline, clock=time.perf_counter
):
    last = RefreshResult((), ())
    for attempt in (1, 2):
        if clock() >= deadline:
            return RefreshResult(last.records, (
                *last.issues,
                PipelineIssue(
                    stage=f"{request.source_kind}_delta",
                    reason="cold_path_deadline_exceeded",
                    retry="none",
                    quality_impact=f"partial_{request.source_kind}",
                ),
            ))
        last = refresher.refresh(
            source_kind=request.source_kind,
            game_ids=request.game_ids,
            player_ids=request.player_ids,
        )
        if last.records or not last.issues:
            return last
    return RefreshResult(
        last.records,
        tuple(replace(issue, retry="none") for issue in last.issues),
    )
```

Set `deadline = time.perf_counter() + options.max_cold_seconds` once at finalize start. Never extend it after a retry.

- [ ] **Step 4: Implement prepare and finalize orchestration**

`prepare_day` performs:

```python
stages = (
    "discover_sources",
    "normalize_expected_lineups",
    "build_player_index",
    "build_starter_index",
    "update_bullpen_ledger",
    "prepare_market",
    "prepare_expected_responses",
    "write_prepared_state",
)
```

Within each stage, collect `PipelineIssue` values instead of raising for a game-scoped source miss. Raise only for slate-wide contract errors such as wrong date, invalid phase, unsafe paths, fitted-contract mismatch, or a captured timestamp at/after first pitch.

`finalize_day` performs:

```python
stages = (
    "normalize_final_lineups",
    "validate_identities",
    "calculate_delta",
    "targeted_refresh",
    "calculate_responses",
    "assemble_frozen_bundle",
    "project_v2",
    "verify_parity",
    "write_analysis_packet",
)
```

Load `starter-index.json` before final normalization and pass its game-keyed `away_starter`/`home_starter` mappings through `starter_fallbacks`. A missing or changed confirmed starter remains an identity/delta event; the fallback exists only because the confirmed-lineup graphic/JSON may contain batting orders without repeating already confirmed starters.

Call the existing API exactly as:

```python
v2_result = project_live_slate(
    manifest_path=bundle.manifest_path,
    fitted_path=options.fitted_path,
    config_path=options.config_path,
    repository_root=options.repository_root,
    mode="prospective",
    output_root=staging_root / "v2-output",
    report_root=staging_root / "v2-reports",
    v1_root=options.v1_root,
    shadow_start_path=None,
)
```

When the frozen baseball input hash matches a prepared V2 artifact and only the threshold hash changed, skip `project_live_slate` and call the existing pure translator:

```python
from analysis_tools.model_v2.market import translate_thresholds


def reprice_cached_v2_game(
    cached_artifact, thresholds, *, priority_policy, priority_context
):
    artifact = copy.deepcopy(cached_artifact)
    artifact["market_evaluation"] = translate_thresholds(
        artifact["baseball_projection"],
        thresholds,
        priority_policy=priority_policy,
        priority_context=priority_context,
    )
    artifact["market_evaluation"]["threshold_snapshot"] = thresholds
    artifact["provenance"]["threshold_hash"] = canonical_json_hash(thresholds)
    artifact["artifact_hash"] = canonical_json_hash({
        key: value for key, value in artifact.items() if key != "artifact_hash"
    })
    return artifact
```

Persist prepared V2 artifacts by `baseball_input_hash`. Increment `metrics["v2_baseball_recomputes"]` only when `project_live_slate` is called; a translation-only run leaves it at zero and records `metrics["v2_market_retranslations"]`.

Generate `analysis-packet.json` and `analysis-packet.md` from the same frozen hashes. They must contain confirmed lineups, starter pitch mixes, every hitter response, all/top-six aggregates, batting cycles, bullpen rows with actual dates, market thresholds, V2 output, data limitations, and the exact `frozen_input_hash` that V1 captures must cite.

- [ ] **Step 5: Implement full-recompute parity**

When `verify_full_recompute=True`, build a second bundle in a distinct temporary directory without reading response aggregates or prior frozen bundles. Compare:

```python
def compare_incremental_full(incremental, full):
    assert incremental.lineup_identity == full.lineup_identity
    assert incremental.source_hashes == full.source_hashes
    for game_id in incremental.response:
        for side in ("away", "home"):
            for scope in ("all", "top_six"):
                for metric in ("pitch_avg", "velocity_avg"):
                    left = incremental.response[game_id][side][scope][metric]
                    right = full.response[game_id][side][scope][metric]
                    if abs(left - right) > 1e-9:
                        raise ValueError(
                            f"parity mismatch: {game_id} {side} {scope} {metric}"
                        )
    assert incremental.v2_input_hashes == full.v2_input_hashes
    assert incremental.v2_projection_hashes == full.v2_projection_hashes
```

Parity failure prevents FINAL publication and leaves the staging run available for inspection.

The first five successful FINAL slates force this branch even when the CLI flag is absent. Persist:

```json
{
  "schema_version": "pregame-parity-state.v1",
  "passed_final_dates": []
}
```

at `cache/pregame/shared/parity-state.json`. Compute `effective_verify = options.verify_full_recompute or len(passed_final_dates) < 5`; append a date only after a successful parity comparison and write the state with `atomic_replace`. Re-running the same date must not increment the count.

- [ ] **Step 6: Run tests and commit**

Run:

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_orchestrator tests.model_v2.test_live_pipeline -v
```

Expected: all tests pass.

```bash
git add analysis_tools/pregame_pipeline/orchestrator.py tests/pregame_pipeline/test_orchestrator.py
git commit -m "feat: orchestrate incremental pregame runs"
```

---

### Task 8: Atomic Publication and Command-Line Interface

**Files:**
- Create: `analysis_tools/pregame_pipeline/publisher.py`
- Create: `analysis_tools/pregame_pipeline/cli.py`
- Create: `tools/pregame_pipeline.py`
- Create: `tests/pregame_pipeline/test_publisher.py`
- Create: `tests/pregame_pipeline/test_cli.py`

**Interfaces:**
- Consumes: `PipelineRun`, validated V1 root, fitted/config paths, and repository root.
- Produces: `publish_day(options) -> PublishedRun`, `publish_run(run, *, repository_root) -> PublishedRun`, `verify_checksums(root) -> bool`, and CLI subcommands `prepare`, `finalize`, and `publish`.

- [ ] **Step 1: Write failing publication and CLI tests**

```python
# tests/pregame_pipeline/test_publisher.py
class PublisherTest(unittest.TestCase):
    def test_final_marker_is_written_last_and_conflicts_are_not_overwritten(self):
        published = publish_run(self.fixture_run())
        self.assertTrue((published.root / "FINALIZED").is_file())
        self.assertTrue(verify_checksums(published.root))
        with self.assertRaisesRegex(FileExistsError, "immutable FINAL output differs"):
            publish_run(self.fixture_run(changed=True))
```

```python
# tests/pregame_pipeline/test_cli.py
class PregamePipelineCliTest(unittest.TestCase):
    def test_finalize_json_summary_names_missing_v1_without_claiming_final(self):
        result = run_cli_fixture("finalize", include_v1=False)
        self.assertEqual(result.returncode, 3)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "v1_input_required")
        self.assertIn("analysis_packet", payload)
```

- [ ] **Step 2: Run tests and confirm failure**

Run:

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_publisher tests.pregame_pipeline.test_cli -v
```

Expected: import errors for `publisher` and the CLI entry point.

- [ ] **Step 3: Implement atomic publication**

Define:

```python
@dataclass(frozen=True)
class PublishedRun:
    root: Path
    run_id: str
    checksums: dict[str, str]


@dataclass(frozen=True)
class PublishOptions:
    repository_root: Path
    game_date: date
    run_id: str
    v1_root: Path
    fitted_path: Path
    config_path: Path
```

`publish_day` requires all V1 game IDs to pass `load_v1_root`, copies the validated V1 captures into the staging run, reruns V2 with `v1_root`, renders `final-review.md` by joining the validated V1 narrative/product sections with the generated evidence tables and V2 supplement, and creates:

```text
data/pregame/YYYY-MM-DD/
  final-snapshot.json
  final-review.md
  v2-prospective-supplement.md
  pipeline-run.json
  SHA256SUMS
  sources/
  derived/
  v2-input/
  FINALIZED
```

Use these create-once primitives:

```python
def _checksums_for(root):
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and path.name not in {"SHA256SUMS", "FINALIZED"}
    }


def _checksum_bytes(checksums):
    return "".join(
        f"{digest}  {name}\n" for name, digest in sorted(checksums.items())
    ).encode("ascii")


def verify_checksums(root):
    root = Path(root)
    if not (root / "FINALIZED").is_file():
        return False
    declared = {}
    for line in (root / "SHA256SUMS").read_text(encoding="ascii").splitlines():
        digest, name = line.split("  ", 1)
        declared[name] = digest
    return declared == _checksums_for(root)


def publish_run(run, *, repository_root):
    destination = (
        Path(repository_root) / "data" / "pregame" / run.game_date.isoformat()
    )
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    temporary = parent / f".{run.game_date.isoformat()}.{run.run_id}.tmp"
    if temporary.exists():
        raise FileExistsError(f"staging publication exists: {temporary}")
    shutil.copytree(run.staging_root, temporary)
    checksums = _checksums_for(temporary)
    atomic_replace(temporary / "SHA256SUMS", _checksum_bytes(checksums))
    atomic_replace(
        temporary / "FINALIZED",
        canonical_json_bytes({
            "schema_version": "pregame-final-marker.v1",
            "run_id": run.run_id,
            "game_date": run.game_date.isoformat(),
        }),
    )
    _fsync_tree(temporary)
    if destination.exists():
        if verify_checksums(destination) and _checksums_for(destination) == checksums:
            shutil.rmtree(temporary)
            return PublishedRun(destination, run.run_id, checksums)
        raise FileExistsError("immutable FINAL output differs")
    os.rename(temporary, destination)
    _fsync_directory(parent)
    return PublishedRun(destination, run.run_id, checksums)
```

Implement `_fsync_tree` by fsyncing every regular file and each directory bottom-up, and `_fsync_directory` with `os.open(path, os.O_RDONLY | os.O_DIRECTORY)`, `os.fsync`, and `os.close`. Reject symlinks anywhere in `run.staging_root` before `shutil.copytree`.

Build under `data/pregame/.YYYY-MM-DD.<run-hash>.tmp`, fsync files and directories, write `SHA256SUMS`, write `FINALIZED` last, then rename the directory to the final date path. If the final path exists, return success only when every checksum matches; otherwise raise `FileExistsError` and retain the staging run.

- [ ] **Step 4: Implement the CLI**

```python
# tools/pregame_pipeline.py
#!/usr/bin/env python3
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analysis_tools.pregame_pipeline.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
```

The parser supports:

```text
prepare  --date --expected-lineups --repo --fitted --config
finalize --date --lineups --expected-lineups --repo --fitted --config [--v1-root] [--verify-full-recompute]
publish  --date --run-id --v1-root --repo --fitted --config
```

Print one compact JSON object to stdout. Exit codes: `0` complete, `2` invalid arguments/contracts, `3` V1 input required, `4` parity failure, `5` all games blocked.

- [ ] **Step 5: Run tests and commit**

Run:

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_publisher tests.pregame_pipeline.test_cli -v
```

Expected: all publication and CLI tests pass.

```bash
git add analysis_tools/pregame_pipeline/publisher.py analysis_tools/pregame_pipeline/cli.py tools/pregame_pipeline.py tests/pregame_pipeline/test_publisher.py tests/pregame_pipeline/test_cli.py
git commit -m "feat: publish immutable pregame runs"
```

---

### Task 9: July 23 Golden Parity, Performance Gate, Documentation, and Full Regression

**Files:**
- Create: `tests/pregame_pipeline/fixtures/2026-07-23/fixture-manifest.json`
- Create: `tests/pregame_pipeline/fixtures/2026-07-23/lineups.json`
- Create: `tests/pregame_pipeline/fixtures/2026-07-23/baseball-evidence.json`
- Create: `tests/pregame_pipeline/fixtures/2026-07-23/visual-response.json`
- Create: `tests/pregame_pipeline/fixtures/2026-07-23/game-context.json`
- Create: `tests/pregame_pipeline/fixtures/2026-07-23/thresholds.json`
- Create: `tests/pregame_pipeline/test_golden_20260723.py`
- Create: `tests/pregame_pipeline/test_performance.py`
- Create: `docs/pregame-pipeline.md`
- Modify: `analysis_tools/pregame_pipeline/__init__.py`

**Interfaces:**
- Consumes: minimal checked-in fixture slices derived from the 2026-07-23 frozen source hashes.
- Produces: reproducible four-game parity evidence, local warm performance evidence, and operator instructions.

- [ ] **Step 1: Create a bounded fixture manifest**

The fixture manifest records the original source hashes and points to compact JSON fixture files containing only the four played games and 72 confirmed hitters. Do not copy browser cookies, session tokens, full raw pages, or unrelated daily caches.

```json
{
  "schema_version": "pregame-golden-fixture.v1",
  "game_date": "2026-07-23",
  "excluded_games": [
    {
      "game_id": "20260723-OB-KT",
      "reason": "officially_cancelled_before_final_snapshot"
    }
  ],
  "expected_game_ids": [
    "20260723-HH-KIA",
    "20260723-NC-LG",
    "20260723-SS-WO",
    "20260723-SSG-LT"
  ],
  "expected_hitter_count": 72,
  "source_hashes": {
    "confirmed_lineups": "sha256:872515ed13145f5e0ef696b7a3617a94e6f375e57359e20491bf86faa9d4059c",
    "market_lines": "sha256:ff17eecded9eaf8cb695ef6201419d0491851a575345e4c3340df5fe1010a6be",
    "visual_policy": "sha256:44bca0335ac121aa902846cb7df5a95d6617b3c7ae05b6b386a4bfe2f4b6ecae",
    "v2_baseball_evidence": "sha256:af63c0b3fcba00ddbcc210a601ed1ed0e8c5ca8664c0003be22f68585aab1e4c",
    "v2_visual_response": "sha256:5592d990712311c9dc17e80be939101ccc8fdb10efa5e0a9b6ec53177f6bdfb6",
    "v2_game_context": "sha256:26ef352b147f51e505b576d076e1a86609126ceebf154bce76c63e45a06af7c0",
    "v2_thresholds": "sha256:5e6e5aa4eb1096fe392a7a27997ee53e8800ab2b3700c9fe5767410a75c49bad"
  }
}
```

Derive the compact fixture files from the listed frozen inputs and verify every compact record still cites the corresponding original source hash. The five fixture payloads contain only the played games and referenced players; they exclude browser state and unreferenced daily rows.

- [ ] **Step 2: Write the golden integration test**

```python
# tests/pregame_pipeline/test_golden_20260723.py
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
```

- [ ] **Step 3: Write deterministic local performance tests**

```python
# tests/pregame_pipeline/test_performance.py
import time


class PregamePerformanceTest(unittest.TestCase):
    def test_warm_fixture_finalize_is_under_fifteen_seconds(self):
        warm_golden_cache()
        started = time.perf_counter()
        result = run_golden_fixture(
            "2026-07-23", verify_full_recompute=False
        )
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 15.0)
        self.assertEqual(result.metrics["visual_player_recomputes"], 0)

    def test_market_only_change_skips_baseball_work(self):
        baseline = run_golden_fixture("2026-07-23")
        changed = run_golden_fixture("2026-07-23", market_total_delta=0.5)
        self.assertEqual(baseline.baseball_hashes, changed.baseball_hashes)
        self.assertEqual(changed.metrics["visual_player_recomputes"], 0)
        self.assertEqual(changed.metrics["v2_baseball_recomputes"], 0)
```

Use an injected monotonic clock only for stage metadata tests; use real `perf_counter` for the 15-second local bound. Do not make CI contact external sites.

- [ ] **Step 4: Document the daily operator flow**

`docs/pregame-pipeline.md` must include these exact examples:

```bash
.venv/bin/python tools/pregame_pipeline.py prepare \
  --date 2026-07-24 \
  --expected-lineups cache/kbo_2026-07-24_expected_lineups.json

.venv/bin/python tools/pregame_pipeline.py finalize \
  --date 2026-07-24 \
  --lineups data/pregame/2026-07-24/sources/confirmed-lineups.json \
  --expected-lineups cache/kbo_2026-07-24_expected_lineups.json \
  --verify-full-recompute

.venv/bin/python tools/pregame_pipeline.py publish \
  --date 2026-07-24 \
  --run-id RUN_ID_FROM_FINALIZE \
  --v1-root cache/pregame/2026-07-24/v1
```

Explain that Codex reads `analysis-packet.md`, creates the ordinary frozen V1 capture files, and calls `publish`; waiting does not generate V1 automatically. Include recovery instructions for `operator_source_session`, parity failure, immutable-output conflict, and first-pitch cutoff. Include the five-day rule: run `--verify-full-recompute` every day for five consecutive FINAL slates before making it optional.

- [ ] **Step 5: Export the supported public API**

`analysis_tools/pregame_pipeline/__init__.py` exports only:

```python
from .lineups import diff_lineups, normalize_lineup_document
from .orchestrator import finalize_day, prepare_day
from .publisher import publish_day

__all__ = [
    "diff_lineups",
    "finalize_day",
    "normalize_lineup_document",
    "prepare_day",
    "publish_day",
]
```

- [ ] **Step 6: Run focused and full regression suites**

Run:

```bash
.venv/bin/python -m unittest discover -s tests/pregame_pipeline -p 'test_*.py' -v
```

Expected: all fast-path tests pass, the golden test reports 4 projected and 0 blocked, and the warm fixture test completes below 15 seconds.

Run:

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```

Expected: the existing suite and all new tests pass with zero failures and zero errors.

- [ ] **Step 7: Run one real local 2026-07-23 parity command**

```bash
.venv/bin/python tools/pregame_pipeline.py finalize \
  --date 2026-07-23 \
  --lineups data/pregame/2026-07-23/sources/confirmed-lineups.json \
  --expected-lineups cache/kbo_2026-07-23_expected_lineups.json \
  --verify-full-recompute
```

Expected JSON fields:

```json
{
  "status": "v1_input_required",
  "counts": {"completed": 4, "blocked": 0, "partial": 0},
  "parity": {"status": "passed"},
  "v2": {"projected": 4, "blocked": 0}
}
```

Confirm `pipeline-run.json` records elapsed times, cache counts, deltas, targeted refreshes, V1 state, V2 counts, and parity. Confirm every source timestamp is before the first pitch.

- [ ] **Step 8: Commit documentation and verification fixtures**

```bash
git add tests/pregame_pipeline/fixtures/2026-07-23 tests/pregame_pipeline/test_golden_20260723.py tests/pregame_pipeline/test_performance.py docs/pregame-pipeline.md analysis_tools/pregame_pipeline/__init__.py
git commit -m "test: verify fast pregame pipeline parity"
```

---

## Final Review Checklist

Before integration, verify each item from the approved design:

- [ ] One confirmed-lineup input produces a complete frozen packet, V2 projection, and V1-bound publish run.
- [ ] Confirmed lineup identity and starter identity are strict and causal.
- [ ] Pitch and velocity AVG match full recomputation within `1e-9`.
- [ ] Forkball and sweeper are included when Visual Baseball supplies them.
- [ ] Reordering does not recompute player response cells.
- [ ] A new hitter recomputes only that hitter.
- [ ] A starter change recomputes both offenses only for that game.
- [ ] A market-only change leaves baseball hashes unchanged.
- [ ] Empty Naver numeric strings and empty current bullpen rosters do not abort the slate.
- [ ] Per-game source failures remain isolated and visible.
- [ ] Warm local fixture finalize is below 15 seconds.
- [ ] `pipeline-run.json` contains stage timing, cache, delta, parity, V1/V2, and limitation fields.
- [ ] FINAL files are immutable, checksummed, and marked only after complete publication.
- [ ] V1 validation does not introduce a new scoring or pick-generation layer.
- [ ] No dependency file changed and no new package was installed.
- [ ] Full repository tests pass.
