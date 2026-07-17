# KBO Model Audit and V2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a reproducible 73-game audit pipeline and an explainable KBO V2 projection pipeline whose first-five, full-game, side, fixed `+/-1.5`, and U/O outputs all derive from one immutable pregame snapshot and one deterministic simulation.

**Architecture:** The implementation proceeds in four dependent phases: audit foundation, historical backfill, V2 baseball projection, and prospective evaluation. Pydantic artifacts and an immutable content-addressed store form the shared boundary; statistical modules consume baseball-only features and emit segment run distributions; market thresholds are applied only after simulation.

**Tech Stack:** Python 3.14, Pydantic 2, PyYAML, NumPy, pandas, scikit-learn, statsmodels, DuckDB, standard-library `unittest`, JSON/JSONL, Markdown.

---

## Execution Context

- Worktree: `/Users/minhyeok/.config/superpowers/worktrees/analytical_app/codex/kbo-model-audit-v2`
- Branch: `codex/kbo-model-audit-v2`
- Approved spec: `docs/superpowers/specs/2026-07-14-kbo-model-audit-v2-design.md`
- Test command: `.venv/bin/python -m unittest discover -s tests -v`
- Baseline on 2026-07-14: 4 tests passed.

The four phases are sequential, not independent projects. Each phase ends with working software and a verification command, and no V2 fitting begins before the audit foundation can produce deterministic artifacts.

## Global Constraints

- Task 0 first imports the approved current V1 bytes from the primary working tree. After that guarded import, keep `analysis-model/main.md` byte-identical until V2 passes the promotion gate.
- Never commit raw Codex session JSONL, browser cookies, authenticated responses, or credentials.
- Treat the 2026-06-19 through 2026-07-09 set as a locked 73-game diagnostic set, never a tuning set.
- Use only inputs timestamped before official first pitch for scored pregame artifacts.
- Store odds and payouts as provenance only; never pass them into feature builders or simulation.
- Accept only full-game `+/-1.5`; reject `+/-2.5` before evaluation.
- Use actual pitch-type or velocity opportunity counts for shrinkage. Missing opportunities produce neutral contribution plus uncertainty.
- Keep traffic and run conversion as separate outputs.
- Use deterministic seeds and at least 10,000 simulations for every final snapshot.
- Add no live rule or production weight from a single postgame result.
- Use `apply_patch` for manual edits and stage only files named by the current task.

## File Structure

```text
analysis-model/
  versions/
    v1-frozen.md
    v1-frozen.json
  v2/
    core.md
    feature-contract.md
    review-taxonomy.md
    rule-map.csv
analysis_tools/
  market_lines.py
  model_v2/
    __init__.py
    audit.py
    backfill.py
    baselines.py
    bullpen.py
    cli.py
    config.py
    context.py
    evaluate.py
    features.py
    fit.py
    freeze.py
    identities.py
    legacy_extract.py
    market.py
    offense.py
    postgame.py
    reference_stats.py
    report.py
    schemas.py
    simulation.py
    snapshots.py
    sources.py
    starter.py
    training_data.py
    v1_shadow.py
config/
  model_v2.yaml
data/
  audit-inputs/
    audit-window.json
    legacy-claims/
  pregame/
  postgame/
  audits/
  fitted/
  shadow/
  training/
reports/
  model_v2/
tests/
  fixtures/model_v2/
  model_v2/
tools/
  freeze_v1.py
  market_lines.py
  model_v2.py
```

Responsibilities:

- `schemas.py`: typed pregame, postgame, audit, prediction, and fitted-model contracts.
- `snapshots.py`: canonical serialization, hashing, immutable writes, and correction revisions.
- `identities.py`: stable game/team/player identity locking and same-name conflict rejection.
- `legacy_extract.py`: timestamp-safe session extraction and explicit-claim mapping.
- `sources.py`: cache-first Naver/local source adapters and availability inventory.
- `training_data.py`, `reference_stats.py`: canonical as-of rows and pre-audit grading constants.
- `postgame.py`: official result normalization, BaseRuns, and optional RE24 evidence.
- `audit.py`: deterministic component grading and A/B/C/EXCLUDED assignment.
- `backfill.py`: 73-candidate orchestration and exclusion handling.
- `features.py`: shrinkage, recency residuals, lineup weighting, and data-quality flags.
- `starter.py`, `offense.py`, `bullpen.py`, `context.py`: segment-level baseball and game-context projections.
- `simulation.py`: deterministic first-five and full-game score draws.
- `market.py`: threshold-only product translation and opposite-side conflict checks.
- `fit.py`, `baselines.py`, `evaluate.py`: walk-forward fitting, comparators, metrics, and promotion gates.
- `v1_shadow.py`: unchanged V1 capture and append-only prospective enrollment.
- `cli.py`: one command surface for freeze, backfill, project, audit, and evaluate workflows.

---

## Prerequisite: Preserve Approved Uncommitted Work

### Task 0: Guarded Import of the Current V1 and Market-Line Cache

**Files:**
- Modify from approved primary-tree bytes: `analysis-model/main.md`
- Create from tested primary-tree files: `analysis_tools/market_lines.py`
- Create from tested primary-tree files: `tools/market_lines.py`
- Create from tested primary-tree files: `tests/test_market_lines.py`
- Create from tested primary-tree files: `docs/market-lines-cache.md`

**Source workspace:** `/Users/minhyeok/workspaces/analytical_app`

**Interfaces:**
- Establishes the 1776-line user-approved V1 as the only freeze source.
- Preserves the already-tested Betman total/OddsPortal moneyline and exact `+/-1.5` cache instead of reimplementing it.
- Does not modify, stage, or clean the primary working tree.

- [ ] **Step 1: Verify that the approved source has not drifted**

Run from the isolated worktree:

```bash
PRIMARY=/Users/minhyeok/workspaces/analytical_app
EXPECTED_STALE_WORKTREE_SHA=2c18478337b700f7b2f05ee45b568c7fe19202aba4c6e2126bfe4cf12530bf01
EXPECTED_V1_SHA=54e58c8f8ced0a93345942c2d2116b7c966fb101968ed241fcea3fb659df9910
test "$(shasum -a 256 analysis-model/main.md | awk '{print $1}')" = "$EXPECTED_STALE_WORKTREE_SHA"
test "$(shasum -a 256 "$PRIMARY/analysis-model/main.md" | awk '{print $1}')" = "$EXPECTED_V1_SHA"
test "$(wc -l < "$PRIMARY/analysis-model/main.md" | tr -d ' ')" = "1776"
```

Expected: all commands exit 0. If either source or destination hash differs, stop and review the changed state with the user; never overwrite a different worktree model or silently import a different primary model.

- [ ] **Step 2: Re-run the existing market-line tests in the primary workspace**

```bash
cd /Users/minhyeok/workspaces/analytical_app
.venv/bin/python -m unittest tests.test_market_lines -v
```

Expected: 3 tests pass. If they fail, do not copy or edit the primary files; diagnose them in a separate approved task.

- [ ] **Step 3: Import exact bytes without touching primary-tree state**

```bash
cd /Users/minhyeok/.config/superpowers/worktrees/analytical_app/codex/kbo-model-audit-v2
cp /Users/minhyeok/workspaces/analytical_app/analysis-model/main.md analysis-model/main.md
cp /Users/minhyeok/workspaces/analytical_app/analysis_tools/market_lines.py analysis_tools/market_lines.py
cp /Users/minhyeok/workspaces/analytical_app/tools/market_lines.py tools/market_lines.py
cp /Users/minhyeok/workspaces/analytical_app/tests/test_market_lines.py tests/test_market_lines.py
cp /Users/minhyeok/workspaces/analytical_app/docs/market-lines-cache.md docs/market-lines-cache.md
```

These are exact mechanical imports of already-reviewed files, not manual rewrites. Do not copy `cache/`, raw browser data, `analysis-model/merge_log.md`, or any other dirty/untracked path.

- [ ] **Step 4: Verify imported hashes and tests**

```bash
test "$(shasum -a 256 analysis-model/main.md | awk '{print $1}')" = "54e58c8f8ced0a93345942c2d2116b7c966fb101968ed241fcea3fb659df9910"
.venv/bin/python -m unittest discover -s tests -v
git diff --check
```

Expected: the hash matches, the original Visual Baseball tests plus 3 market-line tests pass, and the primary workspace remains unchanged.

- [ ] **Step 5: Commit the baseline and cache in separate commits**

```bash
git add analysis-model/main.md
git commit -m "chore: import approved KBO V1 baseline"

git add analysis_tools/market_lines.py tools/market_lines.py tests/test_market_lines.py docs/market-lines-cache.md
git commit -m "feat: preserve tested KBO market-line cache"
```

After these commits, record the imported V1 hash in every freeze/evaluation artifact and reject any later `analysis-model/main.md` drift.

---

## Phase A: Audit Foundation

### Task 1: Model V2 Package and Typed Configuration

**Files:**
- Modify: `requirements.txt:18`
- Create: `analysis_tools/model_v2/__init__.py`
- Create: `analysis_tools/model_v2/config.py`
- Create: `config/model_v2.yaml`
- Create: `tests/__init__.py`
- Create: `tests/model_v2/__init__.py`
- Create: `tests/model_v2/test_config.py`

**Interfaces:**
- Produces: `load_config(path: Path) -> ModelConfig`.
- Owns all fixed audit weights, sample priors, recency half-life, simulation count, seed, and promotion thresholds.

- [ ] **Step 1: Write the failing configuration test**

```python
# tests/model_v2/test_config.py
import unittest
from pathlib import Path

from analysis_tools.model_v2.config import load_config


class ModelConfigTest(unittest.TestCase):
    def test_repository_config_matches_approved_contract(self):
        config = load_config(Path("config/model_v2.yaml"))

        self.assertEqual(config.audit.expected_candidates, 73)
        self.assertEqual(sum(config.audit.component_weights.values()), 100)
        self.assertEqual(config.simulation.draws, 10_000)
        self.assertEqual(config.market.full_game_handicap, 1.5)
        self.assertEqual(config.training.audit_window.start.isoformat(), "2026-06-19")
        self.assertEqual(config.training.initial_validation.end.isoformat(), "2026-06-18")
        self.assertFalse(config.market.allow_odds_as_features)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the test and verify the missing package failure**

Run:

```bash
cd /Users/minhyeok/.config/superpowers/worktrees/analytical_app/codex/kbo-model-audit-v2
.venv/bin/python -m unittest tests.model_v2.test_config -v
```

Expected: FAIL with `ModuleNotFoundError: analysis_tools.model_v2`.

- [ ] **Step 3: Add PyYAML, configuration models, and the approved constants**

Append `pyyaml` to `requirements.txt`. Implement nested Pydantic models in `config.py` and reject unknown keys:

```python
from datetime import date
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DateWindow(StrictModel):
    start: date
    end: date


class AuditConfig(StrictModel):
    expected_candidates: int = 73
    component_weights: dict[str, int]
    minimum_components: int = 4
    minimum_original_weight: int = 70

    @model_validator(mode="after")
    def weights_total_one_hundred(self):
        if sum(self.component_weights.values()) != 100:
            raise ValueError("audit component weights must total 100")
        return self


class SimulationConfig(StrictModel):
    draws: int = Field(ge=10_000)
    seed: int
    interval_low: float = 0.15
    interval_high: float = 0.85


class MarketConfig(StrictModel):
    full_game_handicap: float = 1.5
    allow_odds_as_features: bool = False


