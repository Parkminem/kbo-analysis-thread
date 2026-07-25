# Final Review Fix Report

## Status

`COMPLETE`

All eight Important findings in `final-review-fix-brief.md` are implemented
with tests. The approved July 24 contract is enforced as 81 source-backed raw
Visual profiles, two `weighted_only` profiles, and seven approved exclusions.
The two weighted-only profiles preserve frozen pregame weighted evidence but
do not satisfy raw readiness or raw parity.

Worktree:
`/Users/minhyeok/workspaces/analytical_app/.worktrees/confirmed-lineup-operational-sla`

Branch: `codex/confirmed-lineup-operational-sla`

Implementation start HEAD:
`351cbcea9c96d3204c7f90fa48ff4b8c5529ff46`

Review base:
`b04e1a573a6268c46d19876b6f9c6d84e2160ab3`

## Finding Resolution

### 1. Persisted End-to-End SLA Epoch

- Added `final_request_received_at` to persisted operation state.
- `final` records the epoch once; `resume` derives its remaining absolute
  budget from that original wall-clock timestamp.
- Resume cannot grant a fresh ten-minute window.
- V1 waiting is completed as operator wait and remains separate from external
  and compute time.
- Delayed-resume tests cover budget continuity and timing categories.

### 2. One 90-Second Targeted Source Deadline

- Added `targeted_source_seconds=90.0` to `TimeBudget`.
- Initial source fetch and the single retry share one monotonic deadline.
- The source deadline remains subordinate to the operation-wide remaining
  budget.
- Results that arrive after the shared deadline are discarded.
- Deterministic tests cover initial-plus-retry timing and late results.

### 3. Candidate-Roster Prefetch

- Added an optional canonical `candidate_roster` CLI/input contract.
- Candidate identity and player-to-game relationships are validated and bound
  into immutable operation context.
- Prepare warms expected and candidate players together.
- Candidate roster and source readiness artifacts are persisted.
- Legacy contexts without candidates remain valid.
- Final processing stays delta-only and reuses prepared raw evidence.

### 4. Raw Visual Season and Freshness

- Raw and weighted Visual profiles require an integer season equal to the game
  season.
- Season-cumulative freshness is defined by the local first-pitch date:
  observation dates from 0 through 15 calendar days old are accepted.
- Observations must be strictly before first pitch.
- Future, stale, wrong-season, and invalid-season profiles are rejected.
- Legacy seasonless evidence migrates to `missing`.
- `weighted_only` never satisfies readiness or parity.

### 5. Field-Level Market Authority

- Added `analysis_tools/pregame_pipeline/market_authority.py`.
- Required threshold fields are full-game total, first-five total, exact
  full-game `+/-1.5` handicap, and side.
- Betman is authoritative for both totals.
- OddsPortal is authoritative for moneyline favorite/side and exact handicap.
- Every field is bound to source identity and immutable source hash.
- Price/odds fields are rejected from model-facing thresholds.
- Compiler, frozen bundle, orchestrator, and publisher revalidate authority.
- Missing, wrong-source, wrong-handicap, inconsistent, and price-injected
  inputs block operational publication.
- The deprecated direct replay builder remains compatible without weakening
  operational compiler/orchestrator/publisher enforcement.
- Multi-game V2 cache records are keyed by game plus frozen input identity, so
  one cached game cannot overwrite another.

### 6. Game-Scoped Partial Workflow

- Visual work items retain player-to-game mappings through fetch, retry,
  compile, metrics, and result reporting.
- Source failures are scoped to affected games.
- Unaffected games continue through bundle construction, V2, parity, and
  staging.
- Authority artifacts are sliced consistently to eligible games.
- A five-game regression proves four unaffected games continue when one game
  has a Visual source failure.

### 7. Truly Raw July 24 Visual Fixture

- Added immutable sanitized
  `tests/pregame_operations/fixtures/2026-07-24/raw-visual-profiles.json`.
- Raw profile count: 81.
- Weighted-only count: 2.
- Approved exclusion count: 7.
- Weighted-only identities:
  - sanitized `T07-H8`, public `52415`, 이재현
  - sanitized `T09-H5`, public `65898`, 김웅빈
- Raw source distribution:
  - July 18 prelineup raw cache: 68
  - July 21 addendum raw cache: 7
  - July 9 confirmed raw cache: 4
  - July 24 prepared player index with complete source rows: 2
- Every raw fixture profile includes actual `stuffStats` rows with `total` and
  actual `velocityAvg` rows with `abs`.
- Tests independently recompute pitch and velocity weighted averages and
  opportunities for all 81 profiles.
- Tests recompute every raw row hash and bind it to a listed source artifact
  hash.
- No raw rows are reconstructed from weighted aggregates.
- The subset contains no postgame outcome, credential/session data, absolute
  path, or mutable cache path.
- Fixture file SHA-256:
  `5896dc67d8d5217e76e5d9d35855f0326bc19428a96dfe472f65af8efdbfccca`
- Fixture body hash:
  `1bf38c1a439fcd555646874b56e182abc76ec678ccf8c54ee3ccd6f2f00a4c23`
- Golden outcome: three games completed/staged, two games blocked, three V2
  projections, parity passed at `1e-9`, and no final publication.

### 8. Race-Safe Operation State Persistence

