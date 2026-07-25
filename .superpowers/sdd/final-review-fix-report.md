# Final Review Fix Report

## Status

`BLOCKED`

The final-fix brief requires the frozen July 24 fixture to contain actual
source-backed per-pitch `stuffStats` rows and per-velocity-band `velocityAvg`
rows. It also requires an immediate blocked result, before changing the
83-player contract, when that exact count cannot be supported truthfully.

The available read-only pregame caches support at most 81 of the 83 frozen
Visual player identities as raw. The remaining two profiles exist only as
weighted-response bridge derivations with missing raw opportunity counts.
Representing them as raw-ready would fabricate evidence.

No production code, test, fixture contract, plan, design, dependency, or
protected file was changed. No implementation commit was created; this report
is the sole intended tracked change.

## Branch State

- Worktree:
  `/Users/minhyeok/workspaces/analytical_app/.worktrees/confirmed-lineup-operational-sla`
- Branch: `codex/confirmed-lineup-operational-sla`
- HEAD and requested base:
  `b04e1a573a6268c46d19876b6f9c6d84e2160ab3`
- Tracked worktree state before the evidence audit: clean
- Tracked change after the audit:
  `.superpowers/sdd/final-review-fix-report.md` only

## Raw Source Inventory

All three source snapshots are prospective, pre-July-24, season-cumulative
2026 profiles. Each profile has a non-empty `stuffStats` array and a
four-row `velocityAvg` array.

### July 9 Confirmed Raw Cache

- Sanitized source date to preserve: `2026-07-09`
- Source profiles: 94
- `stuffStats` row distribution:
  - 87 profiles with 8 rows
  - 3 profiles with 9 rows
  - 2 profiles with 7 rows
  - 1 profile with 6 rows
  - 1 profile with 3 rows
- `velocityAvg`: 94 profiles with 4 rows
- Season: 94 profiles with `year = 2026`
- SHA-256:
  `322ede2d8007c71d710727851fff0466a1723630c9dc445226f4b405944fead4`
- Read-only source:
  `cache/visualbaseball/2026-07-09/confirmed/raw/batter_savant_local_confirmed.json`

### July 18 Prelineup Raw Cache

- Sanitized source date to preserve: `2026-07-18`
- Source profiles: 90
- `stuffStats` row distribution:
  - 87 profiles with 8 rows
  - 2 profiles with 9 rows
  - 1 profile with 7 rows
- `velocityAvg`: 90 profiles with 4 rows
- Season: 90 profiles with `year = 2026`
- SHA-256:
  `2b3ff8c2cc9728f0c2c9a0df9f8fde9b1197136e2788decc3d605bc2faf069b0`
- Read-only source:
  `cache/visualbaseball/2026-07-18/prelineup/raw/visual_api_raw.json`

### July 21 Addendum Raw Cache

- Sanitized source date to preserve: `2026-07-21`
- Source profiles: 21
- `stuffStats` row distribution:
  - 17 profiles with 8 rows
  - 2 profiles with 7 rows
  - 1 profile with 9 rows
  - 1 profile with 4 rows
- `velocityAvg`: 21 profiles with 4 rows
- Season: 21 profiles with `year = 2026`
- SHA-256:
  `2980fb653186efc331a4302b432d9e79a6225c9ea91beb4c8790a8511e93424a`
- Read-only source:
  `cache/visualbaseball/2026-07-21/prelineup/raw/expected_lineup_batter_addendum.json`

### Combined Identity Inventory

- Raw source rows across the three files: 205
- Unique public player IDs with 2026 raw arrays: 129
- Frozen July 24 Visual response player IDs: 83
- Direct identity matches in the three raw files: 79
- The direct selection uses the latest available source date for duplicate
  player IDs.

The frozen Visual response hash is:

`e6f7ef10f09068df7fb7666427ac32e83fed65c4bf85721ae439427ce7e80c4f`

Its read-only source is:

`data/pregame/2026-07-24/derived/confirmed-visual-response.json`

## Prepared Cache Audit

The read-only July 24 prepared player index contains nested
`response_equivalent_bridge.source_profile` records:

- SHA-256:
  `f9de2c04018ff7e1e8b2ad81de778130e7632f727e7b75e232afa276ad0fed8b`
- Read-only source:
  `cache/pregame/2026-07-24/prepared/player-index.json`
- Frozen Visual identities with numeric `total` on every `stuffStats` row and
  numeric `abs` on every `velocityAvg` row: 81
- Frozen Visual identities without those raw opportunity counts: 2

The two unsupported profiles are:

| Player ID | Player | Team | Raw defect | Required classification |
|---|---|---|---|---|
| `52415` | 이재현 | 삼성 | every pitch `total` is `null`; every velocity `abs` is `null` | `weighted_only` or approved exclusion |
| `65898` | 김웅빈 | 키움 | every pitch `total` is `null`; every velocity `abs` is `null` | `weighted_only` or approved exclusion |

Both records are labeled:

`lossless reconstruction of source-backed weighted response and sample totals`

Those reconstructed arrays are precisely the evidence form prohibited by
finding 7. Neither player ID appears in any of the three prospective raw
source files. Searches of the other July 24 pregame JSON caches found no
independent raw batter profile for either player.

## Freshness Evidence

For a July 24 game date:

- July 9 profiles are 15 days old.
- July 18 profiles are 6 days old.
- July 21 profiles are 3 days old.
- All three source dates are pregame and non-future.
- All source profiles declare season 2026.

A deterministic season-cumulative policy could truthfully accept these
snapshots if its maximum age is at least 15 calendar days. That policy was not
implemented because the hard 83-player evidence gate failed first.

## Weighted Parity Evidence

Selecting the latest profile from the three direct raw files supports 79
frozen identities. Recomputing the rounded pipeline pitch and velocity
aggregates from those selected snapshots matches 66 of the 79 frozen July 24
weighted rows.

This mismatch is not evidence that the raw rows are invalid: the raw snapshots
have different capture dates from the later frozen July 24 response. It does
mean the current frozen weighted values cannot be claimed as recomputations of
that exact sanitized source selection. A truthful fixture must freeze expected
weighted values from the same raw snapshot chosen for each player and bind
those source hashes.

The exact-count blocker remains independent of parity: only 81 of the 83
frozen identities have complete raw rows anywhere in the audited read-only
pregame cache.

## Test And Change Evidence

The required TDD implementation and verification gates were not started.
The brief requires blocking before changing the 83-player contract when raw
evidence cannot support it.

Evidence-only commands completed successfully:

- JSON shape, season, row-cardinality, and public-identity inventory
- SHA-256 inventory for all candidate raw sources and frozen references
- Direct raw-source overlap against the 83-player frozen response
- Prepared-cache completeness check requiring numeric pitch `total` and
  velocity `abs`
- Repository-wide July 24 raw-key search
- `git status --short --untracked-files=all`
- `git diff --stat`
- `git diff --check`

Before this report was updated, the final three Git commands produced no
output. Afterward, Git reports only this tracked report.

## Unblocking Evidence Needed

Provide immutable pregame 2026 raw Visual snapshots for both:

- `52415` 이재현
- `65898` 김웅빈

Each profile must include source-backed per-pitch `stuffStats` rows with
numeric `total`, per-band `velocityAvg` rows with numeric `abs`, a truthful
pregame capture date, and a bindable immutable source hash. Weighted
aggregates or bridge-derived arrays are insufficient.

Once those two source profiles exist, the exact 83-player contract can be
preserved and all eight Important findings can proceed through TDD in one
coherent change.