class TrainingConfig(StrictModel):
    audit_window: DateWindow
    initial_training: DateWindow
    initial_validation: DateWindow
    ewma_half_life_days: int = 14
    shadow_block_size: int = 30
    minimum_shadow_games: int = 100


class ModelConfig(StrictModel):
    schema_version: str
    audit: AuditConfig
    simulation: SimulationConfig
    market: MarketConfig
    training: TrainingConfig


def load_config(path: Path) -> ModelConfig:
    return ModelConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
```

Set the six component weights to `25, 20, 15, 15, 15, 10`, simulation seed to `20260714`, and the audit/training windows exactly as specified in the design. The initial training window contains completed 2024-2025 regular-season games only; the initial validation window contains completed 2026 regular-season games through 2026-06-18.

- [ ] **Step 4: Install the declared dependency and run the focused test**

Run:

```bash
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest tests.model_v2.test_config -v
```

Expected: one test passes.

- [ ] **Step 5: Run the full baseline and commit**

```bash
.venv/bin/python -m unittest discover -s tests -v
git add requirements.txt analysis_tools/model_v2/__init__.py analysis_tools/model_v2/config.py config/model_v2.yaml tests/__init__.py tests/model_v2/__init__.py tests/model_v2/test_config.py
git commit -m "feat: add typed KBO V2 configuration"
```

Expected: all tests pass and the commit contains only the listed files.

---

### Task 2: Freeze V1 with Source Hash and Commit Provenance

**Files:**
- Create: `analysis_tools/model_v2/freeze.py`
- Create: `tools/freeze_v1.py`
- Create: `tests/model_v2/test_freeze.py`
- Generate: `analysis-model/versions/v1-frozen.md`
- Generate: `analysis-model/versions/v1-frozen.json`

**Interfaces:**
- Produces: `freeze_v1(source, snapshot, metadata, source_commit) -> FreezeRecord`.
- Guarantees: copied bytes equal `analysis-model/main.md`, hashes match, and a conflicting second freeze is rejected.

- [ ] **Step 1: Write failing copy/hash/immutability tests**

```python
class FreezeV1Test(unittest.TestCase):
    def test_freeze_preserves_bytes_and_records_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "main.md"
            source.write_bytes(b"v1 rules\n")
            record = freeze_v1(
                source=source,
                snapshot=root / "v1-frozen.md",
                metadata=root / "v1-frozen.json",
                source_commit="abc123",
            )
            self.assertEqual((root / "v1-frozen.md").read_bytes(), source.read_bytes())
            self.assertEqual(record.source_commit, "abc123")
            self.assertEqual(record.sha256, hashlib.sha256(source.read_bytes()).hexdigest())

    def test_conflicting_existing_snapshot_is_rejected(self):
        # Freeze once, change source bytes, and assert FileExistsError on the second call.
```

- [ ] **Step 2: Run the focused test and confirm it fails**

Run: `.venv/bin/python -m unittest tests.model_v2.test_freeze -v`

Expected: FAIL because `analysis_tools.model_v2.freeze` does not exist.

- [ ] **Step 3: Implement byte-preserving freeze and a thin CLI**

Use `hashlib.sha256(source.read_bytes())`, write metadata with sorted JSON, and return idempotently only when both existing snapshot bytes and metadata hash match. Never overwrite a conflicting snapshot.

`tools/freeze_v1.py` must only parse arguments and call the library function, following the pattern in `tools/visualbaseball_cache.py`.

- [ ] **Step 4: Run tests, then generate the repository snapshot**

```bash
.venv/bin/python -m unittest tests.model_v2.test_freeze -v
.venv/bin/python tools/freeze_v1.py \
  --source analysis-model/main.md \
  --snapshot analysis-model/versions/v1-frozen.md \
  --metadata analysis-model/versions/v1-frozen.json \
  --source-commit "$(git log -1 --format=%H -- analysis-model/main.md)"
cmp analysis-model/main.md analysis-model/versions/v1-frozen.md
```

Expected: tests pass and `cmp` exits 0 with no output.

- [ ] **Step 5: Verify metadata and commit**

```bash
.venv/bin/python -m json.tool analysis-model/versions/v1-frozen.json >/dev/null
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/freeze.py tools/freeze_v1.py tests/model_v2/test_freeze.py analysis-model/versions/v1-frozen.md analysis-model/versions/v1-frozen.json
git commit -m "chore: freeze KBO V1 rulebook"
```

---

### Task 3: Artifact Schemas and Pregame Leakage Guards

**Files:**
- Create: `analysis_tools/model_v2/schemas.py`
- Create: `tests/model_v2/test_schemas.py`

**Interfaces:**
- Produces: `PregameArtifact`, `PostgameArtifact`, `AuditArtifact`, `FittedArtifact` Pydantic models.
- Rejects: post-first-pitch final artifacts, unstable IDs, invalid phases, missing exclusion reasons/reference revisions, and odds inside baseball feature payloads.

- [ ] **Step 1: Write failing schema contract tests**

Cover these cases in `test_schemas.py`:

```python
def test_final_pregame_requires_generation_before_first_pitch(self):
    payload = minimal_pregame_payload()
    payload["generated_at"] = payload["scheduled_first_pitch"]
    with self.assertRaises(ValidationError):
        PregameArtifact.model_validate(payload)

def test_market_odds_are_rejected_from_features(self):
    payload = minimal_pregame_payload()
    payload["features"]["home_odds"] = 1.55
    with self.assertRaises(ValidationError):
        PregameArtifact.model_validate(payload)

def test_excluded_audit_requires_reason_codes(self):
    with self.assertRaises(ValidationError):
        AuditArtifact(game_id="g1", script_grade="EXCLUDED", exclusion_reasons=[])
```

Also test a valid pregame/postgame/audit round trip and KST-aware timestamps.
Assert pregame stores a separately computed `baseball_input_hash`, while postgame/audit records store the exact `reference_stats_revision` used for RE24/classes/grading.

- [ ] **Step 2: Run tests and verify import failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_schemas -v`

Expected: FAIL because the schema classes do not exist.

- [ ] **Step 3: Implement strict nested models**

Use `ConfigDict(extra="forbid")`, timezone-aware `datetime`, enums for phases/grades/causes, and explicit models for team IDs, starter IDs, source snapshot hashes, market thresholds, prediction intervals, component scores, and data-quality flags.

The pregame validator must implement this exact boundary:

```python
@model_validator(mode="after")
def validate_pregame_boundary(self):
    if self.generated_at.tzinfo is None or self.scheduled_first_pitch.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    if self.phase == Phase.FINAL and self.generated_at >= self.scheduled_first_pitch:
        raise ValueError("final pregame artifact must precede first pitch")
    forbidden = {key for key in flatten_keys(self.features) if "odds" in key or "payout" in key}
    if forbidden:
        raise ValueError(f"market prices found in baseball features: {sorted(forbidden)}")
    return self
```

- [ ] **Step 4: Run focused and full tests**

```bash
.venv/bin/python -m unittest tests.model_v2.test_schemas -v
.venv/bin/python -m unittest discover -s tests -v
```

Expected: all tests pass.

- [ ] **Step 5: Commit**

```bash
git add analysis_tools/model_v2/schemas.py tests/model_v2/test_schemas.py
git commit -m "feat: define immutable model artifact schemas"
```

---

### Task 4: Content-Addressed Immutable Artifact Store

**Files:**
- Create: `analysis_tools/model_v2/snapshots.py`
- Create: `tests/model_v2/test_snapshots.py`

**Interfaces:**
- Produces: `ArtifactStore.write(kind, artifact, correction=False) -> StoredArtifact`.
- Paths: `data/<kind>/YYYY-MM-DD/<game_id>.json` plus `.rev-<sha12>.json` correction files.

- [ ] **Step 1: Write failing store tests**

Test canonical sorted JSON, SHA-256 revision IDs, idempotent identical writes, rejection of changed immutable content, correction revision preservation, and a manifest row containing every source hash.

```python
first = store.write("pregame", artifact)
same = store.write("pregame", artifact)
self.assertEqual(first.revision, same.revision)

changed = artifact.model_copy(update={"model_version": "v2.0.1"})
with self.assertRaises(FileExistsError):
    store.write("pregame", changed)

revision = store.write("pregame", changed, correction=True)
self.assertTrue(first.path.exists())
self.assertNotEqual(first.path, revision.path)
```

- [ ] **Step 2: Run the focused test and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_snapshots -v`

Expected: FAIL because `ArtifactStore` is missing.

- [ ] **Step 3: Implement canonical serialization and atomic writes**

Serialize with `model_dump(mode="json")`, `json.dumps(..., ensure_ascii=False, sort_keys=True, separators=(",", ":"))`, and a final newline. Write to a sibling temporary file and use `Path.replace()` only after `fsync`. The canonical file is never replaced; `correction=True` writes `<game_id>.rev-<sha12>.json` and appends a manifest record that points to the original.

- [ ] **Step 4: Run focused/full tests and inspect a temporary sample**

```bash
.venv/bin/python -m unittest tests.model_v2.test_snapshots -v
.venv/bin/python -m unittest discover -s tests -v
```

Expected: all tests pass and no test writes under repository `data/`.

- [ ] **Step 5: Commit**

```bash
git add analysis_tools/model_v2/snapshots.py tests/model_v2/test_snapshots.py
git commit -m "feat: add immutable artifact storage"
```

---

### Task 5: Stable Identity Locking

**Files:**
- Create: `analysis_tools/model_v2/identities.py`
- Create: `tests/model_v2/test_identities.py`
- Create: `tests/fixtures/model_v2/identity_registry.json`

**Interfaces:**
- Produces: `IdentityRegistry.resolve_player(name, team_id, role, external_ids) -> str`.
- Rejects: ambiguous same-name players, starter/team mismatches, and game IDs whose teams/date do not match the schedule record.

- [ ] **Step 1: Write failing same-name and game-lock tests**

Use a fixture containing the two Hanwha pitchers named Park Jun-young with different stable IDs. Assert that name-only lookup raises `IdentityConflict`, while team plus external ID resolves the intended pitcher. Assert that a game ID cannot be reused with reversed teams.

- [ ] **Step 2: Run and confirm failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_identities -v`

Expected: FAIL because the registry module is missing.

- [ ] **Step 3: Implement explicit identity resolution**

Index records by stable ID, normalized `(name, team, role)`, and every source-specific external ID. Return a stable ID only when one candidate remains. Do not choose the first same-name candidate.

- [ ] **Step 4: Run focused/full tests**

```bash
.venv/bin/python -m unittest tests.model_v2.test_identities -v
.venv/bin/python -m unittest discover -s tests -v
```

- [ ] **Step 5: Commit**

```bash
git add analysis_tools/model_v2/identities.py tests/model_v2/test_identities.py tests/fixtures/model_v2/identity_registry.json
git commit -m "feat: lock KBO game and player identities"
```

---

### Task 6: Cache-First Source Adapters and Availability Preflight

