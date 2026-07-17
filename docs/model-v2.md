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
fit build-thresholds project start-shadow capture-v1 enroll-shadow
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
  --postgame data/postgame-attached/2026-07-17/20260717-LG-DOO.json \
  --reference-stats data/fitted/reference-stats-v1.json \
  --config config/model_v2.yaml \
  --output data/audits/2026-07-17/20260717-LG-DOO.json
.venv/bin/python tools/model_v2.py report-audit \
  --summary reports/model_v2/backfill-summary.json --output-root reports/model_v2
```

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
