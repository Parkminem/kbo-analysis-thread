# Task 9 Report

Status: DONE_WITH_CONCERNS

## Commits

Task 8 CLI compatibility fix:

- `3324e2c523ba3ac4b8c4c37521b351291a1c9d40`
- Message: `fix: default pregame pipeline operator paths`
- Scope: `analysis_tools/pregame_pipeline/cli.py` and
  `tests/pregame_pipeline/test_cli.py` only.

Task 9 golden parity/performance/documentation:

- `7ef8753f34518f6ee3693631efef1e0d347e7b5b`
- Message: `test: verify fast pregame pipeline parity`
- Scope: the ten Task 9 fixture/test/doc/public-initializer paths only.

This report is intentionally uncommitted.

## Implementation

- Added cwd-based CLI defaults for `prepare`, `finalize`, and `publish`.
  `--repo` defaults to `Path.cwd()`, `--fitted` defaults to
  `<repo>/data/fitted/v2-initial.json`, and `--config` defaults to
  `<repo>/config/model_v2.yaml`. Explicit flags retain precedence.
- Added a bounded July 23 fixture containing the four played games and 72
  confirmed hitters. The cancelled `20260723-OB-KT` game appears only in the
  manifest exclusion record.
- Added real local V2 golden projection/parity, warm performance, market-only
  repricing, provenance, privacy, cutoff, forkball/sweeper, and public export
  regressions.
- Added the exact operator commands, operational targets, Codex V1 handoff,
  recovery procedures, and five-day parity rule to
  `docs/pregame-pipeline.md`.
- Exported only `diff_lineups`, `finalize_day`,
  `normalize_lineup_document`, `prepare_day`, and `publish_day` through
  `analysis_tools.pregame_pipeline.__all__`.

## TDD Evidence

The CLI default regression first failed because all three exact operator
commands returned exit code 2 while explicit overrides still worked. After the
runtime path resolver was added, all five CLI tests passed in 0.006 seconds.

The Task 9 tests initially failed on the absent fixture files and absent
`__all__`. The source-cutoff regression then failed on missing fixture capture
metadata. Each failure was observed before the corresponding fixture/export
implementation was added.

## Frozen Source Audit

Every required local source exists and its raw SHA-256 matches the brief:

- Confirmed lineups:
  `/Users/minhyeok/workspaces/analytical_app/data/pregame/2026-07-23/sources/confirmed-lineups.json`
  `sha256:872515ed13145f5e0ef696b7a3617a94e6f375e57359e20491bf86faa9d4059c`
- Market lines:
  `/Users/minhyeok/workspaces/analytical_app/data/pregame/2026-07-23/sources/market-lines.json`
  `sha256:ff17eecded9eaf8cb695ef6201419d0491851a575345e4c3340df5fe1010a6be`
- Visual policy:
  `/Users/minhyeok/workspaces/analytical_app/data/pregame/2026-07-23/derived/confirmed-visual-response.json`
  `sha256:44bca0335ac121aa902846cb7df5a95d6617b3c7ae05b6b386a4bfe2f4b6ecae`
- V2 baseball evidence:
  `/Users/minhyeok/workspaces/analytical_app/data/pregame/2026-07-23/v2-input/baseball-evidence.json`
  `sha256:af63c0b3fcba00ddbcc210a601ed1ed0e8c5ca8664c0003be22f68585aab1e4c`
- V2 visual response:
  `/Users/minhyeok/workspaces/analytical_app/data/pregame/2026-07-23/v2-input/visual-response.json`
  `sha256:5592d990712311c9dc17e80be939101ccc8fdb10efa5e0a9b6ec53177f6bdfb6`
- V2 game context:
  `/Users/minhyeok/workspaces/analytical_app/data/pregame/2026-07-23/v2-input/game-context.json`
  `sha256:26ef352b147f51e505b576d076e1a86609126ceebf154bce76c63e45a06af7c0`
- V2 thresholds:
  `/Users/minhyeok/workspaces/analytical_app/data/pregame/2026-07-23/v2-input/thresholds.json`
  `sha256:5e6e5aa4eb1096fe392a7a27997ee53e8800ab2b3700c9fe5767410a75c49bad`