**Files:**
- Modify: `.gitignore`
- Modify: `analysis_tools/visualbaseball_cache.py`
- Modify: `tests/test_visualbaseball_cache.py`
- Create: `analysis_tools/model_v2/sources.py`
- Create: `analysis_tools/model_v2/cli.py`
- Create: `tools/model_v2.py`
- Create: `tests/model_v2/test_sources.py`
- Create: `tests/fixtures/model_v2/naver_schedule.json`
- Create: `tests/fixtures/model_v2/naver_lineup.json`
- Create: `tests/fixtures/model_v2/naver_record.json`
- Create: `tests/fixtures/model_v2/naver_relay.json`
- Create: `tests/fixtures/model_v2/naver_relay_pitch_events.json`
- Create: `tests/fixtures/model_v2/visual_full_responses.json`
- Create: `tests/fixtures/model_v2/session_inventory.jsonl`
- Create: `data/audit-inputs/approved-exclusions.json`

**Interfaces:**
- Produces: hashed raw snapshots and normalized schedule/lineup/preview/record/relay records.
- Produces: a read-only source inventory for schedule, session, lineup, Visual Baseball, batting cycle, bullpen, defense/catcher, park/weather, market, box score, and play-by-play evidence.
- Uses HTTP only for missing public snapshots; all analysis/backfill reads the cache.

- [ ] **Step 1: Write failing adapter and preflight tests**

Use fixture responses to assert:

- schedule range normalizes stable game IDs, teams, venue, first pitch, and official status;
- lineup preserves pCode, batting order, handedness, and starter identity;
- record preserves team batting and every pitcher appearance;
- relay preserves inning/base/out state when present;
- relay pitch events preserve batter/pitcher IDs, pitch type, velocity, result, and event timestamp needed for historical as-of response reconstruction;
- Visual Baseball normalization preserves full pitch/velocity response arrays, actual opportunities, forkball, and sweeper;
- the session inventory proves message coverage overlaps 2026-06-19 through 2026-07-09 and finds candidate-specific pregame messages;
- an identical fetch is content-addressed and idempotent;
- a source disagreement preserves both hashes and applies documented source priority;
- preflight reports missing source kinds by game rather than silently continuing.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_sources -v`

Expected: FAIL because source adapters do not exist.

- [ ] **Step 3: Implement exact Naver and local-cache adapters**

Use these public cache-fill endpoints with `requests`, explicit timeout, bounded retries, rate limiting, and a descriptive user agent:

```text
GET https://api-gw.sports.naver.com/schedule/games?categoryId=kbo&fromDate={date}&toDate={date}
GET https://api-gw.sports.naver.com/schedule/games/{game_id}/lineup
GET https://api-gw.sports.naver.com/schedule/games/{game_id}/preview
GET https://api-gw.sports.naver.com/schedule/games/{game_id}/record
GET https://api-gw.sports.naver.com/schedule/games/{game_id}/relay
```

Each raw envelope stores endpoint, request parameters, fetched-at KST timestamp, HTTP metadata, payload SHA-256, and payload. Save under `cache/model-v2-sources/<source>/<date>/<game_id>/<kind>.json`; add that cache root, generated training Parquet files, and `data/shadow/inbox/` operator inputs to `.gitignore`.

Extend `VisualBaseballCache` before any training rows are built. Add backward-compatible normalized arrays `pitch_responses` and `velocity_responses`, each retaining label/band, AVG, actual opportunities, profile URL, and fetched-at timestamp. Preserve forkball, sweeper, and unknown measured labels instead of dropping them.

For historical 2024-2025 training, never attach a later Visual profile to an earlier game. Reconstruct batter pitch-type and velocity-band opportunities/rates cumulatively from Task 6 Naver relay pitch events strictly before each target first pitch. Store coverage and source-event hashes. If relay pitch metadata is absent, mark that row unavailable; do not substitute season PA or use a future profile.

Add local adapters for the existing `cache/visualbaseball`, `cache/market-lines`, Naver lineup/record JSON files, team batting-cycle JSON files, and the lineup workspace. Do not treat filenames as proof of pregame timing; read and validate embedded timestamps. The source module's lightweight session inventory locates timestamped candidate messages; Task 9 performs the conservative semantic claim parsing.

- [ ] **Step 4: Implement `cache-sources` and `preflight-sources` commands**

```bash
.venv/bin/python tools/model_v2.py cache-sources \
  --start 2026-06-19 --end 2026-07-09 \
  --cache-root cache/model-v2-sources

.venv/bin/python tools/model_v2.py preflight-sources \
  --start 2026-06-19 --end 2026-07-09 \
  --session /Users/minhyeok/.codex/sessions/2026/05/23/rollout-2026-05-23T13-45-05-019e5326-b07f-7df0-801a-a01088b74967.jsonl \
  --primary-cache /Users/minhyeok/workspaces/analytical_app/cache \
  --lineup-root /Users/minhyeok/workspaces/lineup/lineups \
  --source-cache cache/model-v2-sources \
  --approved-exclusions data/audit-inputs/approved-exclusions.json \
  --output /tmp/kbo-v2-source-inventory.json
```

The preflight command is read-only. It verifies the session's first/last message timestamps overlap the entire audit window and extracts at least one recoverable pregame claim for every candidate. It exits `0` only when schedule/official postgame evidence and a pregame claim exist for every candidate, unless a specific missing game ID is present in a separately reviewed `data/audit-inputs/approved-exclusions.json`. Optional lineup, Visual Baseball, batting-cycle, bullpen, defense/catcher, park/weather, and market snapshots may be missing but must be listed and converted to data-quality flags. A zero/partial session match can never silently become 73 exclusions.

- [ ] **Step 5: Run tests and inspect the inventory contract**

```bash
.venv/bin/python -m unittest tests.model_v2.test_sources -v
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m json.tool /tmp/kbo-v2-source-inventory.json >/dev/null
```

- [ ] **Step 6: Commit code and fixtures, never raw fetched payloads**

```bash
git add .gitignore analysis_tools/visualbaseball_cache.py tests/test_visualbaseball_cache.py analysis_tools/model_v2/sources.py analysis_tools/model_v2/cli.py tools/model_v2.py data/audit-inputs/approved-exclusions.json tests/model_v2/test_sources.py tests/fixtures/model_v2/naver_schedule.json tests/fixtures/model_v2/naver_lineup.json tests/fixtures/model_v2/naver_record.json tests/fixtures/model_v2/naver_relay.json tests/fixtures/model_v2/naver_relay_pitch_events.json tests/fixtures/model_v2/visual_full_responses.json tests/fixtures/model_v2/session_inventory.jsonl
git commit -m "feat: add cache-first KBO source adapters"
```

---

### Task 7: Canonical Training Units and Frozen Reference Statistics

**Files:**
- Create: `analysis_tools/model_v2/training_data.py`
- Create: `analysis_tools/model_v2/reference_stats.py`
- Create: `tests/model_v2/test_training_data.py`
- Create: `tests/model_v2/test_reference_stats.py`
- Create: `tests/fixtures/model_v2/historical_games.jsonl`
- Generate: `data/fitted/reference-stats-v1.json`

**Interfaces:**
- Produces: starter-appearance, team-game segment, reliever-appearance, and bullpen-segment training rows with explicit feature-as-of and label-available-at timestamps.
- Produces: training-only traffic/conversion tertiles, relief runs-per-inning, and 24-state run-expectancy table required by audit grading.

- [ ] **Step 1: Write failing training-row schema and as-of tests**

Assert each row contains stable IDs, game date/first pitch, `feature_as_of`, `label_available_at`, source hashes, schema version, and no market price fields.

Assert pitch/velocity response features are rebuilt only from relay events with event time before the target first pitch, carry actual opportunity counts, and never read a later Visual Baseball snapshot. Include a regression where a postgame pitch event would materially raise AVG and prove it is absent from that game's feature row.

Required labels:

- starter row: outs, BF, H, BB+HBP, HR, SO, runs, exit-before-4/5/6;
- team-game segment row: first-five/full-game traffic, H, BB, HBP, XBH, HR, GDP, LOB, runs;
- reliever row: role/tier evidence, entry inning, pitches, inherited runners, runs;
- bullpen-segment row: innings 5-9 exposure, role mixture, runs, and leverage band.

Assert every feature uses only games with `label_available_at < current scheduled_first_pitch`. The current game's postgame label may be stored as a target but cannot enter its feature columns.

- [ ] **Step 2: Write failing reference-statistics tests**

Assert the artifact uses completed 2024-2025 regular-season rows only, stores source/training hashes, and contains:

- traffic 33.33/66.67 percentile cutpoints;
- scoreboard-conversion 33.33/66.67 cutpoints;
- league relief runs per inning;
- run expectancy for all 24 base/out states with sample counts;
- version, generated timestamp, and Git commit.

No row dated 2026-06-19 through 2026-07-09 may affect these values.

- [ ] **Step 3: Run and verify failures**

```bash
.venv/bin/python -m unittest tests.model_v2.test_training_data tests.model_v2.test_reference_stats -v
```

Expected: FAIL because builders and reference artifact do not exist.

- [ ] **Step 4: Implement deterministic historical row builders**

Read only normalized Task 6 snapshots. Sort by official first pitch then game ID, calculate rolling features from prior finalized rows, and write Parquet with a sidecar JSON containing schema hash, row count, min/max dates, source hashes, and builder commit.

Reject duplicate game/player/segment keys, missing label timestamps, source records without stable IDs, and any feature timestamp on or after the target first pitch.

- [ ] **Step 5: Implement deterministic reference-statistics generation**

Implement the reference-statistics builder and validator, but do not generate the repository artifact from uncommitted code. The builder records the source/training hashes plus the exact Git commit that owns the row-builder and reference-statistics implementation.

- [ ] **Step 6: Run code-level tests and commit the builders first**

```bash
.venv/bin/python -m unittest tests.model_v2.test_training_data tests.model_v2.test_reference_stats -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/training_data.py analysis_tools/model_v2/reference_stats.py analysis_tools/model_v2/cli.py tools/model_v2.py tests/model_v2/test_training_data.py tests/model_v2/test_reference_stats.py tests/fixtures/model_v2/historical_games.jsonl
git commit -m "feat: build canonical KBO training and reference data"
```

- [ ] **Step 7: Generate frozen reference statistics from the committed builders**

```bash
.venv/bin/python tools/model_v2.py cache-sources \
  --start 2024-03-01 --end 2026-06-18 \
  --cache-root cache/model-v2-sources

.venv/bin/python tools/model_v2.py build-training-data \
  --start 2024-03-01 --end 2026-06-18 \
  --regular-season-only \
  --source-cache cache/model-v2-sources \
  --output-root data/training

.venv/bin/python tools/model_v2.py build-reference-stats \
  --training-root data/training \
  --through-season 2025 \
  --output data/fitted/reference-stats-v1.json
