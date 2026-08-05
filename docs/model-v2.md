# KBO Model V2 Local Workflow

This document describes the reproducible local snapshot workflow. It is a baseball projection and audit tool, not an automated wagering client.

## Environment

Use the repository virtual environment and run commands from the repository root:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python tools/model_v2.py --help
```

The supported interpreter is the version declared by the repository. Keep dependency installation and all command execution inside `.venv`.

## Evidence Rules

Every source is a local, hashed snapshot with an explicit KST timestamp. Pregame evidence must have `captured_at` and `generated_at` at or before scheduled first pitch. A `FINAL` pregame artifact must be immutable, contain the final lineup phase, and carry a source hash. Official postgame snapshots must be captured at or after the official completion time.

The final-lineup workflow is:

1. Cache public Naver schedule, lineup, record, and relay snapshots.
2. Record Visual Baseball responses only after checking the response timestamp and actual opportunity counts.
3. Resolve the schedule game and both starters against the stable identity registry.
4. Freeze one final pregame JSON artifact before first pitch.
5. Project once, then attach official postgame evidence and grade the script.

Do not repair an immutable artifact in place. Write a new revision with a new hash and retain the original as evidence.

## Commands

The command surface is exposed by `tools/model_v2.py`:

```text
build-manifest cache-sources preflight-sources build-training-data
build-reference-stats validate-reference-stats backfill validate-audit
fit build-thresholds project project-slate start-shadow capture-v1 enroll-shadow
attach-postgame grade report-audit evaluate promotion
```

Typical audit preparation is:

```bash
.venv/bin/python tools/model_v2.py cache-sources --start 2026-06-19 --end 2026-07-09
.venv/bin/python tools/model_v2.py preflight-sources --start 2026-06-19 --end 2026-07-09 \
  --session <local-session-export> --primary-cache cache \
  --lineup-root cache/lineups --source-cache cache/model-v2-sources \
  --approved-exclusions data/audit-inputs/approved-exclusions.json \
  --output reports/model_v2/source-inventory.json
.venv/bin/python tools/model_v2.py build-manifest --start 2026-06-19 --end 2026-07-09 \
  --source-cache cache/model-v2-sources --expected-count 73 \
  --output data/audit-inputs/audit-window.json
.venv/bin/python tools/model_v2.py backfill --config config/model_v2.yaml \
  --manifest data/audit-inputs/audit-window.json \
  --session <local-session-export> \
  --source-inventory reports/model_v2/source-inventory.json \
  --source-cache cache/model-v2-sources \
  --reference-stats data/fitted/reference-stats-v1.json --artifact-root data
.venv/bin/python tools/model_v2.py validate-audit --manifest data/audit-inputs/audit-window.json \
  --artifact-root data --expected-count 73
```

Build training rows only from completed regular-season games. Reference statistics stop at the declared training cutoff and must validate before fitting:

```bash
.venv/bin/python tools/model_v2.py build-training-data --start 2024-03-01 --end 2025-12-31 \
  --regular-season-only --source-cache cache/model-v2-sources --output-root data/training
.venv/bin/python tools/model_v2.py build-reference-stats --training-root data/training \
  --through-season 2025 --output data/fitted/reference-stats-v1.json
.venv/bin/python tools/model_v2.py validate-reference-stats data/fitted/reference-stats-v1.json
.venv/bin/python tools/model_v2.py fit --config config/model_v2.yaml \
  --training-root data/training --training-through-season 2025 \
  --validation-start 2026-03-01 --validation-end 2026-06-18 \
  --output data/fitted/v2-initial.json
```

## Pregame Projection

`project` consumes only the frozen pregame snapshot, fitted baseball artifact, optional context snapshot, and optional threshold snapshot. An identity registry is recommended and locks the game ID, teams, and starter IDs before simulation:

```bash
.venv/bin/python tools/model_v2.py project \
  --pregame data/pregame/2026-07-17/20260717-LG-DOO.json \
  --fitted data/fitted/v2-initial.json \
  --identity-registry data/identity/registry.json \
  --context data/pregame/2026-07-17/20260717-LG-DOO-context.json \
  --thresholds data/markets/2026-07-17/20260717-LG-DOO.json \
  --markdown-output reports/model_v2/20260717-LG-DOO.md \
  --output data/predictions/2026-07-17/20260717-LG-DOO.json