The fixture is 175,624 bytes. Every payload has exactly the four expected game
IDs. Lineups and baseball evidence contain the same 72 unique hitter IDs; the
62 visual-response rows are a strict subset of those confirmed IDs. No payload
contains the cancelled game, cookie/session/auth/token/raw-page keys, or
unreferenced hitter rows. Forkball and sweeper remain present in the frozen
starter pitch mixes.

## Golden and Performance Results

The isolated `perf_counter` measurement reported:

```json
{
  "golden_elapsed_seconds": 2.1421374160563573,
  "warm_elapsed_seconds": 0.004101499915122986,
  "counts": {"blocked": 0, "completed": 4, "partial": 0},
  "hitter_count": 72,
  "parity": {"status": "passed", "tolerance": 1e-09},
  "v2_counts": {"blocked": 0, "projected": 4},
  "warm_metrics": {
    "v2_baseball_recomputes": 0,
    "visual_player_recomputes": 0
  },
  "market_baseball_hashes_equal": true
}
```

Incremental and full pitch/velocity aggregates passed the `1e-9` comparison.
The market-only `+0.5` total change retained every baseball hash with zero V2
baseball and visual-player recomputes.

## Real Local Operator Flow

No browser, network, package installation, or external source call was used.
The commands used the worktree Python/tool while cwd and default repository
paths were the main local repository.

Prepare command:

```bash
/usr/bin/time -p /Users/minhyeok/workspaces/analytical_app/.worktrees/final-lineup-fast-path/.venv/bin/python /Users/minhyeok/workspaces/analytical_app/.worktrees/final-lineup-fast-path/tools/pregame_pipeline.py prepare \
  --date 2026-07-23 \
  --expected-lineups cache/kbo_2026-07-23_expected_lineups.json
```

Output and timing:

```text
{"analysis_packet":"/Users/minhyeok/workspaces/analytical_app/cache/pregame/2026-07-23/staging/prepare-54b5d38bef341182820c/analysis-packet.json","counts":{"blocked":0,"completed":0,"partial":5},"game_date":"2026-07-23","parity":{"status":"not_run"},"run_id":"54b5d38bef341182820c","status":"partial","v2_counts":{}}
real 0.22
user 0.19
sys 0.02
```

Finalize command:

```bash
/usr/bin/time -p /Users/minhyeok/workspaces/analytical_app/.worktrees/final-lineup-fast-path/.venv/bin/python /Users/minhyeok/workspaces/analytical_app/.worktrees/final-lineup-fast-path/tools/pregame_pipeline.py finalize \
  --date 2026-07-23 \
  --lineups data/pregame/2026-07-23/sources/confirmed-lineups.json \
  --expected-lineups cache/kbo_2026-07-23_expected_lineups.json \
  --verify-full-recompute
```

Output and timing:

```text
{"error":"final slate scheduled first pitch must be timezone-aware","status":"invalid_contract"}
real 0.21
user 0.18
sys 0.02
```

The four source records selected by the real prepare run all precede first
pitch: latest `observed_at` was `2026-07-23T17:36:17+09:00`, compared with the
`2026-07-23T18:30:00+09:00` cutoff. There were no late selected sources.

## Regression Results

Focused command:

```bash
.venv/bin/python -m unittest discover -s tests/pregame_pipeline -p 'test_*.py' -v
```

- 94 tests passed, zero failures/errors.
- unittest elapsed: 19.032 seconds.
- `/usr/bin/time` real elapsed: 19.26 seconds.