```

The broad date bounds select only official regular-season games and retain a 2024-2025 training partition plus a 2026-through-06-18 validation partition. The artifact records actual first/last included game dates. Reference generation fails if any 2026 or non-regular-season row is included in its own calculation.

- [ ] **Step 8: Validate and commit the small reference artifact separately**

```bash
.venv/bin/python tools/model_v2.py validate-reference-stats data/fitted/reference-stats-v1.json
.venv/bin/python -m unittest discover -s tests -v
git add data/fitted/reference-stats-v1.json
git commit -m "data: freeze KBO audit reference statistics"
```

Expected: validation prints all cutpoints, state coverage, training range, source hash, and the already-committed builder Git revision, then exits 0. Do not commit generated Parquet or raw historical responses.

---

## Phase B: Historical Backfill and Formal Audit

### Task 8: Deterministic Script-Grading Engine

**Files:**
- Create: `analysis_tools/model_v2/audit.py`
- Create: `tests/model_v2/test_audit.py`
- Create: `tests/fixtures/model_v2/audit_cases.json`
- Create: `tests/fixtures/model_v2/reference_stats.json`

**Interfaces:**
- Produces: `grade_game(pregame, postgame, reference_stats, config) -> AuditArtifact`.
- Keeps: component score, market result, primary cause, and variance tags as separate fields.

- [ ] **Step 1: Write failing rubric tests for every grade boundary**

Create fixtures for:

- score 75 with no inversion -> `A`;
- score 75 with primary-source inversion -> `B`;
- score 44.99 -> `C`;
- fewer than four components -> `EXCLUDED/insufficient_evidence`;
- four components totaling at least 70 original weight -> renormalized score;
- 28 baserunners and 3 runs -> traffic support plus conversion loss, not blanket success/failure;
- a winning market pick with the wrong starter collapse -> never `A`;
- a missing legacy claim -> component `unscorable`, not inferred from the pick.

Use a direct aggregate fixture as the first red test:

```python
result = finalize_grade(
    components={
        "starter": ComponentResult(value=1.0, weight=25),
        "scoring": ComponentResult(value=1.0, weight=20),
        "side_margin": ComponentResult(value=1.0, weight=15),
        "traffic": ComponentResult(value=1.0, weight=15),
        "conversion": ComponentResult(value=0.0, weight=15),
        "bullpen": ComponentResult(value=0.0, weight=10),
    },
    primary_source_inverted=False,
    starter_collapse_inverted=False,
)
self.assertEqual(result.score, 75.0)
self.assertEqual(result.grade, ScriptGrade.A)
```

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_audit -v`

Expected: FAIL because grading functions are missing.

- [ ] **Step 3: Implement scoring primitives before game-specific adapters**

Implement:

```python
def weighted_script_score(components: Mapping[str, ComponentResult]) -> float:
    scorable = [item for item in components.values() if item.value is not None]
    original_weight = sum(item.weight for item in scorable)
    if len(scorable) < 4 or original_weight < 70:
        raise InsufficientEvidence("at least four components and 70 weight required")
    earned = sum(item.weight * item.value for item in scorable)
    return round(100.0 * earned / original_weight, 2)


def assign_grade(score: float, *, primary_inversion: bool, timing_inversion: bool,
                 starter_inversion: bool, central_scenario_reversed: bool,
                 side_supported: bool, scoring_supported: bool) -> ScriptGrade:
    if central_scenario_reversed and not side_supported and not scoring_supported:
        return ScriptGrade.C
    if score < 45:
        return ScriptGrade.C
    if score >= 75 and not (primary_inversion or timing_inversion or starter_inversion):
        return ScriptGrade.A
    return ScriptGrade.B
```

Add exact helpers for training-tertile traffic/conversion classes, predicted intervals, margin class, BaseRuns support, bullpen-entry matching, and decisive bullpen effect. Read traffic/conversion cutpoints and relief runs-per-inning from the immutable Task 7 reference-statistics artifact passed to `grade_game`; do not recalculate them from evaluated games or config defaults.

- [ ] **Step 4: Implement the artifact adapter and variance tags**

`grade_game` must construct all six components from explicit pregame predictions and postgame facts. It may attach `traffic_model_supported`, `sequencing_conversion_loss`, `starter_collapse_inversion`, and `timing_inversion`, but those tags cannot mutate the underlying traffic score after grading.

- [ ] **Step 5: Run focused and full tests**

```bash
.venv/bin/python -m unittest tests.model_v2.test_audit -v
.venv/bin/python -m unittest discover -s tests -v
```

Expected: all fixtures produce stable scores and grades.

- [ ] **Step 6: Commit**

```bash
git add analysis_tools/model_v2/audit.py tests/model_v2/test_audit.py tests/fixtures/model_v2/audit_cases.json tests/fixtures/model_v2/reference_stats.json
git commit -m "feat: implement deterministic game-script grading"
```

---

### Task 9: Timestamp-Safe Legacy Session Extraction

**Files:**
- Create: `analysis_tools/model_v2/legacy_extract.py`
- Create: `tests/model_v2/test_legacy_extract.py`
- Create: `tests/fixtures/model_v2/session_sample.jsonl`
- Create: `tests/fixtures/model_v2/schedule_sample.json`

**Interfaces:**
- Produces: `extract_pregame_candidates(session_path, schedule) -> list[LegacyPregameRecord]`.
- Produces: exact source text plus structured claims that were explicitly present.
- Rejects: post-first-pitch messages and counterfactual postgame prompts.

- [ ] **Step 1: Write failing extraction tests**

The fixture must contain, for one game:

1. a prelineup analysis;
2. a confirmed-lineup analysis before first pitch;
3. an after-first-pitch update;
4. a postgame message saying to assume the game has not started.

Assert that the confirmed-lineup message is selected, the latter two are excluded with reason codes, and exact text/hash/timestamp are retained.

Also assert that a score range is parsed only when written, while absent starter IP, probabilities, and score ranges remain `None`.

- [ ] **Step 2: Run the test and confirm failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_legacy_extract -v`

Expected: FAIL because `legacy_extract` does not exist.

- [ ] **Step 3: Implement format adapters and timestamp boundaries**

Support the local Codex JSONL envelope through a small adapter that extracts `role`, `created_at`, and plain-text content. Keep the parser streaming so raw session content is never copied into the repository.

Selection order for a game is:

1. `generated_at < scheduled_first_pitch`;
2. matching date and both teams/game ID;
3. highest phase (`final > confirmed > prelineup`);
4. latest timestamp inside that phase.

Counterfactual phrases create an exclusion candidate; they never restore eligibility.

- [ ] **Step 4: Add conservative explicit-claim parsing**

Parse only unambiguous fields: named side, fixed `+/-1.5`, U/O direction and threshold, first-five direction/threshold, explicit score/range, named vulnerable starter, named bullpen side, and explicit early/normal/late timing. Store unmatched narrative in `source_text` and leave fields `None`.

Every parsed field must include character offsets into the original message so reviewers can verify it.

- [ ] **Step 5: Run focused/full tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_legacy_extract -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/legacy_extract.py tests/model_v2/test_legacy_extract.py tests/fixtures/model_v2/session_sample.jsonl tests/fixtures/model_v2/schedule_sample.json
git commit -m "feat: extract leakage-safe legacy pregame claims"
```

---

### Task 10: Postgame Normalization, BaseRuns, and Optional RE24

**Files:**
- Create: `analysis_tools/model_v2/postgame.py`
- Create: `tests/model_v2/test_postgame.py`
- Create: `tests/fixtures/model_v2/postgame_boxscore.json`
- Create: `tests/fixtures/model_v2/postgame_play_by_play.json`

**Interfaces:**
- Produces: `normalize_postgame(boxscore, play_by_play, source, reference_stats) -> PostgameArtifact`.
- Produces: deterministic BaseRuns for every team and RE24 only when play-by-play state is complete.

- [ ] **Step 1: Write failing normalization tests**

Assert final/first-five scores, inning totals, starter lines, first reliever inning, team traffic, XBH, GDP, LOB, and reliever appearances against hand-checked fixtures. Include a suspended/incomplete fixture that becomes `EXCLUDED` rather than a partial official result.

Test BaseRuns against a hand calculation:

```python
stats = TeamBattingLine(ab=36, h=10, doubles=2, triples=0, hr=1, bb=4,
                        hbp=1, ibb=0, sb=0, cs=1, gdp=2, runs=5)
self.assertAlmostEqual(calculate_baseruns(stats), 5.22, places=2)
```

Use the value produced by the documented formula when implementing the fixture; do not adjust the expected value to match accidental code output.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_postgame -v`

Expected: FAIL because `postgame` does not exist.

- [ ] **Step 3: Implement a source-neutral normalizer over Task 6 adapters**

Consume the cached Naver schedule/record/relay adapters from Task 6 through a `PostgameSource` protocol. The normalizer owns field mapping; HTTP/browser code does not. Save source URLs and payload hashes in `source_snapshots`; reject an un-hashed in-memory payload for official audit output.

Implement BaseRuns with the fixed formula `A=H+BB+HBP-HR`, `B=1.4*TB-0.6*H-3*HR+0.1*(BB+HBP-IBB)`, `C=AB-H+CS+GDP`, `D=HR`, and `BsR=A*B/(B+C)+D`; unit-test every intermediate term. Compute RE24 as `runs_on_play + RE(after_state) - RE(before_state)` using the Task 7 training-only run-expectancy table. Only compute it when every event has before-state, after-state, outs, and runs; otherwise set `re24=None` and add `re24_incomplete`.

- [ ] **Step 4: Add cancellation and official-status guards**

Only `FINAL` official status can be scored. `CANCELLED`, `NO_GAME`, unfinished suspension, and incomplete inning arrays create explicit exclusion reasons.

- [ ] **Step 5: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_postgame -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/postgame.py tests/model_v2/test_postgame.py tests/fixtures/model_v2/postgame_boxscore.json tests/fixtures/model_v2/postgame_play_by_play.json
git commit -m "feat: normalize postgame evidence and expected runs"
```

---

### Task 11: Exact 73-Game Backfill Orchestration

**Files:**
- Create: `analysis_tools/model_v2/backfill.py`
- Create: `analysis_tools/model_v2/report.py`
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Create: `data/audit-inputs/audit-window.json`
- Modify only after explicit review: `data/audit-inputs/approved-exclusions.json`
- Create: `tests/model_v2/test_backfill.py`
- Create: `tests/model_v2/test_report.py`
- Create: `tests/fixtures/model_v2/backfill_three_games.json`

**Interfaces:**
- Produces: `backfill_audit(...) -> BackfillSummary`.
- CLI: `tools/model_v2.py backfill` and `tools/model_v2.py report-audit`.
- Fails visibly unless the official candidate manifest contains exactly 73 unique completed-game candidates.

- [ ] **Step 1: Write failing candidate-count and exclusion tests**

Use a three-game fixture with one scored game, one missing-pregame exclusion, and one cancellation exclusion. Assert summary counts `candidate=3, scored=1, excluded=2`.

Add a repository-window test that loads `data/audit-inputs/audit-window.json` and asserts exactly 73 unique game IDs, all dated from 2026-06-19 through 2026-07-09.

Add a grading-consistency fixture with two games whose explicit pregame claims and normalized actual-result pattern signatures are identical. Assert `validate-audit` fails when their component scores, grades, primary cause, or variance tags differ without a declared evidence-quality difference.

- [ ] **Step 2: Run and verify failure**

Run:

```bash
.venv/bin/python -m unittest tests.model_v2.test_backfill tests.model_v2.test_report -v
```

Expected: FAIL because orchestration and the locked manifest are missing.

- [ ] **Step 3: Build the locked candidate manifest from a source snapshot**

Create `audit-window.json` with only schedule facts and provenance: game ID, date, teams, venue, scheduled first pitch, official status, and source snapshot hash. Do not include predictions or results beyond official completion status.

Generate it from the Task 6 content-addressed schedule cache:

```bash
.venv/bin/python tools/model_v2.py build-manifest \
  --source-cache cache/model-v2-sources \
  --start 2026-06-19 --end 2026-07-09 \
  --expected-count 73 \
  --output data/audit-inputs/audit-window.json
```

Expected: command prints `candidate_games=73`; any other count exits non-zero without writing the output.

- [ ] **Step 4: Implement idempotent backfill orchestration**

For each candidate:

1. lock identity;
2. select genuine pregame evidence;
3. normalize official postgame evidence;
4. write immutable pregame/postgame artifacts;
5. grade when evidence is sufficient;
6. otherwise write `EXCLUDED` with reason codes;
7. append only hashes and paths to the summary.

The command must never copy the raw session file:

```bash
.venv/bin/python tools/model_v2.py backfill \
  --config config/model_v2.yaml \
  --manifest data/audit-inputs/audit-window.json \
  --session /Users/minhyeok/.codex/sessions/2026/05/23/rollout-2026-05-23T13-45-05-019e5326-b07f-7df0-801a-a01088b74967.jsonl \
  --source-inventory /tmp/kbo-v2-source-inventory.json \
  --source-cache cache/model-v2-sources \
  --reference-stats data/fitted/reference-stats-v1.json \
  --artifact-root data
```

- [ ] **Step 5: Implement human-readable and machine-readable reports**

Write:

- `reports/model_v2/audit-summary.json`;
- `reports/model_v2/audit-summary.md`;
- `reports/model_v2/audit-games.csv`;
- `reports/model_v2/audit-causes.csv`.

The report header must display candidate, scored, excluded, A/B/C counts, and unscorable components separately. A market hit cannot alter script grade.

- [ ] **Step 6: Run fixture tests, then the real backfill**

```bash
.venv/bin/python -m unittest tests.model_v2.test_backfill tests.model_v2.test_report -v
.venv/bin/python -m unittest discover -s tests -v
```

Run the real command only after `preflight-sources` confirms schedule and official postgame evidence for all 73 candidates. Link optional primary-worktree lineup, Visual Baseball, batting-cycle, bullpen, and market snapshots by embedded timestamp/hash when present; record a data-quality flag when absent. Review every automatically parsed claim against stored offsets; unresolved claims remain unscorable.

- [ ] **Step 7: Verify the real outputs before committing**

```bash
.venv/bin/python tools/model_v2.py validate-audit \
  --manifest data/audit-inputs/audit-window.json \
  --artifact-root data \
  --expected-count 73
rg -n "candidate games|scored games|excluded games" reports/model_v2/audit-summary.md
git diff --check
```

Expected: validation exits 0 and reports exactly 73 candidates.

`validate-audit` must also run a second, implementation-independent consistency pass. Build a normalized signature from only explicit pregame claim categories, scorer eligibility, normalized postgame outcome bands, and evidence-quality flags; group identical signatures and require identical component scoring, script grade, primary cause, and variance-tag decisions. Print every discrepancy with both game IDs and field paths, then exit non-zero. This check must not reuse the grader's final serialized score as an input to its signature.

- [ ] **Step 8: Commit code first, then reviewed derived artifacts separately**

```bash
git add analysis_tools/model_v2/backfill.py analysis_tools/model_v2/report.py analysis_tools/model_v2/cli.py tools/model_v2.py tests/model_v2/test_backfill.py tests/model_v2/test_report.py tests/fixtures/model_v2/backfill_three_games.json data/audit-inputs/audit-window.json
git commit -m "feat: add reproducible 73-game audit backfill"

git add data/pregame data/postgame data/audits reports/model_v2
git commit -m "data: publish reviewed KBO audit artifacts"
```

Never use `git add data` broadly if raw source material is present.

---

### Task 12: Consolidated V2 Rule Taxonomy Without V1 Mutation

**Files:**
- Create: `analysis-model/v2/core.md`
- Create: `analysis-model/v2/feature-contract.md`
- Create: `analysis-model/v2/review-taxonomy.md`
- Create: `analysis-model/v2/rule-map.csv`
- Create: `tests/model_v2/test_rule_map.py`

**Interfaces:**
- Maps every existing V1 review trigger to one of six primary causes plus optional secondary tags.
- Proves that live scoring rules, postgame tags, and next-slate notes are no longer mixed.

- [ ] **Step 1: Write a failing mapping-completeness test**

The test loads `rule-map.csv` and requires unique `legacy_rule_id`, non-empty source heading/line anchor, one approved primary cause, a destination document/section, and disposition `live|review_only|historical`.

It requires exactly 74 mapped legacy miss classes after Task 0 imports the approved V1. Missing, duplicate, or extra rows fail the test.

It also hashes `analysis-model/main.md` and asserts it still matches `analysis-model/versions/v1-frozen.json`.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_rule_map -v`

Expected: FAIL because the map and V2 documents are missing.

- [ ] **Step 3: Create the three ownership documents**

- `core.md`: only live pregame scoring and gating responsibilities.
- `feature-contract.md`: field definitions, units, sample requirements, priors, provenance, and owning module.
- `review-taxonomy.md`: A/B/C rubric, six primary causes, secondary tags, and single-game review restrictions.

Assign stable IDs to every V1 review trigger before mapping it. Do not delete or edit V1 text.

- [ ] **Step 4: Complete and review the rule map**

For every mapped row, record whether an apparently duplicate rule is consolidated, retained for a distinct product, or kept only as historical review context. The map is evidence, not an opportunity to silently change behavior.

- [ ] **Step 5: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_rule_map -v
.venv/bin/python -m unittest discover -s tests -v
cmp analysis-model/main.md analysis-model/versions/v1-frozen.md
git add analysis-model/v2 tests/model_v2/test_rule_map.py
git commit -m "docs: separate KBO V2 live and review rules"
```

---

## Phase C: V2 Baseball Projection and Market Translation

### Task 13: Feature Quality, Sample Shrinkage, and Recency Residuals

**Files:**
- Create: `analysis_tools/model_v2/features.py`
- Create: `tests/model_v2/test_features.py`
- Create: `tests/fixtures/model_v2/lineup_features.json`

**Interfaces:**
- Produces: shrunk rates with effective sample and uncertainty.
- Produces: one correlated pitch/velocity response family, one season baseline, and one recency residual.
- Produces: expected-PA-weighted lineup features plus separate concentration metrics.

- [ ] **Step 1: Write failing empirical-Bayes and deduplication tests**

```python
small = shrink_rate(observed=0.600, opportunities=5, league_rate=0.260, prior_strength=40)
large = shrink_rate(observed=0.600, opportunities=200, league_rate=0.260, prior_strength=40)
self.assertLess(small.adjusted, 0.31)
self.assertGreater(large.adjusted, 0.52)

missing = shrink_rate(observed=0.600, opportunities=None, league_rate=0.260, prior_strength=40)
self.assertEqual(missing.adjusted, 0.260)
self.assertEqual(missing.confidence, 0.0)
```

Also assert:

- `n` is pitch/velocity opportunity count, never season PA;
- Visual Baseball normalized rows preserve every available pitch response, including forkball and sweeper, as `{pitch_type, avg, opportunities}` rather than collapsing to a top-three list;
- velocity-band rows preserve band boundaries, AVG, and actual opportunities;
- pitch AVG and velocity AVG emit one family contribution;
- season/30/14/7/3-day inputs emit season plus one EWMA residual;
- top-six and full-lineup numbers come from one expected-PA estimate;
- a 3-day window below minimum opportunities is descriptive only;
- changing odds fields cannot change the feature dictionary.

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_features -v`

Expected: FAIL because `features` does not exist.

- [ ] **Step 3: Implement shrunk rate and recency types**

```python
@dataclass(frozen=True)
class ShrunkRate:
    adjusted: float
    opportunities: int
    confidence: float
    source: str


def shrink_rate(*, observed: float | None, opportunities: int | None,
                league_rate: float, prior_strength: float) -> ShrunkRate:
    if observed is None or opportunities is None or opportunities <= 0:
        return ShrunkRate(league_rate, 0, 0.0, "league_prior")
    adjusted = (opportunities * observed + prior_strength * league_rate) / (
        opportunities + prior_strength
    )
    return ShrunkRate(adjusted, opportunities,
                      opportunities / (opportunities + prior_strength), "observed")
```

Calculate EWMA from dated opportunity-weighted observations with half-life from config. Store the season baseline, residual, opportunities, and uncertainty; never expose nested windows as independent model columns.

- [ ] **Step 4: Implement lineup weighting and response-family ownership**

Expected plate-appearance weights must sum to one and decline by lineup slot. Build pitch and velocity subcomponents, shrink each by its own actual opportunity count, then combine them inside one `matchup_response` family. Store dispersion and top-two contribution share separately from the mean.

- [ ] **Step 5: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_features -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/features.py tests/model_v2/test_features.py tests/fixtures/model_v2/lineup_features.json
git commit -m "feat: add sample-aware KBO feature pipeline"
```

---

### Task 14: Leakage-Safe Walk-Forward Fitted Artifacts

**Files:**
- Create: `analysis_tools/model_v2/fit.py`
- Create: `tests/model_v2/test_fit.py`
- Create: `tests/fixtures/model_v2/training_rows.jsonl`

**Interfaces:**
- Consumes: all three Task 7 canonical training-unit families and their sidecar hashes.
- Produces: calendar-month walk-forward folds and content-addressed fitted artifacts.
- Rejects: future rows, audit-window tuning rows, market columns, and prediction-date outcomes.

- [ ] **Step 1: Write failing fold and leakage tests**

Assert that a July validation fold contains only training rows dated before July 1 KST, a month below 30 games joins the next month, and no game appears in two validation folds.

Assert that the starter, team-segment, and reliever/bullpen schemas each match their declared allow-listed features and labels. Rows with `feature_as_of >= scheduled_first_pitch`, unavailable labels, unknown source hashes, audit-window dates in tuning, or IDs present in a prospective enrollment ledger cause `FeatureLeakageError`.

Also assert that adding columns named `odds`, `payout`, `line_movement`, or any undeclared field fails schema validation. Column-name blacklisting is a secondary defense; fitting selects an explicit feature allow-list from the schema hash.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_fit -v`

Expected: FAIL because `fit` does not exist.

- [ ] **Step 3: Implement deterministic fold generation**

```python
def calendar_walk_forward(rows: Sequence[TrainingRow], *, minimum_games: int = 30):
    ordered = sorted(rows, key=lambda row: (row.game_date, row.game_id))
    # Group validation by KST calendar month, joining undersized months forward.
    # Yield Fold(train_ids, validation_ids, cutoff) with max(train_date) < cutoff.
```

All date comparisons use KST-aware timestamps. Fit initial parameters from completed 2024-2025 regular-season rows, validate/calibrate on completed 2026 rows through 2026-06-18, and reject the 2026-06-19 through 2026-07-09 manifest from hyperparameter selection. Select empirical-Bayes `k`, EWMA half-life, regularization, and dispersion only inside historical calendar walk-forward folds.

- [ ] **Step 4: Implement fitted-artifact provenance**

Every fitted artifact records:

- model/feature schema versions;
- training date range and row count;
- source data SHA-256;
- feature list and transformations;
- parameters and selected prior strengths;
- random seed;
- library versions;
- Git commit.

Serialize fitted estimator parameters explicitly; do not rely only on opaque pickle files. If a binary estimator is stored, hash it and keep the JSON contract authoritative.

- [ ] **Step 5: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_fit -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/fit.py tests/model_v2/test_fit.py tests/fixtures/model_v2/training_rows.jsonl
git commit -m "feat: add leakage-safe walk-forward fitting"
```

---

### Task 15: Starter Survival and Collapse Projection

**Files:**
- Create: `analysis_tools/model_v2/starter.py`
- Create: `tests/model_v2/test_starter.py`
- Create: `tests/fixtures/model_v2/starter_training.csv`