- Added an operation-scoped advisory lock on the pinned operation directory
  inode and monotonic state generation.
- Read-modify-write transitions execute while the operation directory is
  pinned by a no-follow descriptor.
- State and operation-artifact temporary files are created descriptor-relative
  with `O_EXCL` and `O_NOFOLLOW`, fsynced, identity-checked, and atomically
  renamed relative to the pinned directory.
- Parent inode identity is validated before linearization.
- Stale direct writes fail generation CAS.
- Legacy generationless schema-v1 states load as generation zero and migrate
  on their next write.
- Tests cover synchronized concurrent updates, stale generation, symlinked
  parent, parent swap at commit, interrupted write cleanup, and legacy
  migration.

## Residual Re-review Resolution

The scoped re-review after commit `5a7936c` reported four additional Important
findings. They are resolved as follows:

1. Repeating `final` with the same input preserves the existing running
   `awaiting_v1` checkpoint and its original operator-wait start.
2. `visual-progress.json` persists `source_window_started_at`; process
   interruption and resume receive only the remainder of the original
   90-second source window. Legacy attempted progress without that epoch fails
   closed.
3. Raw-profile descriptors merge canonical candidate player-to-game
   relationships before building an implicit Visual manifest.
4. The operation directory inode is the commit lock, and all runner operation
   artifacts use descriptor-relative, identity-checked atomic replacement.

Regression tests cover repeated final calls, interrupted source-window resume,
implicit candidate prefetch, named-lock substitution, and artifact parent
replacement.

## Verification Evidence

All commands used `.venv/bin/python -m unittest`; `pytest` was not used.

- Focused operations:
  `Ran 215 tests in 37.390s` - `OK`
- Focused pipeline:
  `Ran 213 tests in 53.490s` - `OK`
- Golden and performance gates:
  `Ran 11 tests in 30.196s` - `OK`
- Full repository suite:
  `Ran 1411 tests in 121.269s` - `OK`
- Protected compatibility regressions:
  `Ran 11 tests in 0.511s` - `OK`
- Focused bundle/publisher/authority:
  `Ran 79 tests in 21.739s` - `OK`
- `py_compile`: 21 changed Python files - `OK`
- `git diff --check` - `OK`
- Sanitized fixture audit:
  `raw=81 weighted_only=2 exclusions=7` - `OK`
- Dependency manifest audit - no changed dependency file
- Protected-file diff audit - no changes to:
  - `tools/build_daily_v2_bundle.py`
  - `tests/model_v2/test_daily_replay_bundle.py`

The full run emitted Python 3.14's non-failing multiprocessing `fork`
deprecation warning; it did not affect test results.

## Changed Files

The completed branch contains 38 intended files: one frozen-model artifact,
14 production/tool files, 19 test/support/fixture files, three documentation
files, and this report. It adds no dependency.

Production:

- `analysis-model/versions/v1-frozen.json`
- `analysis_tools/pregame_operations/__init__.py`
- `analysis_tools/pregame_operations/cli.py`
- `analysis_tools/pregame_operations/compiler.py`
- `analysis_tools/pregame_operations/contracts.py`
- `analysis_tools/pregame_operations/report.py`
- `analysis_tools/pregame_operations/runner.py`
- `analysis_tools/pregame_operations/state.py`
- `analysis_tools/pregame_operations/v1_slate.py`
- `analysis_tools/pregame_operations/visual.py`
- `analysis_tools/pregame_pipeline/bundle.py`
- `analysis_tools/pregame_pipeline/market_authority.py`
- `analysis_tools/pregame_pipeline/orchestrator.py`
- `analysis_tools/pregame_pipeline/publisher.py`
- `tools/pregame_day.py`

Tests and fixtures:

- `tests/model_v2/test_rule_map.py`
- `tests/pregame_operations/__init__.py`
- `tests/pregame_operations/fixtures/2026-07-24/fixture-manifest.json`
- `tests/pregame_operations/fixtures/2026-07-24/raw-visual-profiles.json`
- `tests/pregame_operations/fixtures/2026-07-24/source-backed-values.json`
- `tests/pregame_operations/july24_fixture.py`
- `tests/pregame_operations/test_cli.py`
- `tests/pregame_operations/test_compiler.py`
- `tests/pregame_operations/test_golden_20260724.py`
- `tests/pregame_operations/test_performance.py`
- `tests/pregame_operations/test_report.py`
- `tests/pregame_operations/test_runner.py`
- `tests/pregame_operations/test_state.py`
- `tests/pregame_operations/test_v1_slate.py`
- `tests/pregame_operations/test_visual.py`
- `tests/pregame_pipeline/fixtures/2026-07-23/thresholds.json`
- `tests/pregame_pipeline/support.py`
- `tests/pregame_pipeline/test_orchestrator.py`
- `tests/pregame_pipeline/test_publisher.py`

Documentation:

- `docs/pregame-pipeline.md`
- `docs/superpowers/plans/2026-07-24-confirmed-lineup-operational-sla.md`
- `docs/superpowers/specs/2026-07-24-confirmed-lineup-operational-sla-design.md`

## Approved Data Limitation

Actual raw arrays remain unavailable for public players `52415` and `65898`.
This is represented truthfully by the approved `weighted_only` contract.
Consequently their two July 24 games remain intentionally blocked and the
golden fixture does not produce a final publication.