Exact full repository command:

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```

- 1,073 tests passed, zero failures/errors.
- unittest elapsed: 50.033 seconds.
- `/usr/bin/time` real elapsed: 50.34 seconds.
- Arrow emitted sandbox `sysctlbyname` cache-size warnings; they were non-fatal.

`git diff --cached --check` passed before each commit. No dependency file
changed and no package was installed.

## Concerns

The CLI integration mismatch is fixed: the exact examples now parse and derive
the requested default paths, and explicit flags override those defaults.

The real July 23 finalize result does not meet the brief's expected
`v1_input_required` result. The existing confirmed-lineup file contains no
`first_pitch` or timezone-aware `scheduled_first_pitch`, and final
normalization does not inherit that schedule from the prepared expected slate.
The command therefore stops at the causal timestamp contract before parity or
V2 projection. The local prepare run is also partial because several legacy
source envelopes lack current source-kind/timestamp metadata and its response
calculation reports `KeyError: 'player_id'`. No source data was fabricated and
no network refresh was attempted to hide these conditions.

# Local July 23 Integration Fix

## Commit

`721d044` (`fix: integrate approved local pregame sources`)

Only the following production modules and regression tests were committed:

- `analysis_tools/pregame_pipeline/orchestrator.py`
- `analysis_tools/pregame_pipeline/source_index.py`
- `tests/pregame_pipeline/test_orchestrator.py`
- `tests/pregame_pipeline/test_source_index.py`
- `tests/pregame_pipeline/test_real_local_integration.py`

This report remains uncommitted.

## Behavior

- FINAL games inherit only a missing scheduled first pitch and venue from the
  normalized EXPECTED game with the same identity. Team and player data are
  never inherited, and the inherited schedule still passes the strict
  timezone-aware, pre-first-pitch validation.
- Exact approved frozen-manifest, market, Statiz, cycle, bullpen, and
  expected/final response envelopes are adapted by schema and deterministic
  path. Size, duplicate-key, hash, path containment, timestamp, and causal
  checks remain strict; unrelated older envelopes still surface issues.
- Precomputed response rows become stable `PlayerResponse` values with their
  exact averages and opportunity counts. Missing pitch-type samples remain
  empty. EXPECTED response reuse requires the same opponent starter identity;
  only changed/new hitters need raw Visual data.
- Exact bullpen dates are accepted only from authoritative dated usage rows
  that uniquely match the frozen appearance; no date is synthesized.
- FINAL counts and projections are driven only by the FINAL slate, so the
  cancelled OB-KT game is absent.

## TDD Evidence

Initial focused red run:

```text
Ran 5 tests in 0.029s
FAILED (failures=1, errors=4)
```

The failures covered missing approved market/frozen source records, missing
FINAL schedule inheritance, unwanted recomputation of all 18 precomputed
responses, and the offline integration's timezone contract failure.

The real command then exposed a second contract regression: a legacy Visual
starter display row overwrote a frozen model-ready starter profile, causing
`appearances must be a positive integer`. The dedicated regression failed:

```text
Ran 1 test in 0.082s
FAILED
status blocked != v1_input_required
```

After the fixes:

```text
Ran 5 tests in 2.680s
OK

Ran 1 test in 2.122s
OK

Ran 88 tests in 23.894s
OK
```

The bounded real-local regression uses Task 9 fixture slices in a temporary
repository, raises if any refresh is attempted, and asserts zero raw response
recomputations, 4/0/0 FINAL counts, passed parity, V2 4/0, no OB-KT game, and
`v1_input_required`.

## Exact Real-Local Run

Both commands ran from `/Users/minhyeok/workspaces/analytical_app`, using the
worktree Python and CLI with only main-repository local sources.

Prepare:

```bash
/usr/bin/time -p /Users/minhyeok/workspaces/analytical_app/.worktrees/final-lineup-fast-path/.venv/bin/python /Users/minhyeok/workspaces/analytical_app/.worktrees/final-lineup-fast-path/tools/pregame_pipeline.py prepare \
  --date 2026-07-23 \
  --expected-lineups cache/kbo_2026-07-23_expected_lineups.json
```

```text
{"analysis_packet":"/Users/minhyeok/workspaces/analytical_app/cache/pregame/2026-07-23/staging/prepare-abbaab343d6f643305af/analysis-packet.json","counts":{"blocked":0,"completed":4,"partial":1},"game_date":"2026-07-23","parity":{"status":"not_run"},"run_id":"abbaab343d6f643305af","status":"partial","v2_counts":{}}
real 0.23
user 0.19
sys 0.03
```

The single prepare partial is the expected OB-KT game later absent from FINAL.

Finalize:

```bash
/usr/bin/time -p /Users/minhyeok/workspaces/analytical_app/.worktrees/final-lineup-fast-path/.venv/bin/python /Users/minhyeok/workspaces/analytical_app/.worktrees/final-lineup-fast-path/tools/pregame_pipeline.py finalize \
  --date 2026-07-23 \
  --lineups data/pregame/2026-07-23/sources/confirmed-lineups.json \
  --expected-lineups cache/kbo_2026-07-23_expected_lineups.json \
  --verify-full-recompute