**Interfaces:**
- Produces: expected outs/IP, batters faced, H, BB+HBP, HR, SO, runs, exit-before-4/5/6 probabilities, and named collapse-path probabilities.

- [ ] **Step 1: Write failing output and short-sample tests**

Use synthetic starter rows where one established starter has stable six-inning command and one role-uncertain starter has two appearances. Assert:

- probabilities lie in `[0, 1]` and `P(exit<4) <= P(exit<5) <= P(exit<6)`;
- expected IP equals expected outs divided by three;
- the short-sample pitcher remains near the role prior with wider uncertainty;
- strong opposing lineup damage raises expected runs without directly changing identity/role;
- opponent history below configured sample cannot outweigh current component form.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_starter -v`

Expected: FAIL because `starter` does not exist.

- [ ] **Step 3: Implement explainable regularized estimators**

Fit:

- regularized count regressions for outs, BF, H, BB+HBP, HR, SO, and runs;
- ordered exit thresholds from separate logistic models followed by monotonic projection;
- role-specific intercept priors for established starter, swingman, opener, and unknown starter.

The estimator feature list must include season/recent component rates, K-BB%, HR/contact, pitch count and rest, pitch-mix quality/coverage, role certainty, opposing lineup traffic/damage, and times-through-order indicators. Missing pitch mix adds uncertainty and neutral prior, never automatic offense credit.

- [ ] **Step 4: Implement collapse-path classification**

Derive `hit_heavy`, `walk_heavy`, `hr_heavy`, `mixed_collapse`, `command_suppression`, and `traffic_survivor` from the same component distributions. Normalize mutually exclusive collapse paths to their total collapse probability; store suppression/survival separately.

- [ ] **Step 5: Run focused/full tests and inspect coefficients**

```bash
.venv/bin/python -m unittest tests.model_v2.test_starter -v
.venv/bin/python -m unittest discover -s tests -v
```

Expected: all tests pass; fitted artifact lists coefficients and role priors.

- [ ] **Step 6: Commit**

```bash
git add analysis_tools/model_v2/starter.py tests/model_v2/test_starter.py tests/fixtures/model_v2/starter_training.csv
git commit -m "feat: project KBO starter survival and collapse"
```

---

### Task 16: Offense Traffic and Damage Projection

**Files:**
- Create: `analysis_tools/model_v2/offense.py`
- Create: `tests/model_v2/test_offense.py`
- Create: `tests/fixtures/model_v2/offense_lineups.json`

**Interfaces:**
- Produces: expected traffic, conversion, XBH/HR density, GDP/runner drag, lineup adjacency, lower-third extension, and team run-component means.

- [ ] **Step 1: Write failing traffic-versus-damage tests**

Create three lineups:

- high-contact singles lineup with low power and high GDP drag;
- lower-contact lineup with concentrated HR/XBH hitters;
- one lineup containing a `.600` matchup response from fewer than 20 opportunities.

Assert that the first can project high traffic without high conversion, the second can project lower traffic but higher damage, and the small-sample extreme cannot rank above established high-damage hitters after shrinkage.

Also assert that the response score is not simply `(pitch_avg + velocity_avg) / 2`; power, GDP, speed, sample confidence, and batting-order adjacency must change the damage/traffic outputs at their owning stages.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_offense -v`

Expected: FAIL because `offense` does not exist.

- [ ] **Step 3: Implement lineup aggregation**

Build batter traffic from OBP, BB, contact, K avoidance, speed, handedness, and the shrunk response family. Build damage from SLG/ISO proxy, HR/XBH density, response confidence, and adjacency. Apply GDP, CS, and runner-out drag only to conversion, not raw traffic.

Fit regularized count models on the Task 14 walk-forward folds built from Task 7 canonical rows for team traffic, XBH, HR, and runs conditional on traffic. Select Poisson versus negative-binomial dispersion using historical walk-forward deviance only, store coefficients/dispersion in the fitted artifact, and use role/league partial-pooling priors for new hitters. The locked 73-game audit window cannot select model family, coefficients, or priors.

Output one lineup estimate plus report views:

- full lineup expected-PA weighted mean;
- slots 1-6 view derived from the same batter outputs;
- top-two contribution share;
- dispersion;
- lower-third extension.

- [ ] **Step 4: Add lineup-phase confidence caps**

`prelineup` can produce baseball projections but cannot exceed the configured confidence cap or enter final-lineup promotion metrics. Missing key hitter samples shrink to league/role priors and add uncertainty flags.

- [ ] **Step 5: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_offense -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/offense.py tests/model_v2/test_offense.py tests/fixtures/model_v2/offense_lineups.json
git commit -m "feat: separate offense traffic and damage"
```

---

### Task 17: Bullpen Role, Availability, and Inning Exposure

**Files:**
- Create: `analysis_tools/model_v2/bullpen.py`
- Create: `tests/model_v2/test_bullpen.py`
- Create: `tests/fixtures/model_v2/bullpen_usage.json`

**Interfaces:**
- Produces: reliever tier, availability probability, expected entry by inning, bridge quality, late quality, and low-leverage exposure.

- [ ] **Step 1: Write failing tier and workload tests**

Fixtures must prove:

- Tier A/B leverage arms affect close-game innings more than Tier C/D arms;
- two consecutive appearances ending on the immediately previous day sharply reduce availability;
- 14 pitches on day -3 and 32 pitches on day -2 followed by rest on day -1 reduce but do not zero availability;
- usage by non-core relievers does not create a large team bullpen penalty;
- starter early-exit probability increases bridge and low-tier exposure;
- a likely blowout exposes lower tiers even when Tier A is rested.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_bullpen -v`

Expected: FAIL because `bullpen` does not exist.

- [ ] **Step 3: Implement stable role tiers**

Classify tiers from training-only leverage usage, save/hold role, inherited-runner usage, and component quality:

- Tier A: closer/highest-leverage setup;
- Tier B: trusted bridge/setup;
- Tier C: middle/conditional leverage;
- Tier D: low-leverage, mop-up, or insufficient-trust role.

Store the evidence and effective date for each tier. A single bad outing cannot change a tier.

- [ ] **Step 4: Implement availability and inning mixture**

Availability uses appearances, pitch counts, consecutive days, rest day, and role. Combine it with starter exit distributions to produce inning 5-9 role-mixture probabilities. Missing usage uses a neutral availability prior plus wider uncertainty.

- [ ] **Step 5: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_bullpen -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/bullpen.py tests/model_v2/test_bullpen.py tests/fixtures/model_v2/bullpen_usage.json
git commit -m "feat: model KBO bullpen roles and availability"
```

---

### Task 18: Defense, Catcher, Park, and Weather Context

**Files:**
- Create: `analysis_tools/model_v2/context.py`
- Create: `tests/model_v2/test_context.py`
- Create: `tests/fixtures/model_v2/game_contexts.json`

**Interfaces:**
- Produces: versioned conversion modifiers and uncertainty for defense, catcher control, park, roof state, and weather.
- Uses neutral priors when data is missing and cannot create a strong pick by itself.

- [ ] **Step 1: Write failing context-ownership tests**

Assert:

- missing park/weather returns multiplier `1.0` plus `missing_context` uncertainty;
- an indoor/closed-roof game ignores wind and precipitation fields;
- park factors dated after first pitch are rejected;
- defense and catcher control modify conversion/runner advancement, not raw batter traffic;
- weather carry affects HR/XBH conversion but does not alter player pitch-response AVG;
- context-only changes cannot move confidence above the configured strong-pick cap.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_context -v`

Expected: FAIL because `context` does not exist.

- [ ] **Step 3: Implement a source-neutral context adapter**

Define `GameContextInput` with venue ID, roof state, park-factor version/effective date, temperature, wind speed/direction, humidity, precipitation, defense estimate, catcher stolen-base/runner-control estimate, timestamps, and source hashes. Reject any source timestamp at or after first pitch for a final artifact.

Return separate `traffic_multiplier`, `xbh_multiplier`, `hr_multiplier`, `runner_conversion_modifier`, and uncertainty. Keep `traffic_multiplier=1.0` for defense/weather-only evidence so those signals cannot be counted in both traffic and conversion.

- [ ] **Step 4: Add neutral fallback and optional park-project integration**

The external park-factor project is optional. If a versioned daily factor exists, validate and use it; otherwise use the configured neutral prior. Missing context can widen simulation dispersion and lower confidence, but cannot point to over, under, or either team.

- [ ] **Step 5: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_context -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/context.py tests/model_v2/test_context.py tests/fixtures/model_v2/game_contexts.json
git commit -m "feat: add KBO game context modifiers"
```

---

### Task 19: Deterministic Segment Simulation

**Files:**
- Create: `analysis_tools/model_v2/simulation.py`
- Create: `tests/model_v2/test_simulation.py`
- Create: `tests/fixtures/model_v2/simulation_input.json`

**Interfaces:**
- Produces: 10,000+ joint score draws, first-five/full-game summaries, winner/margin probabilities, run percentiles, starter source, and bullpen entry bands.

- [ ] **Step 1: Write failing reproducibility and segment tests**

Assert:

- same input artifact/model version/seed -> byte-identical summary and draw hash;
- changing only late bullpen quality leaves first-five outputs unchanged;
- changing starter expected outs changes both first-five and bullpen exposure coherently;
- full-game runs equal first-five plus late-segment runs in every draw;
- percentiles are ordered and probabilities are bounded;
- neutral park/weather leaves team means unchanged and adds uncertainty rather than direction.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_simulation -v`

Expected: FAIL because `simulation` does not exist.

- [ ] **Step 3: Implement one seeded simulation graph**

Use `numpy.random.default_rng(stable_seed)` where `stable_seed` is derived from configured seed, game ID, model version, and `baseball_input_hash`. The baseball hash must exclude odds, payouts, market movement, and threshold values; changing any of those fields must reuse the same baseball draws. Draw starter duration first, then starter traffic/damage, bridge exposure, and late relief. Use shared park/weather draws plus team-specific components.

Do not run separate simulations for side, handicap, and totals. Persist one draw hash and summaries at 10th, 15th, 25th, 50th, 75th, 85th, and 90th percentiles.

- [ ] **Step 4: Add source/timing summaries**

From draw-level components, report the modal primary scoring source, starter-collapse side/path, median first bullpen entry, and probability of close versus separation margin.

- [ ] **Step 5: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_simulation -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/simulation.py tests/model_v2/test_simulation.py tests/fixtures/model_v2/simulation_input.json
git commit -m "feat: simulate coherent KBO game distributions"
```

---

### Task 20: Threshold-Only Market Translation and Projection CLI

**Files:**
- Create: `analysis_tools/model_v2/market.py`
- Modify: `analysis_tools/market_lines.py`
- Modify: `tests/test_market_lines.py`
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Create: `tests/model_v2/test_market.py`
- Create: `tests/model_v2/test_projection_cli.py`
- Create: `tests/fixtures/model_v2/fitted_model.json`
- Create: `tests/fixtures/model_v2/market_thresholds.json`

**Interfaces:**
- Produces: straight side, fixed `+/-1.5`, first-five, and U/O probabilities from one simulation.
- Produces: immutable threshold snapshots from Betman totals, OddsPortal moneyline/exact `+/-1.5`, and optional manual Totocan total fallback.
- CLI: `tools/model_v2.py project --pregame ... --fitted ... [--thresholds ...]`.

- [ ] **Step 1: Write failing market-isolation tests**

```python
base = run_projection(pregame_with_odds(1.50), fitted_model, thresholds)
changed_odds = run_projection(pregame_with_odds(2.40), fitted_model, thresholds)
self.assertEqual(base.baseball_projection_bytes, changed_odds.baseball_projection_bytes)

