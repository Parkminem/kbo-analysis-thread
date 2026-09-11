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
build-reference-stats validate-reference-stats validate-training-data
calibration-preflight fit-first-five-calibration fit-handoff-residual
fit-run-conversion-support replay-repeated-error-calibration
evaluate-repeated-error-calibration backfill validate-audit fit
build-thresholds project project-slate start-shadow capture-v1 enroll-shadow
attach-postgame grade build-first-five-monitor report-audit evaluate promotion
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

The default `--live-artifact-version v1` route is legacy-only. It never
discovers or applies first-five, handoff-residual, or run-conversion calibration
artifacts, even when the configured files exist. It also rejects lifecycle
manifest options. Keep this default for historical production compatibility:

```bash
.venv/bin/python tools/model_v2.py project-slate \
  --manifest data/pregame/2026-07-21/live-source-manifest.json \
  --fitted data/fitted/v2-initial.json \
  --config config/model_v2.yaml \
  --repository-root . \
  --v1-root data/shadow/v1 \
  --shadow-start data/shadow/shadow-start.json \
  --live-artifact-version v1 \
  --mode prospective \
  --output-root data/predictions \
  --report-root reports/model_v2/live
```

For a retrospective run, use `--mode replay`; `--v1-root` remains optional for a historical V1/V2 comparison and `--shadow-start` is ignored for enrollment.

Request `v2-live-game.v2` and `v2-live-slate.v2` explicitly. A live acceptance
manifest must be accompanied by a separately supplied strict JSON object that
pins the expected artifact, source, official-result, config, baseline, cohort,
compiler, simulator, model, evaluator, and implementation lineage. This file is
an independent current-input assertion; it is not read from the acceptance
manifest. After the acceptance report and any separate user approval have been
reviewed, run:

```bash
.venv/bin/python tools/model_v2.py project-slate \
  --manifest data/pregame/2026-07-21/live-source-manifest.json \
  --fitted data/fitted/v2-initial.json \
  --config config/model_v2.yaml \
  --repository-root . \
  --v1-root data/shadow/v1 \
  --shadow-start data/shadow/shadow-start.json \
  --live-artifact-version v2 \
  --acceptance-manifest data/fitted/repeated-error-calibration-acceptance-v1.json \
  --approval-manifest data/fitted/repeated-error-calibration-approval-v1.json \
  --acceptance-expected-lineage data/fitted/repeated-error-calibration-expected-lineage-v1.json \
  --mode prospective \
  --output-root data/predictions-v2 \
  --report-root reports/model_v2/live-v2
```

Omit `--approval-manifest` until explicit approval exists; a valid acceptance
manifest alone can produce `replay_accepted` but cannot clear first-five
quarantine. Approval without acceptance, acceptance without expected lineage,
expected lineage without acceptance, and any lifecycle option on v1 fail before
publication. Missing or invalid handoff lifecycle evidence blocks a v2 game;
the v1 route remains isolated and unchanged.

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
.venv/bin/python tools/model_v2.py build-first-five-monitor \
  --final-root data/pregame/YYYY-MM-DD/final \
  --artifact-root data \
  --output /tmp/v2-repeated-error-calibration/first-five-monitor-build-v1.json
.venv/bin/python tools/model_v2.py report-audit \
  --summary reports/model_v2/backfill-summary.json \
  --first-five-monitor-build /tmp/v2-repeated-error-calibration/first-five-monitor-build-v1.json \
  --output-root reports/model_v2
.venv/bin/python tools/model_v2.py evaluate \
  --predictions data/pregame \
  --postgame data/postgame \
  --v1 data/shadow/v1 \
  --enrollment data/shadow/enrollment.jsonl \
  --first-five-monitor-build /tmp/v2-repeated-error-calibration/first-five-monitor-build-v1.json \
  --output reports/model_v2/evaluation.json
