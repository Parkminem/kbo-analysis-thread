# Pregame Pipeline Operations

The pregame operation layer prepares source-backed baseball work, applies only
confirmed lineups captured before first pitch, pauses for one authoritative V1
slate, and publishes one immutable V1/V2 Korean review tree.

## Timing Budgets

- Normal prepared confirmed-lineup run: five minutes or less.
- Targeted external-refresh run: eight minutes or less.
- Absolute wall-clock limit while required sources respond: ten minutes.
- Checked-in warm local fixture: less than 15 seconds.

The ten-minute limit is a stop condition, not a retry extension. Every run
records user wait, external wait, operator wait, compute time, source retries,
cache reuse, lineup delta work, V2 work, and the remaining budget. Use the
observed values in the JSON response and `pipeline-run.json`; do not report a
budget target as an observed duration.

## Daily Commands

Run `prepare` when the expected lineups are ready:

```bash
.venv/bin/python tools/pregame_day.py prepare \
  --date 2026-07-24 \
  --expected-lineups cache/kbo_2026-07-24_expected_lineups.json
```

By default, both `prepare` and `final` read:

```text
cache/pregame/2026-07-24/operation-inputs.json
```

Use `--inputs PATH` only when the frozen operation descriptor is elsewhere.

After all lineups and starters are confirmed, run:

```bash
.venv/bin/python tools/pregame_day.py final \
  --date 2026-07-24 \
  --expected-lineups cache/kbo_2026-07-24_expected_lineups.json \
  --lineups data/pregame/2026-07-24/sources/confirmed-lineups.json
```

Inspect the current operation without fetching sources:

```bash
.venv/bin/python tools/pregame_day.py status --date 2026-07-24
```

A valid final analysis normally returns `awaiting_v1`. Create one V1 slate
from the frozen analysis packet, then resume:

```bash
.venv/bin/python tools/pregame_day.py resume \
  --date 2026-07-24 \
  --v1-slate data/pregame/2026-07-24/v1-slate.json
```

After the V1 slate has been accepted, an ordinary retry needs no V1 argument:

```bash
.venv/bin/python tools/pregame_day.py resume --date 2026-07-24
```

Each command emits one JSON object on stdout. Exit codes are:

| Exit | Status | Meaning |
| ---: | --- | --- |
| 0 | `not_started`, `prepared`, `complete` | Command succeeded |
| 2 | `invalid_contract` | Input, authority, or context contract failed |
| 3 | `awaiting_v1` | Analysis is frozen and needs the one-shot V1 slate |
| 4 | `partial` | Analysis is incomplete; inspect game issues |
| 5 | `blocked` | A required source, identity, cutoff, or budget gate blocked work |

Read `games`, `v2_counts`, `parity`, `cache_readiness`,
`targeted_player_ids`, `reused_stages`, `remaining_stage`, `elapsed`, and
`budget` before using the output.

## Source Readiness

Raw Visual readiness requires the complete per-player pitch and velocity rows,
finite averages, nonnegative opportunities, an exact player/game binding, and
an observation strictly before first pitch. A player with only
`pitch_avg`/`velocity_avg` is `weighted_only`. It may be displayed as a
limitation, but it is not raw-ready and cannot satisfy raw parity.

Only an explicitly approved `approved_frozen_sample_exclusion` may replace a
missing raw profile. Exclusions remain visible and never count as cache hits.
Reordered-only hitters do not trigger a Visual query. Added hitters and
starter changes produce a deterministic, deduplicated target queue.

Betman supplies full-game and first-five total thresholds. OddsPortal supplies
the market favorite identity and the exact full-game `+/-1.5` handicap.
Market prices are provenance only: they never enter model direction,
probability, or feature values.

## Authority And Cutoff

The confirmed lineup capture, selected source observations, V1 generation and
storage, and publication must all be strictly earlier than every scheduled
first pitch. Equality with first pitch is late. Never backdate a source or use
filesystem modification time as provenance.

V1 remains the production decision authority and V2 remains diagnostic. The
V1 slate is validated against:

- The exact frozen input hash.
- Canonical away/home team order from `v2-input/final-snapshot.json`.
- The fitted V2 artifact and config snapshots.
- The pinned V1 rulebook metadata and bytes under
  `analysis-model/versions/v1-frozen.json` and `v1-frozen.md`.
- The exact prospective V2 staging authority and threshold hashes.

Changing any bound input requires a new analysis. Waiting does not create V1
captures or advance `awaiting_v1`.

## Immutable Output

Publication writes `data/pregame/YYYY-MM-DD/final/` once. It validates the
report before checksums and writes `FINALIZED` last. The tree contains:

- `final-snapshot.json`.
- Validated per-game V1 captures under `sources/v1/`.
- Prospective V2 artifacts under `derived/v2-output/`.
- `final-review.md`, the Korean operational report.
- Frozen analysis packet, runtime config, fitted artifact, and V2 input bundle.
- Bundle and root `SHA256SUMS`.
- `PUBLICATION-BUILD.json`, `pipeline-run.json`, and `FINALIZED`.

Verify both checksum manifests before accepting or replaying the publication.
Read `final-review.md` in section order: product table, pitch/velocity response,
batting cycle, bullpen, game review, integrated priorities, then limitations.
V1 choices are operational; V2 probabilities are diagnostic comparisons.

## Parity Rule

Full verification bypasses response caches and precomputed response rows.
Every non-excluded hitter must have enough raw evidence to recompute. Pitch
averages use the opponent starter's full pitch usage mix; velocity averages
and opportunity counts use the starter's top-three velocity mix. Incremental
and full pitch/velocity averages must agree within `1e-9`, and V2 input and
projection hashes must match.

Run full verification for five consecutive distinct FINAL slates before
making it optional. Any parity failure resets that confidence sequence. Never
waive the tolerance or copy a prior parity pass into a new run.

## Recovery

### `awaiting_v1`

Read the frozen `analysis-packet.json`/`.md`, produce one complete V1 slate for
the exact game set, and run `resume --v1-slate`. If V1 was already accepted,
run plain `resume`; analysis and V2 must be reused with zero recomputation.

### `partial`

Inspect every game's issues and `remaining_stage`. Refresh only the named
missing or stale source, preserving its original observed time and hash, then
rerun `final` with the identical confirmed lineup bytes. Do not promote a
partial game to complete manually.

### `blocked`

Resolve the named identity, source, parity, cutoff, or budget gate. An
`operator_source_session` limitation requires the operator-owned session; do
not substitute an unrelated cache. If the first-pitch cutoff has passed, keep
the blocked audit and stop the prospective run.

### Context Collision

Operation context is an append-only sequence under
`cache/pregame/YYYY-MM-DD/operation-context/`. Do not edit, rename, or delete a
record to force progress. Compare the bound expected lineup, confirmed lineup,
operation input hashes, and V1 capture-root identity. Reuse an identical
generation; preserve conflicting generations and start a corrected operation
only from canonical immutable inputs.

### Immutable-Output Conflict

Never overwrite or remove an existing `final/`. Compare its publication input
contract, V1 hashes, fitted/config hashes, checksums, and final marker. Reuse it
only when the full contract matches. Preserve a differing temporary tree for
audit.

## Verification Commands

```bash
.venv/bin/python -m unittest discover \
  -s tests/pregame_operations -p 'test_*.py' -v

.venv/bin/python -m unittest discover \
  -s tests/pregame_pipeline -p 'test_*.py' -v

.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```

The July 24 operation fixture requires 90 unique hitters: 81 source-backed
raw-ready profiles, two `weighted_only` profiles, and seven approved
exclusions. The truthful golden result stages three complete games with passed
parity and three V2 projections, blocks the two games containing the
weighted-only players, and does not publish a final tree. It targets the
17-player lineup delta plus those two non-ready profiles, never queries
reordered-only players, performs zero external or V2 baseball recomputation on
an identical partial rerun, and enforces the documented performance gates.
