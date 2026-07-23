# Pregame Pipeline Operations

The pregame pipeline prepares source-backed baseball work before confirmed
lineups arrive, finalizes only from a confirmed lineup captured before first
pitch, and publishes immutable V1/V2 review artifacts.

## Timing Targets

- A warm confirmed-lineup run should finish within 90 seconds.
- A cold run, including bounded targeted refreshes, should finish within five
  minutes.
- The checked-in local warm fixture is a stricter engineering gate and must
  finish within 15 seconds using a real monotonic `perf_counter`.

Every run records stage elapsed times, cache hits and misses, lineup deltas,
targeted refreshes, V1 state, V2 counts, parity, and limitations in
`pipeline-run.json`. Record observed warm and cold times with the run ID during
daily operation; do not infer them from the targets. Response cache metrics
count only actual response-row reads, hits, and misses; approved exclusions
are reported separately and never count as cache hits.

## Daily Flow

Run `prepare` as early as practical. The expected-lineup document is the
baseline for identity checks and incremental response work.

```bash
.venv/bin/python tools/pregame_pipeline.py prepare \
  --date 2026-07-24 \
  --expected-lineups cache/kbo_2026-07-24_expected_lineups.json
```

After every lineup and starter is confirmed, save one canonical confirmed
lineup document and run `finalize`. Its capture timestamp must be strictly
before the first pitch of every game in the slate.

```bash
.venv/bin/python tools/pregame_pipeline.py finalize \
  --date 2026-07-24 \
  --lineups data/pregame/2026-07-24/sources/confirmed-lineups.json \
  --expected-lineups cache/kbo_2026-07-24_expected_lineups.json \
  --verify-full-recompute
```

A successful finalization with no V1 captures returns
`status: v1_input_required`. This is an expected handoff, not a completed
publication. Confirm `completed`, `blocked`, and `partial` counts, V2 projected
and blocked counts, parity status, limitations, source timestamps, and stage
timings in the JSON response and `pipeline-run.json`.

Codex then reads the finalized `analysis-packet.md`, creates the ordinary
frozen V1 capture files under the selected V1 root, and calls `publish` with
the finalization run ID. Waiting alone does not generate V1 captures and does
not advance the run. Each V1 handoff file must copy the canonical ordered
`away_team_id` and `home_team_id` from its game in
`v2-input/final-snapshot.json`; publication rejects missing or swapped IDs.

```bash
.venv/bin/python tools/pregame_pipeline.py publish \
  --date 2026-07-24 \
  --run-id RUN_ID_FROM_FINALIZE \
  --v1-root cache/pregame/2026-07-24/v1
```

Publication validates each V1 capture against the exact frozen input hash,
snapshots the validated files, reruns the bound V2 publication step, verifies
checksums, and writes the final marker last. Mutable ingress remains under
`data/pregame/YYYY-MM-DD/sources/`; immutable output is committed separately
at `data/pregame/YYYY-MM-DD/final/`. Treat that `final/` child as create-once
output for the date.

The published `v2-input/manifest.json` keeps bundle-relative source paths.
Replay it with the published `final/v2-input` directory as the repository root;
it must not depend on `cache/`, the finalize staging directory, or the mutable
source ingress. Both `final/v2-input/SHA256SUMS` and the top-level
`final/SHA256SUMS` must verify before accepting or replaying a publication.

## Parity Rule

Run `finalize --verify-full-recompute` every day for five consecutive distinct
FINAL slates. Full verification bypasses response caches and precomputed
response rows and exclusions, so every non-excluded hitter must have enough
raw evidence to recompute. Pitch averages use the opponent starter's full
pitch usage mix; velocity averages and both opportunity counts use the
starter's top-three velocity mix. Incremental and full pitch and velocity
averages must agree within `1e-9`, and V2 input and projection hashes must
match. Only after five consecutive FINAL dates pass may full recomputation
become optional. Any parity failure resets the operational confidence
sequence; resume the daily verification rule until five new consecutive FINAL
slates pass.

## Recovery

### `operator_source_session`

This limitation means a browser-backed or operator-owned source is absent or
insufficient. Do not substitute unrelated cache rows. Before first pitch,
complete the named operator source session, freeze only the referenced source
records, and rerun `finalize` with the same confirmed lineup document. If the
source cannot be recovered before cutoff, leave the affected game visible as
partial or blocked and do not publish it as complete.

### Parity Failure

Do not publish a run whose parity status is `failed`. Preserve its staging
directory and `pipeline-run.json`, compare the incremental and
`parity-full` response aggregates and V2 hashes, repair the causal input or
cache defect, and rerun `finalize --verify-full-recompute`. Never waive the
`1e-9` response tolerance or copy a prior pass into the run.

### Immutable-Output Conflict

Never overwrite, delete, or edit an existing final publication to force a
retry. Compare its input contract, V1 snapshot hashes, fitted/config hashes,
root checksum manifest, and final marker with the requested run. Reuse it only
when the complete contract matches. A differing request for the same dated
`final/` identity is a hard conflict; retain both the immutable publication
and the conflicting temporary tree for audit.

### First-Pitch Cutoff

The confirmed lineup capture, actual frozen manifest generation time, actual
publication time, and every selected source timestamp must be strictly earlier
than every scheduled first pitch in the slate. Historical replay tests must
inject an explicit replay clock; production never derives those times from the
lineup capture. Frozen sources must also match the exact declared schema, date,
phase, hash, and contained path. Filesystem modification time is never source
provenance. A timestamp-free legacy source is eligible only under its exact
approved dated path/schema contract, using the deterministic conservative
upper bound derived from first pitch. At or after the cutoff, do not backdate,
fabricate, or silently replace a source. Stop the prospective run, record the
exact late or missing path, and resume on the next eligible slate.

## Verification Commands

Run the fast-path suite:

```bash
.venv/bin/python -m unittest discover -s tests/pregame_pipeline -p 'test_*.py' -v
```

Run the complete repository suite:

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```

For the checked-in July 23 golden fixture, require four completed games, zero
blocked games, 72 hitters, passed parity, four V2 projections, zero V2 blocks,
and no `20260723-OB-KT` game. A market-only threshold change must retain the
same baseball hashes with zero visual-player and V2-baseball recomputes.