```

방향 인지형 5이닝 모니터는 동결된 최종 프리게임 아티팩트와 체크섬으로
검증된 공식 포스트게임 아티팩트만 결합한다. 누락, 불일치, 경기 시작 이후
아티팩트는 복원하거나 추정하지 않고 제외하며, `report-audit`와 `evaluate`는
동일한 모니터 빌드를 입력으로 받아야 한다. 이 빌드는 진단 근거일 뿐 fitted
아티팩트를 설치하거나 quarantine을 해제하지 않으며, shadow 승인 또는 자동
promotion을 수행하지 않는다. 검증에 실패하면 해당 근거는 fail-closed로
처리한다.

Pass `--v1-capture` and `--v2-projection` together when market-result auditing
is required. The grader binds the immutable V1 total direction to the exact V2
threshold snapshot and records `source_model: V1`; an unattributed total result
does not enter the V1 first-five-under monitor.

Candidate, scored, excluded, and A/B/C counts remain separate. Missing pregame evidence is excluded or unscorable; it is never reconstructed from the result. A single postgame result can create a review tag but cannot change production weights, thresholds, or promotion gates.

## Repeated-Error Calibration Lifecycle

Repeated-error calibration is a local, immutable lifecycle. Run it from the
repository root, write every candidate to a new temporary location, and review
the machine-readable reports before considering an install. None of these
commands authorizes V1 replacement, V2 promotion, or first-five shadow use.

Start each daily run with the source and training preflight:

```bash
rm -rf /tmp/v2-repeated-error-calibration
CALIBRATION_REVISION="$(
  .venv/bin/python -c \
    'from analysis_tools.model_v2.handoff_residual import calibration_builder_revision; print(calibration_builder_revision(require_clean=True))'
)"
RUN_CONVERSION_REVISION="$(
  .venv/bin/python -c \
    'from analysis_tools.model_v2.run_conversion_support import calibration_builder_revision; print(calibration_builder_revision(require_clean=True))'
)"
EVALUATOR_REVISION="$(
  git log -1 --format=%H -- analysis_tools/model_v2/evaluate.py
)"
.venv/bin/python tools/model_v2.py calibration-preflight \
  --config config/model_v2.yaml \
  --training-pointer data/training/current \
  --source-cache cache/model-v2-sources \
  --frozen-pregame-root data/pregame \
  --official-postgame-root data/postgame \
  --output-generation-root /tmp/v2-repeated-error-calibration/training \
  --output /tmp/v2-repeated-error-calibration/preflight.json
```

The preflight reads the lowercase `data/training/current` JSON pointer,
validates its generation and hashes, inventories each calibration family, and
writes a successor generation only below `/tmp`. It does not fetch missing
sources. A family whose verified inputs or sample floor are incomplete is
`deferred`; continue checking its runtime fallback, but do not invent rows or
install an artifact for it.

Fit the three families independently. The first-five fit also receives the
source training pointer and frozen pregame root used to re-establish its park
trust boundary:

```bash
.venv/bin/python tools/model_v2.py fit-first-five-calibration \
  --config config/model_v2.yaml \
  --training-pointer /tmp/v2-repeated-error-calibration/training/current \
  --source-training-pointer data/training/current \
  --frozen-pregame-root data/pregame \
  --implementation-revision "$CALIBRATION_REVISION" \
  --seed 20260714 \
  --output /tmp/v2-repeated-error-calibration/first-five-calibration-v1.json

.venv/bin/python tools/model_v2.py fit-handoff-residual \
  --config config/model_v2.yaml \
  --training-pointer /tmp/v2-repeated-error-calibration/training/current \
  --implementation-revision "$CALIBRATION_REVISION" \
  --seed 20260714 \
  --output /tmp/v2-repeated-error-calibration/bullpen-handoff-residual-v1.json

.venv/bin/python tools/model_v2.py fit-run-conversion-support \
  --config config/model_v2.yaml \
  --training-pointer /tmp/v2-repeated-error-calibration/training/current \
  --implementation-revision "$RUN_CONVERSION_REVISION" \
  --seed 20260714 \
  --output /tmp/v2-repeated-error-calibration/run-conversion-support-v1.json
```

A ready fit validates its own closed schema, finite values, temporal bounds,
implementation revision, and canonical checksum before publishing. A
not-ready fit returns its family-specific deferred report and does not publish
the requested artifact. Before replay, verify each file still has the exact
checksum reported by its fit command. The replay loaders validate the checksum
again against every frozen scheduled first pitch; a missing, stale, malformed,
future-dated, or hash-mismatched artifact is not usable.

Always compile a fresh legacy baseline. Compile a component replay only when
that component produced a ready artifact:

```bash
.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant baseline \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-baseline

.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant first-five \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --first-five-artifact /tmp/v2-repeated-error-calibration/first-five-calibration-v1.json \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-first-five

.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant handoff \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --handoff-artifact /tmp/v2-repeated-error-calibration/bullpen-handoff-residual-v1.json \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-handoff

.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant run-conversion \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --conversion-artifact /tmp/v2-repeated-error-calibration/run-conversion-support-v1.json \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-run-conversion

.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant combined \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --first-five-artifact /tmp/v2-repeated-error-calibration/first-five-calibration-v1.json \
  --handoff-artifact /tmp/v2-repeated-error-calibration/bullpen-handoff-residual-v1.json \
  --conversion-artifact /tmp/v2-repeated-error-calibration/run-conversion-support-v1.json \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-combined