```

```text
{"analysis_packet":"/Users/minhyeok/workspaces/analytical_app/cache/pregame/2026-07-23/staging/e9062374aca1e04cc006/analysis-packet.json","counts":{"blocked":0,"completed":4,"partial":0},"game_date":"2026-07-23","parity":{"forced":false,"status":"passed","tolerance":1e-09,"used_cached_incremental":false},"run_id":"e9062374aca1e04cc006","status":"v1_input_required","v2_counts":{"blocked":0,"market_partial":0,"projected":4}}
real 2.50
user 2.45
sys 0.04
```

The CLI's exit code 3 is the expected representation of
`v1_input_required`. The packet contained only HH-KIA, NC-LG, SS-WO, and
SSG-LT; targeted refreshes were empty, response cache hits were 72 with zero
misses, and limitations were empty. The latest selected source timestamp was
`2026-07-23T18:04:46+09:00`, strictly before the 18:30 first pitch.

## Final Verification

All pregame tests:

```bash
/usr/bin/time -p .venv/bin/python -m unittest discover -s tests/pregame_pipeline -p 'test_*.py' -v
```

```text
Ran 99 tests in 21.707s
OK
real 21.93
user 21.33
sys 0.53
```

Full repository:

```bash
/usr/bin/time -p .venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```

```text
Ran 1078 tests in 53.073s
OK
real 53.38
user 50.65
sys 2.18
```

Arrow emitted non-fatal sandbox `sysctlbyname` cache-size warnings. The five
changed Python files passed `py_compile`; `git diff --check` and
`git diff --cached --check` passed.

## Fix Review

The adapter is deliberately bounded to exact July 23 approved schemas and
paths. It does not weaken source integrity or first-pitch causality, does not
copy lineup identities from EXPECTED to FINAL, does not invent pitch samples
or bullpen dates, and does not change the V2 model core or fitted artifact.
No network or browser access was used.

# Task 9 Correctness Repair

Status: DONE

## Commits And Files

Implementation commit:

- `d93f1af` (`fix: prove raw final-lineup parity`)

Changed production and operations files:

- `analysis_tools/pregame_pipeline/bundle.py`
- `analysis_tools/pregame_pipeline/orchestrator.py`
- `analysis_tools/pregame_pipeline/response.py`
- `analysis_tools/pregame_pipeline/source_index.py`
- `docs/pregame-pipeline.md`

Changed fixture files:

- `tests/pregame_pipeline/fixtures/2026-07-23/baseball-evidence.json`
- `tests/pregame_pipeline/fixtures/2026-07-23/fixture-manifest.json`
- `tests/pregame_pipeline/fixtures/2026-07-23/game-context.json`
- `tests/pregame_pipeline/fixtures/2026-07-23/raw-response.json`
- `tests/pregame_pipeline/fixtures/2026-07-23/thresholds.json`
- `tests/pregame_pipeline/fixtures/2026-07-23/visual-response.json`

Changed regression files:

- `tests/pregame_pipeline/test_golden_20260723.py`
- `tests/pregame_pipeline/test_orchestrator.py`
- `tests/pregame_pipeline/test_performance.py`
- `tests/pregame_pipeline/test_real_local_integration.py`
- `tests/pregame_pipeline/test_response.py`
- `tests/pregame_pipeline/test_source_index.py`

This appended report is committed in a separate documentation follow-up so it
can cite the immutable implementation commit.

## TDD Evidence

The initial focused red selection observed eight failures and five errors.
Those failures proved that full verification still accepted frozen response
cells, explicit full/top-three starter mixes and opportunity metadata were not
implemented, stale FINAL starter rows and exclusions were accepted, cache
metrics counted lineup slots, frozen schema/date/phase/causality checks were
missing, and source discovery still depended on filesystem mtime.

After those regressions became green, two legacy source-index tests failed.
Their old fixtures omitted the now-required exact date/phase fields and their
timestamp assertion expected mtime provenance. Only those contradictory
expectations were updated; compatibility for exact approved dated legacy
response and bullpen envelopes remains covered.

The production golden regression also deliberately patches
`compute_player_response` to raise. Full verification reports failed parity,
which proves the precomputed path can no longer mask absent raw evidence.

## Final Verification

Required focused command:

```bash
.venv/bin/python -m unittest \
  tests.pregame_pipeline.test_response \
  tests.pregame_pipeline.test_orchestrator \
  tests.pregame_pipeline.test_source_index \
  tests.pregame_pipeline.test_real_local_integration \
  tests.pregame_pipeline.test_golden_20260723 \
  tests.pregame_pipeline.test_performance -v