```

The simulator hashes only baseball inputs. Changing moneyline, payout, movement, or other odds provenance must leave `baseball_projection` and its draw hash unchanged. Changing a total or exact `+/-1.5` threshold changes only the market translation. Removing thresholds yields an explicit unavailable market and no product pick.

Betman totals are the U/O threshold source. OddsPortal supplies the moneyline provenance and the full-game `+/-1.5` threshold. Other handicap sizes, including `+/-2.5`, are rejected. These sources identify the evaluated line; they are never model features.

## Final Slate Projection

`project-slate` compiles every game in one frozen final-lineup manifest. Known source, input, identity, and market-threshold errors are isolated to their game; a fitted-contract mismatch stops the slate before simulation. `prospective` mode can compare a captured V1 artifact and enroll an eligible game in the pinned shadow epoch. `replay` mode never enrolls a game.

```bash
.venv/bin/python tools/model_v2.py project-slate \
  --manifest data/pregame/2026-07-21/live-source-manifest.json \
  --fitted data/fitted/v2-initial.json \
  --config config/model_v2.yaml \
  --repository-root . \
  --v1-root data/shadow/v1 \
  --shadow-start data/shadow/shadow-start.json \
  --mode prospective \
  --output-root data/predictions \
  --report-root reports/model_v2/live
```

For a retrospective run, use `--mode replay`; `--v1-root` remains optional for a historical V1/V2 comparison and `--shadow-start` is ignored for enrollment.

The checked-in five-game replay fixture is under
`tests/fixtures/model_v2/live_slate/`. It freezes the exact game IDs,
confirmed lineups, starter handedness and pitch mixes, Betman total lines, and
confirmed Visual Baseball aggregate responses from 2026-07-19. One shared
source file can hold multiple games by using the strict
`baseball-evidence-bundle.v1`, `visual-response-bundle.v1`, or
`market-thresholds-bundle.v1` envelope. Every lane must contain exactly one row
for the requested game, and a separate Visual lane is merged only after its
game and team identities match.

The historical snapshot does not contain every cumulative hitter, starter,
and bullpen field required by the live simulator. The fixture therefore marks
those minimum neutral integration-test fields as
`synthetic-minimum-v1`; they are contract-test inputs, not reconstructed
2026 player statistics. The lineup, starter pitch, market, and Visual values
remain frozen source values, every player has an explicit fixture-only stable
ID, and all manifest hashes are calculated from the final checked-in bytes.
The evidence provenance separately retains `original_source_hashes` for the
read-only frozen final snapshot and confirmed Visual response. Those origin
hashes are not the manifest hashes of the transformed fixture files.
The fixture contains no URL sessions, cookies, browser profiles, authenticated
responses, or credentials.

Run the deterministic replay with temporary output roots:

```bash
mkdir -p /private/tmp/v2-live-fixture/predictions \
  /private/tmp/v2-live-fixture/reports
.venv/bin/python tools/model_v2.py project-slate \
  --manifest tests/fixtures/model_v2/live_slate/manifest.json \
  --fitted tests/fixtures/model_v2/live_slate/fitted.json \
  --config config/model_v2.yaml \
  --repository-root tests/fixtures/model_v2/live_slate \
  --v1-root tests/fixtures/model_v2/live_slate/v1 \
  --mode replay \
  --output-root /private/tmp/v2-live-fixture/predictions \
  --report-root /private/tmp/v2-live-fixture/reports