changed_line = run_projection(
    pregame_with_odds(1.50), fitted_model, thresholds.model_copy(update={"total": 9.5})
)
self.assertEqual(base.win_probability, changed_line.win_probability)
self.assertNotEqual(base.over_probability, changed_line.over_probability)
```

Also assert `+/-2.5` is rejected, `+/-1.5` is accepted, and opposite teams cannot both appear as side/handicap priorities for the same game. Same-team moneyline and same-team `-1.5` may coexist before final ranking. Refreshing a market snapshot, its source URL, fetched-at value, content hash, or payout must not change `baseball_input_hash` or simulation draw hash.

Add missing-threshold tests:

- with no threshold file, the baseball projection and simulation succeed byte-for-byte, `market_evaluation` is absent or explicitly unavailable, and no U/O, handicap, or market priority is emitted;
- with only a total line, only the total product is evaluated;
- with only exact `+/-1.5`, only that handicap product is evaluated;
- a missing full-game or first-five total is never replaced with an arbitrary default line;
- every unavailable product carries a machine-readable data-quality reason and the Korean renderer shows it as unavailable, not as a pick.

- [ ] **Step 2: Run and verify failure**

Run:

```bash
.venv/bin/python -m unittest tests.model_v2.test_market tests.model_v2.test_projection_cli -v
```

Expected: FAIL because market/CLI modules are missing.

- [ ] **Step 3: Implement pure threshold translation**

The market module accepts only simulation draws and threshold identifiers/values. It computes:

- home/away/tie probabilities;
- home and away cover probabilities at exactly 1.5;
- first-five side and total probabilities;
- full-game over/under/push probabilities;
- mutually consistent product candidates.

Threshold translation is optional and product-specific. The projection pipeline always writes the baseball projection first. When no valid threshold snapshot is supplied, it omits market grading/ranking and records `thresholds_unavailable`; when a partial snapshot is supplied, it evaluates only products whose exact threshold is present. It never synthesizes a total, infers `+/-1.5` from another handicap, or converts an unavailable market into a neutral-confidence pick.

Prices, payouts, movement, market source URLs, fetched-at timestamps, and market snapshot hashes stay in a separate provenance subtree never passed to feature building, fitted estimators, `baseball_input_hash`, seed derivation, or simulation. The baseball hash is computed from an allow-listed baseball payload, not by deleting a few known odds keys.

Extend the imported Task 0 cache so a final threshold snapshot is immutable/content-addressed. Betman supplies full-game and first-five totals, OddsPortal supplies moneyline team mapping and exact full-game `+/-1.5`, and a schema-validated local Totocan snapshot may fill a missing total only. Odds and payouts are retained for provenance but never influence product probability or rank.

- [ ] **Step 4: Implement the end-to-end projection command**

Command flow:

1. validate and identity-lock pregame artifact;
2. load fitted artifact and verify feature-schema hash;
3. build baseball features;
4. project starter/offense/bullpen and Task 18 defense/catcher/park/weather context;
5. pass every segment plus the context projection into one simulation;
6. apply only the supplied valid thresholds, or record market evaluation as unavailable;
7. write immutable pregame prediction revision;
8. render Korean analysis JSON/Markdown without English shorthand labels.

Add a cache-to-threshold command:

```bash
.venv/bin/python tools/market_lines.py fetch --date YYYY-MM-DD --refresh
.venv/bin/python tools/model_v2.py build-thresholds \
  --date YYYY-MM-DD \
  --market-cache cache/market-lines/YYYY-MM-DD.json \
  --output data/pregame/YYYY-MM-DD/market-thresholds.json
```

- [ ] **Step 5: Run focused/full tests and a fixture projection**

```bash
.venv/bin/python -m unittest tests.model_v2.test_market tests.model_v2.test_projection_cli -v
.venv/bin/python tools/model_v2.py project \
  --config config/model_v2.yaml \
  --pregame tests/fixtures/model_v2/simulation_input.json \
  --fitted tests/fixtures/model_v2/fitted_model.json \
  --thresholds tests/fixtures/model_v2/market_thresholds.json \
  --output /tmp/kbo-v2-projection.json
.venv/bin/python tools/model_v2.py project \
  --config config/model_v2.yaml \
  --pregame tests/fixtures/model_v2/simulation_input.json \
  --fitted tests/fixtures/model_v2/fitted_model.json \
  --output /tmp/kbo-v2-baseball-only.json
.venv/bin/python -m json.tool /tmp/kbo-v2-projection.json >/dev/null
.venv/bin/python -m json.tool /tmp/kbo-v2-baseball-only.json >/dev/null
.venv/bin/python -m unittest discover -s tests -v
```

Expected: both commands produce the same baseball projection/draw hash; the first has threshold-derived market fields and the second has none plus an explicit data-quality warning. All tests pass.

- [ ] **Step 6: Commit**

```bash
git add analysis_tools/market_lines.py tests/test_market_lines.py analysis_tools/model_v2/market.py analysis_tools/model_v2/cli.py tools/model_v2.py tests/model_v2/test_market.py tests/model_v2/test_projection_cli.py tests/fixtures/model_v2/fitted_model.json tests/fixtures/model_v2/market_thresholds.json
git commit -m "feat: translate KBO simulations into isolated markets"
```

---

## Phase D: Baselines, Shadow Evaluation, and Promotion

### Task 21: Non-Market Baselines and Metric Evaluation

**Files:**
- Create: `analysis_tools/model_v2/baselines.py`
- Create: `analysis_tools/model_v2/evaluate.py`
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Create: `tests/model_v2/test_baselines.py`
- Create: `tests/model_v2/test_evaluate.py`
- Create: `tests/fixtures/model_v2/evaluation_games.jsonl`

**Interfaces:**
- Produces: run MAE, starter IP/runs MAE, total MAE, win/UO Brier, calibration, script distribution, and segment-transfer error.
- Compares V1 only on fields V1 actually emitted; compares V2 numeric fields with declared non-market baselines.

- [ ] **Step 1: Write failing baseline tests**

Assert the runs baseline is the mean of team season-to-date scoring and opponent season-to-date allowance, with only the training-frozen home/league run environment adjustment. Assert that lineup, starter, bullpen, pitch response, recent form, odds, and same-day result fields are absent.

Assert the win baseline uses the same fixed score-distribution family as V2 but only the two baseline run means.

- [ ] **Step 2: Write failing metric tests**

Use hand-computable fixtures:

```python
self.assertAlmostEqual(mean_absolute_error([4.0, 2.0], [5, 0]), 1.5)
self.assertAlmostEqual(brier_score([0.8, 0.3], [1, 0]), 0.065)
```

Also assert:

- V1 rows without probabilities do not enter Brier denominators;
- V1 rows without explicit score projections do not enter score MAE;
- script grade and market hit are separate columns;
- correct total/wrong source is counted separately;
- first-five/full-game transfer error is explicit;
- candidate/scored/excluded denominators are printed.

- [ ] **Step 3: Run and verify failure**

Run:

```bash
.venv/bin/python -m unittest tests.model_v2.test_baselines tests.model_v2.test_evaluate -v
```

Expected: FAIL because baseline/evaluation modules are missing.

- [ ] **Step 4: Implement baselines and metric denominators**

Every metric result must contain `value`, `eligible_n`, `excluded_n`, and exclusion reasons. A metric with no eligible comparator is `null`, never zero and never fabricated.

Implement probability calibration buckets with fixed edges `[0.0, 0.1, ..., 1.0]`. Preserve pushes and ties as explicit outcomes rather than forcing wins/losses.

- [ ] **Step 5: Add `fit` and `evaluate` CLI commands**

```bash
.venv/bin/python tools/model_v2.py fit \
  --config config/model_v2.yaml \
  --training-root data/training \
  --training-through-season 2025 \
  --validation-start 2026-01-01 \
  --validation-end 2026-06-18 \
  --output data/fitted/v2-initial.json

.venv/bin/python tools/model_v2.py evaluate \
  --predictions data/pregame \
  --postgame data/postgame \
  --v1 data/shadow/v1 \
  --enrollment data/shadow/enrollment.jsonl \
  --output reports/model_v2/evaluation.json
```

The fit command must print training/validation date ranges and data hashes. It must reject any row in the locked 73-game diagnostic window from hyperparameter tuning.

- [ ] **Step 6: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_baselines tests.model_v2.test_evaluate -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/baselines.py analysis_tools/model_v2/evaluate.py analysis_tools/model_v2/cli.py tools/model_v2.py tests/model_v2/test_baselines.py tests/model_v2/test_evaluate.py tests/fixtures/model_v2/evaluation_games.jsonl
git commit -m "feat: evaluate KBO V2 against declared baselines"
```

---

### Task 22: Frozen V1 Shadow Capture and Prospective Enrollment

**Files:**
- Create: `analysis_tools/model_v2/v1_shadow.py`
- Modify: `analysis_tools/model_v2/fit.py`
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Create: `tests/model_v2/test_v1_shadow.py`
- Create: `tests/fixtures/model_v2/v1_categorical_output.json`

**Interfaces:**
- Captures the unchanged V1's actual categorical/narrative output before first pitch without inventing numeric fields.
- Anchors prospective eligibility to a committed implementation version and append-only enrollment time.
- Enrolls a game only when matching V1 and V2 final artifacts both existed before first pitch and after shadow start.

- [ ] **Step 1: Write failing V1 capture and enrollment tests**

Assert:

- V1 side, exact `+/-1.5`, first-five, U/O, explicit score/range, and narrative source claims round-trip;
- absent win probability, starter IP, run interval, and score remain `None`;
- capture at or after first pitch is rejected;
- an artifact generated for a past game after shadow start is retrospective even if its payload claims an earlier `generated_at`;
- enrollment requires immutable-store timestamps, hashes, same game ID, same threshold snapshot, and both V1/V2 captures before first pitch;
- enrollment is append-only and a game ID cannot be replaced;
- any row whose first pitch is at or after shadow start is rejected from later fitting/tuning, even if it was never enrolled;
- a V2 artifact whose fitted revision, parameter hash, config hash, feature-schema hash, or code commit differs from the shadow epoch is rejected.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_v1_shadow -v`

Expected: FAIL because V1 shadow capture does not exist.

- [ ] **Step 3: Implement immutable shadow-start and V1 capture contracts**

`shadow-start.json` contains schema version, V2 implementation Git commit, created-at KST timestamp, config hash, feature-schema hash, fitted-artifact revision and parameter hash, V1 freeze hash, and artifact-store revision. It is written once and cannot be backdated or replaced.

`capture-v1` accepts a structured file produced by the existing V1 analysis workflow plus exact source narrative/hash. It validates only fields V1 emitted. It does not run V2 estimators and does not add probabilities, expected innings, or missing score ranges.

The enrollment ledger records append time from the artifact store, not a caller-supplied time. Require `shadow_start <= stored_at < scheduled_first_pitch` for both models and require every V2 model/config/code hash to equal the epoch pins.

- [ ] **Step 4: Wire commands and fitting exclusion**

```bash
.venv/bin/python tools/model_v2.py capture-v1 \
  --shadow-start data/shadow/shadow-start.json \
  --input data/shadow/inbox/YYYY-MM-DD/GAME_ID-v1.json \
  --output-root data/shadow/v1