```

Result: 72 tests passed in 27.260 seconds with zero failures or errors.

Required pregame command:

```bash
.venv/bin/python -m unittest discover \
  -s tests/pregame_pipeline -p 'test_*.py' -v
```

Result: 114 tests passed in 30.607 seconds with zero failures or errors.

`py_compile` passed for all four changed production modules and six changed
test modules. `git diff --check` and `git diff --cached --check` passed.

## Raw Recompute And Production Gates

The bounded `raw-response.json` fixture is 96,368 bytes and contains exactly
62 normalized batter rows, eight dual-mix starter profiles, ten explicit
approved exclusions, and five source path/hash citations. It contains no
cookie, token, session, authorization, HTML, or raw-page fields.

The raw fixture contract independently recomputes and matches all 62 published
response averages and opportunity counts. The production golden
`prepare_day`/`finalize_day` verification counted 62 parity response
recomputes, completed four games with zero blocked and zero partial, retained
72 confirmed hitters, omitted `20260723-OB-KT`, projected V2 4/0, and passed
incremental/full response and V2 hash parity.

The measured real warm `finalize_day` time was
`0.017556792008690536` seconds. It reported zero incremental response
recomputes, zero parity response recomputes, zero response cache
reads/hits/misses, and zero V2 baseball recomputes. The production market-only
run retained identical baseball hashes with zero response and V2 baseball
recomputes.

## Provenance Decisions

Frozen sources now require the exact schema for their declared kind, requested
date, applicable manifest phase, nonempty object payload, games list, declared
content hash, contained relative path, size limit, unique JSON keys, and
strictly pre-pitch source and manifest timestamps. Filesystem mtime is never
used.

Timestamp-free legacy compatibility is limited to the exact dated
`visual-response-expected.v3` and `kbo-bullpen-pregame.v2` path/schema
contracts. Their deterministic observed time is one microsecond before the
timezone-aware first-pitch cutoff and is accepted only when that bound remains
on the requested game date. All other timestamp-free candidates surface a
source issue.

Pitch averages use the explicit full starter usage mix. Velocity averages and
both opportunity totals use the explicit top-three velocity mix; forkball and
sweeper remain supported. A single legacy `pitch_mix` is accepted only when
neither explicit mix is supplied. No V1 or V2 scoring code or fitted artifact
changed.

## Concerns

None. No dependency installation, network access, browser use, or main
working-tree modification occurred.

# Task 9 Failed-Review Fix

Implementation commit: `43868e7` (`fix: address Task 9 review findings`).

## RED Evidence

The first focused regression command exercised the new starter-mix,
bundle/discovery round-trip, frozen causality, legacy provenance, and partial
failure cache-metric cases. It ran nine test methods and failed as intended
with 12 failing subtests and one error:

- both fingerprinting and response computation accepted a four-pitch legacy
  mix;
- production bundle discovery reported four top-level `game_date` mismatches;
- the same-day timestamp-free legacy response was accepted;
- the prior-day exact dated response was not discovered;
- post-pitch frozen records and manifests bypassed the authoritative cutoff
  when the final snapshot was missing, empty, or invalid;
- frozen records were accepted without a valid nonempty final snapshot;
- a later player failure erased 18 reads, 17 hits, and one miss.

After those fixes, a second focused RED run proved the explicit
`top3_velocity_mix` and FINAL-manifest contracts were not yet enforced: two
tests produced one error and one failure. Both RED selections were rerun
green before broader verification.

## Changed Files

- `analysis_tools/pregame_pipeline/source_index.py`
- `analysis_tools/pregame_pipeline/bundle.py`
- `analysis_tools/pregame_pipeline/response.py`
- `analysis_tools/pregame_pipeline/orchestrator.py`
- `tests/pregame_pipeline/test_source_index.py`
- `tests/pregame_pipeline/test_bundle.py`
- `tests/pregame_pipeline/test_response.py`
- `tests/pregame_pipeline/test_orchestrator.py`
- `tests/pregame_pipeline/test_real_local_integration.py`
- `tests/pregame_pipeline/test_performance.py`

## Verification Evidence

Required focused command:

```bash
.venv/bin/python -m unittest \
  tests.pregame_pipeline.test_response \
  tests.pregame_pipeline.test_source_index \
  tests.pregame_pipeline.test_bundle \
  tests.pregame_pipeline.test_orchestrator \
  tests.pregame_pipeline.test_real_local_integration \
  tests.pregame_pipeline.test_golden_20260723 \
  tests.pregame_pipeline.test_performance -v