```

The fixture replay must report five projected games, zero blocked games, a
false `prospective_eligible` value for every game, and no SHADOW enrollment
ledger.

Compiled games, immutable game artifacts, slate rows, and Korean reports retain
the evidence `data_classification`. Reports label `synthetic-minimum-v1` inputs
as contract-only neutral profiles that are not historical player statistics,
and explicitly warn that their predicted scores and V2 priorities must not be
read as real-statistics projections. Source-backed evidence never receives a
synthetic classification, and synthetic inputs cannot enroll prospectively.

Source-backed compile failures retain stable lane provenance in the error
message as `source_id=<id>; lane=<kind>; <reason>`. This context is added only
to validated domain errors. Expected failures while materializing a requested
game, offense, bullpen, or context component input, or source payload, or while
validating a source reference backed by an external `Mapping`, are first
converted at the exact iteration or item-access operation to an internal
`_MaterializationError` that retains the original cause. Only that exception
is converted into a live-input domain error. Trusted materializer, offense,
bullpen, context projection, context serialization, and source bundle failures
remain visible as their original `TypeError`, `ValueError`, `ArithmeticError`,
`KeyError`, `AssertionError`, or `RuntimeError`. Blocked slate rows and Korean
game and slate reports preserve the same message.

`tests/fixtures/model_v2/live_slate/actual_profile_gap/` is the negative
counterpart to the projected fixture. It is deterministically derived from the
read-only 2026-07-19 frozen snapshot, retains the real lineups, starters,
handedness, pitch mix, and velocity values, and deliberately supplies no
cumulative hitter profiles or invented bullpen statistics. Its five-game
replay therefore blocks every game with
`source_id=actual-baseball-evidence; lane=baseball_evidence; hitter profile
coverage 0/9 is below 7`, and the regression test verifies that exact reason in
the JSON artifacts and Korean reports.

The command writes immutable game JSON artifacts below `<output-root>/<game-date>/`, an immutable slate JSON artifact to `<output-root>/<game-date>/slate.json`, individual Korean Markdown reports below `<report-root>/<game-date>/<game-id>.md`, and the full-slate report to `<report-root>/<game-date>/slate.md`. Re-running with identical inputs accepts identical files; conflicting existing output is not overwritten. JSON and Markdown publication completes a private temporary file and file `fsync` before the final name is atomically published without overwrite.

The slate JSON contains `schema_version`, `slate_hash`, `game_date`, `mode`, `counts`, `artifact_root`, and a game-ID keyed `games` mapping. Every persisted game row carries `prospective_eligible`; replay rows are always `false`. Rows with a game artifact also bind its canonical bytes and identity through `artifact_hash`, `artifact_schema_version`, `game_id`, and `artifact_path`. Report loading accepts that path only below `artifact_root` and verifies the no-follow single-FD snapshot against all bindings.

Successful stdout is one JSON object with this contract:

```json
{
  "schema_version": "v2-live-slate.v1",
  "game_date": "2026-07-21",
  "mode": "prospective",
  "counts": {"projected": 5, "blocked": 0, "market_partial": 1},
  "shadow": {"eligible": true, "enrolled": true, "reason": "enrolled"},
  "slate_path": "data/predictions/2026-07-21/slate.json",
  "report_path": "reports/model_v2/live/2026-07-21/slate.md",
  "game_report_paths": {
    "20260721-AWAY-HOME-01": "reports/model_v2/live/2026-07-21/20260721-AWAY-HOME-01.md"
  }
}
```

The report contains `구종·구속 대응`, `경기별 리뷰`, `V1·V2 비교`, `상품별 독립 분석`, `최종 V1 우선순위`, and `V2 진단 우선순위`. The primary displayed V2 probability is always `selection_probability`. Raw home, away, tie, over, under, and push probabilities appear only in the secondary probability section. V1 remains the production authority and V2 remains a separate diagnostic ranking until promotion.

## Visual Baseball and Context

Visual Baseball responses are cached with the response timestamp, source hash, and actual opportunity counts for pitch type and velocity observations. Shrinkage uses those counts. Missing opportunities create a neutral contribution plus uncertainty; they must not be replaced by an assumed sample size.

Park, weather, defense, and catcher snapshots must also be timestamped before first pitch. A missing context snapshot uses neutral multipliers, adds uncertainty flags, and applies the configured confidence cap. It never creates a favorable adjustment.

The Korean Markdown report includes matchup, starter handedness and pitch mix, pitch-level AVG and velocity AVG, batting cycles, bullpen state, defense/catcher status, park/weather, product availability, score distributions, and priority order. Unavailable products are labeled as unavailable rather than presented as picks.

## Postgame, Audit, and Reports

Attach only an official result for the locked game, then grade the immutable pair:

```bash
.venv/bin/python tools/model_v2.py attach-postgame \
  --pregame data/pregame/2026-07-17/20260717-LG-DOO.json \
  --postgame data/postgame/2026-07-17/20260717-LG-DOO.json \
  --output data/postgame-attached/2026-07-17/20260717-LG-DOO.json