```

Compile `--variant combined` only when all three artifacts are ready. Every
replay must use the same config, fitted model, frozen snapshots, and seed.
Component variants activate exactly their named component; they are evaluation
artifacts, not live v2 artifacts.

Evaluate every available replay root. Omit a component root and artifact
together when that fit was deferred, and omit the combined root unless all
three component replays exist:

```bash
.venv/bin/python tools/model_v2.py evaluate-repeated-error-calibration \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --baseline-root /tmp/v2-repeated-error-calibration/replay-baseline \
  --frozen-pregame-root data/pregame \
  --first-five-root /tmp/v2-repeated-error-calibration/replay-first-five \
  --handoff-root /tmp/v2-repeated-error-calibration/replay-handoff \
  --run-conversion-root /tmp/v2-repeated-error-calibration/replay-run-conversion \
  --combined-root /tmp/v2-repeated-error-calibration/replay-combined \
  --first-five-artifact /tmp/v2-repeated-error-calibration/first-five-calibration-v1.json \
  --handoff-artifact /tmp/v2-repeated-error-calibration/bullpen-handoff-residual-v1.json \
  --conversion-artifact /tmp/v2-repeated-error-calibration/run-conversion-support-v1.json \
  --official-postgame-root data/postgame \
  --implementation-revision "$EVALUATOR_REVISION" \
  --bootstrap-seed 20260714 \
  --bootstrap-resamples 2000 \
  --output /tmp/v2-repeated-error-calibration/acceptance-v1.json
```

The evaluator does not trust supplied replay scores. The `--config`,
`--fitted`, `--frozen-pregame-root`, and active artifact options are mandatory
recompilation inputs introduced with the acceptance evaluator. It independently
recompiles the baseline and every candidate, then requires their bytes,
identities, lineages, probabilities, score-array hashes, and late-draw hashes
to match the supplied replay publications before scoring. The official
postgame root is read through one pinned descriptor and every publication must
have a valid checksum manifest.

Revision inputs are also path-pinned. The handoff and run-conversion builders
reject a dirty allowlist or a revision other than their latest allowlisted
commit. The first-five revision must resolve to a commit, and the evaluator
rejects a supplied revision other than the latest commit affecting
`evaluate.py`. Recompute the three shell variables after changing code.

Inspect each independent decision, the combined decision when present,
candidate exclusions, chronological block sizes, all 2,000-resample intervals,
and the score and RNG invariants. A missing floor is `deferred`, never a pass.
Deferred first-five stays on the internal `5 / 9` diagnostic fallback with no
published first-five probability and remains quarantined. Deferred conversion
emits the exact `artifact_unavailable` gate and fails closed only for active
response claims without changing scores or probabilities. Deferred handoff has
no strict-v2 fallback, so a strict v2 writer blocks that game.

The Task 10 run found first-five fit coverage ready, but handoff and
run-conversion coverage deferred. Its complete `data/postgame` evidence root
also contains publications without the required checksum manifests, so the
authoritative evaluation is blocked. No acceptance manifest exists, no fitted
calibration artifact has been installed in `data/fitted`, nothing has been
promoted, and no shadow approval manifest has been created. A smaller
checksum-valid publication selection is diagnostic only and cannot replace the
complete evidence root.

Only a checksum-valid `passed` component named by the acceptance manifest may
later be atomically installed at its versioned `data/fitted` path. Installation
advances that component to `replay_accepted`; it is not model promotion. The
first-five product remains quarantined at this state. After a human reviews the
acceptance report and gives a separate explicit approval, a later operation may
create `repeated-error-calibration-approval.v1` with the acceptance manifest
hash, `approved_components: ["first_five"]`,
`approved_by: "explicit-user-approval"`, an approval timestamp no earlier than
the acceptance timestamp, and its own canonical `sha256`. That separate,
immutable manifest advances only first-five to `shadow_monitoring`. Do not
create it during fitting or evaluation, and do not reuse it after any pinned
hash or revision changes.

There is no YAML switch for lifecycle state. Editing artifact paths, thresholds,
or other YAML values cannot clear first-five quarantine, manufacture an
acceptance decision, or authorize shadow use. The live reader re-derives state
from exact artifact, config, source, baseline, cohort, compiler, simulator,
model, evaluator, acceptance, and approval hashes; any mismatch returns to the
fail-closed state.

Legacy `v2-live-game.v1` and `v2-live-slate.v1` replays remain byte-compatible.
They retain their historical projections, first-five probabilities, priorities,
hashes, normalized values, and rendered Korean text whether or not new
calibration files exist. The legacy-only compiler path does not open those
files. Compatibility readers may add `source_schema_version` to the read-only
view, but they do not upgrade the source artifact or apply v2 lifecycle state
to it.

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