```

Result: 86 tests passed in 27.931 seconds with zero failures or errors.

Required complete pregame command:

```bash
.venv/bin/python -m unittest discover \
  -s tests/pregame_pipeline -p 'test_*.py' -v
```

Result: 123 tests passed in 31.390 seconds with zero failures or errors.

`py_compile` passed for the four changed production modules and six changed
test modules. `git diff --check` passed.

## Causality And Round Trip

Frozen discovery now receives the caller's authoritative cutoff. It rejects a
manifest generated at or after that cutoff and individually rejects every
source captured at or after it, even when the final snapshot is missing,
empty, or invalid. Without an authoritative cutoff, only a FINAL manifest
containing a valid nonempty final snapshot with timezone-aware first pitches
can authorize frozen records.

Production `build_frozen_bundle` now writes top-level `game_date` to all five
reader-validated payloads. The production build-then-discover regression
returns confirmed lineups, baseball evidence, visual response, game context,
and market thresholds with no schema, date, phase, or causality issue.

Timestamp-free same-day legacy files are rejected. The only bounded fallback
covered here is the exact prior-day
`cache/visualbaseball/YYYY-MM-DD/prelineup/expected_response.json` contract;
its conservative end-of-date bound is marked `bounded_legacy`. The July 23
response and bullpen fixtures now carry explicit trusted `observed_at`
metadata and no longer depend on mtime or a cutoff-derived timestamp.

Four-plus legacy starter mixes are rejected by the shared mix resolver used
by both fingerprinting and computation. Compact mixes remain compatible, and
explicit `full_pitch_mix` plus `top3_velocity_mix` is preferred while the
existing `top_three_velocity_mix` spelling remains compatible.

Cache counters are accumulated through a shared tracker, so activity before a
later player failure remains visible. Approved exclusions still perform no
cache activity. Warm and market-only tests now prove 4/0/0 game completion,
4/0 V2 projection, changed threshold hashes, unchanged baseball hashes, and
zero response or V2 baseball recomputation.

## Remaining Concerns

None. No model scoring semantics, dependencies, network/browser state, or
main working tree files were changed.

# Task 9 Second Review Fix

## RED Evidence

Before implementation, the focused regression command was:

```bash
.venv/bin/python -m unittest -v \
  tests.pregame_pipeline.test_response.ResponseCacheTest.test_explicit_velocity_mix_longer_than_three_is_rejected_consistently \
  tests.pregame_pipeline.test_source_index.SourceIndexTest.test_legacy_expected_response_discovery_selects_only_latest_prior_day \
  tests.pregame_pipeline.test_performance.PregamePerformanceTest.test_warm_fixture_finalize_is_under_fifteen_seconds
```

Result: three failures. Fingerprinting and response computation both accepted a
four-row explicit `top_three_velocity_mix`; discovery admitted every dated
expected-response file, including same-day and future files carrying explicit
timestamps. The pre-existing warm metric was zero, so its newly required
assertion passed immediately.

## Implementation

- The shared response-mix resolver now rejects explicit velocity mixes longer
  than three rows, covering both fingerprinting and response computation.
- The all-date expected-response glob was removed. A dedicated directory-based
  fallback parses dated `cache/visualbaseball/YYYY-MM-DD/prelineup/expected_response.json`
  candidates and admits only the latest prior-day file. Requested-date sources
  continue through the existing direct requested-date discovery path; future
  dated cache entries are not admitted by fallback discovery.
- The warm production performance test now asserts
  `result.metrics["v2_baseball_recomputes"] == 0` while retaining the existing
  4/0/0 and V2 assertions.

## Changed Files

- `analysis_tools/pregame_pipeline/response.py`
- `analysis_tools/pregame_pipeline/source_index.py`
- `tests/pregame_pipeline/test_response.py`
- `tests/pregame_pipeline/test_source_index.py`
- `tests/pregame_pipeline/test_performance.py`

## GREEN Evidence

Focused command:

```bash
.venv/bin/python -m unittest \
  tests.pregame_pipeline.test_response \
  tests.pregame_pipeline.test_source_index \
  tests.pregame_pipeline.test_performance -v