.venv/bin/python tools/model_v2.py grade \
  --pregame data/pregame/2026-07-17/20260717-LG-DOO.json \
  --v1-capture data/model-v2-live/v1/2026-07-17/20260717-LG-DOO.json \
  --v2-projection data/model-v2-live/v2/2026-07-17/20260717-LG-DOO.json \
  --postgame data/postgame-attached/2026-07-17/20260717-LG-DOO.json \
  --reference-stats data/fitted/reference-stats-v1.json \
  --config config/model_v2.yaml \
  --output data/audits/2026-07-17/20260717-LG-DOO.json
.venv/bin/python tools/model_v2.py report-audit \
  --summary reports/model_v2/backfill-summary.json --output-root reports/model_v2
```

Pass `--v1-capture` and `--v2-projection` together when market-result auditing
is required. The grader binds the immutable V1 total direction to the exact V2
threshold snapshot and records `source_model: V1`; an unattributed total result
does not enter the V1 first-five-under monitor.

Candidate, scored, excluded, and A/B/C counts remain separate. Missing pregame evidence is excluded or unscorable; it is never reconstructed from the result. A single postgame result can create a review tag but cannot change production weights, thresholds, or promotion gates.

## Shadow and Promotion

Create the shadow epoch only after the final implementation commit and full verification. The epoch pins implementation, configuration, feature schema, fitted artifact, parameter, V1 freeze, and artifact-store revisions:

```bash
.venv/bin/python tools/model_v2.py start-shadow --shadow-start 2026-07-18T00:00:00+09:00 \
  --implementation-commit "$(git rev-parse HEAD)" \
  --config config/model_v2.yaml --fitted data/fitted/v2-initial.json \
  --v1-freeze analysis-model/versions/v1-frozen.json \
  --artifact-store-revision local-v1 --output data/shadow/shadow-start.json
.venv/bin/python tools/model_v2.py capture-v1 --shadow-start data/shadow/shadow-start.json \
  --input data/shadow/v1-input/2026-07-18.json --output-root data/shadow/v1
.venv/bin/python tools/model_v2.py enroll-shadow --shadow-start data/shadow/shadow-start.json \
  --v1 data/shadow/v1/2026-07-18/game.json --v2 data/predictions/2026-07-18/game.json \
  --ledger data/shadow/enrollment.jsonl
.venv/bin/python tools/model_v2.py promotion --shadow-start data/shadow/shadow-start.json \
  --enrollment data/shadow/enrollment.jsonl --config config/model_v2.yaml \
  --output reports/model_v2/promotion.json
```

Promotion requires the configured prospective sample, completed blocks, metric gates, odds isolation, identity integrity, immutable snapshot integrity, and leave-one-group-out sensitivity. Diagnostic audit games do not count as prospective shadow games.

## Errors and Forbidden Data

Exit codes are stable: `0` success, `2` user/configuration error, `3` data-quality or identity conflict, and `4` leakage or immutable-snapshot violation. Error messages identify the game, field, source, and corrective action when those values are available.

When a source is corrected, cache a new timestamped revision and update the manifest or artifact reference explicitly. Do not overwrite a frozen JSON file, mutate a ledger row, or silently replace a source hash.

Never commit credentials, API keys, cookies, browser profiles, authenticated responses, raw Codex session JSONL, raw Visual Baseball sessions, Betman/OddsPortal login state, or unreviewed live data. Keep secrets in the local environment and keep source caches limited to public, hashed, timestamped evidence.