.venv/bin/python tools/model_v2.py enroll-shadow \
  --shadow-start data/shadow/shadow-start.json \
  --v1 data/shadow/v1/YYYY-MM-DD/GAME_ID.json \
  --v2 data/pregame/YYYY-MM-DD/GAME_ID.json \
  --ledger data/shadow/enrollment.jsonl
```

`fit.py` accepts `shadow-start.json` plus the enrollment ledger and rejects every row with scheduled first pitch at or after the epoch start from fitting, hyperparameter selection, recency calibration, or reference-stat generation. Enrollment status is irrelevant to this exclusion.

Changing fitted parameters, feature schema, config, or implementation commit requires closing the current epoch and creating a new immutable `shadow-start` artifact. Promotion metrics never combine epochs.

- [ ] **Step 5: Run tests and commit the implementation**

```bash
.venv/bin/python -m unittest tests.model_v2.test_v1_shadow -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/v1_shadow.py analysis_tools/model_v2/fit.py analysis_tools/model_v2/cli.py tools/model_v2.py tests/model_v2/test_v1_shadow.py tests/fixtures/model_v2/v1_categorical_output.json
git commit -m "feat: capture prospective frozen V1 comparisons"
```

Do not create the real shadow-start artifact in this task. Task 24 creates it only after the complete E2E suite and final implementation commit. Tests use a fixture start artifact.

---

### Task 23: Prospective Shadow Blocks and Deterministic Promotion Gate

**Files:**
- Modify: `analysis_tools/model_v2/evaluate.py`
- Create: `tests/model_v2/test_promotion.py`
- Create: `tests/fixtures/model_v2/promotion_100_games.jsonl`

**Interfaces:**
- Produces: 30-game chronological shadow blocks, aggregate gate results, block stability, and team/park/week leave-one-group-out sensitivity.
- Never promotes on diagnostic or retrospectively regenerated predictions.

- [ ] **Step 1: Write failing shadow-block tests**

Assert that eligible final-lineup games are sorted by official KST first pitch then game ID, assigned once to non-overlapping 30-game blocks, and that a 10-game trailing block contributes to aggregate metrics but not block stability.

Read candidates only from the Task 22 append-only enrollment ledger. Verify every row against `shadow-start.json`, V1/V2 artifact hashes, immutable store timestamps, scheduled first pitch, shared threshold hash, and official postgame revision before assigning a block.

Require one fitted-artifact revision, parameter hash, config hash, feature-schema hash, and implementation commit across the entire evaluated epoch. Mixed epochs are rejected rather than pooled.

Reject pre-shadow, unenrolled, retrospectively generated/backdated, prelineup, post-first-pitch, identity-conflict, leakage, canceled, and non-final rows with explicit reasons. Assert no enrolled game ID appears in a fitted artifact's training or calibration row hashes.

- [ ] **Step 2: Write failing promotion tests**

Create one 100-game fixture that passes every gate and variants that fail exactly one gate:

- fewer than 100 eligible games or fewer than three completed 30-game blocks;
- aggregate C-rate improvement below 3 percentage points;
- fewer than two of first three blocks improve;
- one block worse by more than 5 points;
- starter or team-run numeric baseline not beaten;
- win-probability Brier baseline not beaten;
- V1 explicit score MAE worsens on its eligible subset;
- odds isolation test failure;
- leakage, immutable snapshot, or identity-lock test failure;
- remove-one-team sensitivity flips C-rate improvement;
- remove-one-park or ISO-week leaves fewer than 60 games.
- any leave-one-team, park, or week subset flips starter IP MAE, starter-runs MAE, team-runs MAE, or win-probability Brier delta above zero.

- [ ] **Step 3: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_promotion -v`

Expected: FAIL because promotion functions are missing.

- [ ] **Step 4: Implement gate results as data, not booleans alone**

```python
@dataclass(frozen=True)
class GateResult:
    name: str
    passed: bool
    observed: float | int | None
    required: str
    eligible_n: int
    evidence: tuple[str, ...]
```

The final decision is `PROMOTE` only when every mandatory gate passes. `DEFER` covers insufficient sample or sensitivity size. `REJECT` covers a completed sample that fails a performance or isolation gate.

For leave-one-group-out analysis, define groups exactly as the spec: each team removes all games involving it, each park removes home games there, and each KST Monday-Sunday week removes that week's games. Evaluate groups represented by at least five games; require at least 60 remaining.

- [ ] **Step 5: Add machine-readable and Markdown promotion reports**

Write every gate, denominator, comparator, block result, and leave-one-out result. Never print a single overall win rate without its eligible product and threshold definition.

- [ ] **Step 6: Run tests and commit**

```bash
.venv/bin/python -m unittest tests.model_v2.test_promotion -v
.venv/bin/python -m unittest discover -s tests -v
git add analysis_tools/model_v2/evaluate.py tests/model_v2/test_promotion.py tests/fixtures/model_v2/promotion_100_games.jsonl
git commit -m "feat: enforce prospective KBO V2 promotion gates"
```

---

### Task 24: End-to-End Commands, Korean Daily Output, and Acceptance Verification

**Files:**
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Create: `docs/model-v2.md`
- Create: `tests/model_v2/test_end_to_end.py`
- Create: `tests/fixtures/model_v2/e2e_game/`
- Generate after final code commit: `data/shadow/shadow-start.json`

**Interfaces:**
- One command can validate the audit population.
- One command can create a final pregame projection from local snapshots.
- One command can attach a postgame result and grade the script.
- One command can evaluate shadow promotion.

- [ ] **Step 1: Write a failing end-to-end fixture test**

The fixture workflow must:

1. load local lineup/Visual/batting-cycle/bullpen/defense/catcher/park/weather/threshold snapshots;
2. identity-lock one game;
3. create a final pregame artifact before first pitch;
4. project and simulate;
5. change odds and prove projection bytes are unchanged;
6. change only total threshold and prove only market fields change;
7. remove the threshold snapshot and prove the same baseball projection is produced with no product table picks and an explicit unavailable reason;
8. normalize a postgame fixture;
9. write an audit artifact;
10. render Korean Markdown containing matchup, starter handedness/pitch mix, numeric pitch/velocity response, batting cycles, bullpen state, defense/catcher and park/weather status, product table, score distribution, and priority list.

Run the fixture once with a non-neutral context snapshot and once with the context files removed. Assert the non-neutral modifiers reach simulation inputs, while the missing case uses neutral multipliers plus higher uncertainty and a confidence cap.

Assert no raw English shorthand such as `hit-heavy`, `collapse watch`, or `HR/SLG under veto` appears in the Korean output.

- [ ] **Step 2: Run and verify failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_end_to_end -v`

Expected: FAIL until all command wiring and renderer behavior are complete.

- [ ] **Step 3: Complete CLI subcommands and exit codes**

Required subcommands:

```text
build-manifest
cache-sources
preflight-sources
build-training-data
build-reference-stats
validate-reference-stats
backfill
validate-audit
fit
build-thresholds
project
start-shadow
capture-v1
enroll-shadow
attach-postgame
grade
report-audit
evaluate
promotion
```

Use exit code `0` for success, `2` for invalid user input/config, `3` for data-quality/identity conflict, and `4` for leakage or immutable-snapshot violation. Error messages must name the game ID, field, source, and corrective action.

- [ ] **Step 4: Write operator documentation**

`docs/model-v2.md` must document:

- virtual environment setup;
- allowed source snapshots and required timestamps;
- final-lineup workflow;
- Betman U/O threshold and OddsPortal `+/-1.5` threshold roles;
- odds isolation;
- Visual Baseball caching and actual opportunity counts;
- audit/backfill commands;
- fitting date boundaries;
- shadow-mode and promotion commands;
- error recovery without overwriting immutable evidence;
- data that must never be committed.

- [ ] **Step 5: Run the end-to-end and full suites twice**

```bash
.venv/bin/python -m unittest tests.model_v2.test_end_to_end -v
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m unittest discover -s tests -v
```

Expected: both full runs pass with the same deterministic draw hashes.

- [ ] **Step 6: Run acceptance checks against the real audit artifacts**

```bash
.venv/bin/python tools/model_v2.py validate-audit \
  --manifest data/audit-inputs/audit-window.json \
  --artifact-root data --expected-count 73

.venv/bin/python tools/model_v2.py report-audit \
  --artifact-root data/audits \
  --output reports/model_v2

cmp analysis-model/main.md analysis-model/versions/v1-frozen.md
git diff --check
git status --short
```

Expected:

- candidate count is exactly 73;
- scored/excluded/A/B/C counts are explicit;
- every scored game points to immutable pregame and official postgame revisions;
- counterfactual postgame analyses are absent;
- V1 bytes still match the frozen snapshot;
- every promotion-eligible row is anchored to `data/shadow/shadow-start.json` and the append-only enrollment ledger;
- no credentials/raw session data are staged.

- [ ] **Step 7: Commit documentation and final wiring**

```bash
git add analysis_tools/model_v2/cli.py tools/model_v2.py docs/model-v2.md tests/model_v2/test_end_to_end.py tests/fixtures/model_v2/e2e_game
git commit -m "feat: complete KBO V2 audit and projection workflow"
```

- [ ] **Step 8: Start the prospective clock after the final implementation commit**

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python tools/model_v2.py start-shadow \
  --implementation-commit "$(git rev-parse HEAD)" \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --v1-freeze analysis-model/versions/v1-frozen.json \
  --output data/shadow/shadow-start.json
git add data/shadow/shadow-start.json
git commit -m "data: anchor KBO V2 prospective shadow start"
```

No game whose official first pitch precedes this immutable artifact's store time can enter promotion metrics.

---

## Final Verification Checklist

- [ ] `.venv/bin/python -m unittest discover -s tests -v` passes twice.
- [ ] `git diff --check` reports no whitespace errors.
- [ ] `cmp analysis-model/main.md analysis-model/versions/v1-frozen.md` exits 0.
- [ ] The locked audit manifest contains exactly 73 unique candidates.
- [ ] Candidate, scored, excluded, A, B, and C counts are all reported.
- [ ] Every scored artifact was generated before first pitch and has source hashes.
- [ ] Missing legacy predictions remain null/unscorable rather than invented.
- [ ] Actual pitch/velocity opportunities drive shrinkage.
- [ ] First-five output is invariant to late-bullpen-only changes.
- [ ] Same seed and revision reproduce the same draw hash.
- [ ] Odds perturbation leaves baseball projections byte-identical.
- [ ] Threshold perturbation changes only product evaluation.
- [ ] Only `+/-1.5` full-game handicap is accepted.
- [ ] V2 promotion remains impossible before 100 eligible prospective games.
- [ ] No raw session JSONL, authenticated source, credential, or browser state is tracked.

## Execution Milestones

1. **Audit foundation ready:** Tasks 0-8 pass; current V1 is frozen and artifacts/grades are reproducible.
2. **Historical audit published:** Tasks 9-12 pass; 73 candidates are accounted for and formal reports exist.
3. **V2 shadow-capable:** Tasks 13-20 pass; one final snapshot produces coherent first-five/full-game products.
4. **Promotion-capable:** Tasks 21-24 pass; frozen V1 capture, prospective enrollment, and all gates are machine-verifiable.

Do not start Task 13 until the Task 11 real audit validation succeeds. Do not claim V2 improvement from the locked 73-game diagnostic set. Do not replace V1 until Task 23 returns `PROMOTE` from prospectively enrolled data.