```

Result: 33 tests passed in 4.442 seconds.

Complete pregame command:

```bash
.venv/bin/python -m unittest discover -s tests/pregame_pipeline -p 'test_*.py' -v
```

Result: 125 tests passed with zero failures or errors.

`git diff --check` passed during self-review. No model scoring code,
dependencies, network/browser state, or main working-tree files changed.

## Concerns

None.

# Task 9 Third Review Fix

## RED Evidence

The focused regression command was:

```bash
.venv/bin/python -m unittest -v \
  tests.pregame_pipeline.test_source_index.SourceIndexTest.test_invalid_newer_legacy_response_does_not_hide_older_valid_fallback
```

Result: one test ran with seven failing subtests in 0.008 seconds. A newer
malformed, empty, or duplicate-key candidate hid the older valid fallback;
newer wrong-schema, wrong-phase, and wrong-date candidates carrying explicit
timestamps were admitted; and a noncanonical `20260722` directory was
accepted.

## Implementation

- Prior-day expected-response discovery now validates every candidate before
  selection.
- Candidate validation requires the exact path, canonical zero-padded ISO
  directory date, strictly prior path date, bounded size, valid UTF-8, strict
  unique-key JSON, a nonempty object, exact schema and phase, and matching
  payload/path dates.
- Rejected candidates surface discovery issues and cannot hide older valid
  fallbacks. At most the latest validated prior-day record is admitted.
- Source size, UTF-8, strict JSON, and object checks now share one reader
  boundary with ordinary source discovery.

## Changed Files

- `analysis_tools/pregame_pipeline/source_index.py`
- `tests/pregame_pipeline/test_source_index.py`
- `.superpowers/sdd/task-9-report.md`

## GREEN Evidence

Required source-index command:

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_source_index -v
```

Result: 18 tests passed in 0.032 seconds with zero failures or errors.

Required complete pregame command:

```bash
.venv/bin/python -m unittest discover -s tests/pregame_pipeline -p 'test_*.py' -v
```

Result: 126 tests passed in 31.340 seconds with zero failures or errors.

No dependencies, network/browser access, model scoring code, or main
working-tree files changed.

## Concerns

None.

# Task 9 Fourth Review Fix

## RED Evidence

The focused read-spy regression command was:

```bash
.venv/bin/python -m unittest -v \
  tests.pregame_pipeline.test_source_index.SourceIndexTest.test_legacy_fallback_stops_reading_after_first_valid_candidate
```

Result: one test failed in 0.003 seconds. Discovery opened all three historical
files in oldest-first order instead of reading the newer invalid candidate,
selecting the next valid candidate, and leaving older history unopened.

## Implementation

- Eligible dated roots are traversed newest first.
- Invalid candidates still surface discovery issues and allow fallback to the
  next older date.
- Discovery returns immediately after the first fully validated candidate, so
  older files are not read, hashed, validated, or reported.
- The read-spy regression preserves real filesystem behavior and proves the
  exact two-file read sequence while asserting that the older sentinel file
  produces no issue.

## Changed Files

- `analysis_tools/pregame_pipeline/source_index.py`
- `tests/pregame_pipeline/test_source_index.py`
- `.superpowers/sdd/task-9-report.md`

## GREEN Evidence

Required source-index command:

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_source_index -v
```

Result: 19 tests passed in 0.032 seconds with zero failures or errors.

Required complete pregame command:

```bash
.venv/bin/python -m unittest discover -s tests/pregame_pipeline -p 'test_*.py' -v
```

Result: 127 tests passed in 31.276 seconds with zero failures or errors.

No dependencies, network/browser access, model scoring code, or main
working-tree files changed.

## Concerns

None.
