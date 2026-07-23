# KBO V2 Feature Contract

Status: field, unit, sample, provenance, and module contracts.
Version: 2.0

## Scope and Ownership

This document is the typed boundary between immutable pregame evidence and the
live core. It owns names, units, null behavior, opportunity counts, priors,
as-of rules, provenance, and module ownership. It does not own live weights,
market selection, audit grading, miss causes, or postgame adjustments.

Every feature row is attached to one `game_id`, one `pregame_revision`, one
`feature_as_of` timestamp, and one declared owner. A field is unavailable when
its value or its opportunity count is missing; absence is not zero.

## Snapshot and Provenance Contract

The pregame artifact must contain:

- `game_id`: stable game identifier.
- `scheduled_first_pitch`: timezone-aware timestamp in KST.
- `feature_as_of`: timezone-aware extraction timestamp strictly before first
  pitch for final artifacts.
- `pregame_revision`: content hash of the canonical snapshot.
- `source_hashes`: source name to content hash for every external or local
  input.
- `lineup_phase`: `projected`, `confirmed`, or `final`.
- `identity_status`: resolved game, team, starter, and hitter IDs.
- `availability_flags`: field-level reason codes for missing or weak evidence.

Final scoring rejects a post-first-pitch `feature_as_of`, an unresolved starter
identity, a same-name conflict, or a source hash that is not recorded. Source
priority and disagreements are retained as provenance; a later refetch cannot
replace the frozen final snapshot.

Odds, payout, line movement, market consensus, and product labels are stored in
the market artifact only. They are not valid feature-contract inputs.

## Field and Unit Contract

| Family | Fields | Unit and null behavior | Owner |
|---|---|---|---|
| Identity | game, team, player, starter IDs | stable string; unresolved is an error for final scoring | identities |
| Timing | scheduled first pitch, feature as-of | timezone-aware timestamp; final must be earlier | snapshots |
| Starter workload | IP, batters faced, pitch count, rest days | innings, batters, pitches, days; missing stays null | starter |
| Starter outcomes | H, BB, HBP, HR, SO, runs | counts per appearance or declared rate denominator | starter |
| Starter collapse | collapse probability and mutually exclusive collapse paths | probability in [0,1]; missing remains neutral uncertainty | starter |
| Starter shape | pitch type, velocity band, usage, whiff or CSW | pitch type string; velocity km/h; rates with opportunities | starter |
| Lineup response | pitch type AVG, velocity-band AVG | rate in [0,1] with actual opportunity count | offense |
| Lineup traffic | H, BB, HBP, K, OBP, contact | counts or rate with declared PA denominator | offense |
| Lineup damage | SLG, ISO proxy, HR, XBH, GDP, runner outs | rate or count with declared PA denominator | offense |
| Lineup conversion | conversion mean and baseline-relative traffic, damage, and conversion lifts | rate in [0,1] plus signed deltas; missing cannot create direction | offense |
| Lineup position | batting slot and expected PA weight | integer slot 1-9 and unit-sum weight | offense |
| Bullpen state | role tier, availability, recent appearances | enum plus appearances, pitches, and days | bullpen_defense |
| Bullpen projection | entry band, relief runs, quality | inning 1-9, runs, runs per inning | bullpen_defense |
| Defense and speed | errors, catcher control, steals, caught stealing | game or rate with declared opportunities | bullpen_defense |
| Environment | park, weather, interruption risk | park ID; weather units as sourced; risk enum | bullpen_defense |
| Market boundary | U/O threshold, full-game +/-1.5 availability | runs and boolean; never a baseball feature | segment_translation |

Pitch AVG and velocity AVG are one correlated `matchup_response` family. They
must not be emitted as two independent votes. Season and recent windows are one
season baseline plus one residual, not independent columns.

## Sample, Shrinkage, and Null Contract

Every rate carries `opportunities`, `source`, `adjusted_value`, and
`uncertainty`. For pitch and velocity response, `opportunities` means actual
measured pitch or velocity opportunities, never season PA.

For observed rate `r`, opportunities `n`, league prior `p`, and prior strength
`k`, the adjusted value is:

`(n * r + k * p) / (n + k)`

Missing or non-positive opportunities return the neutral role or league prior,
zero confidence, and an explicit `missing_opportunities` flag. Small samples
cannot create a strong final contribution. A 3-day window below its configured
minimum is descriptive only. The configured minimum and `k` are part of the
model artifact and are selected only by approved walk-forward fitting.

Lineup weights are expected-PA weights that sum to one and decline by batting
slot. Top-six and full-lineup values are two views of this same weighted
estimate. Store dispersion and top-two contribution share separately from the
mean.

## Module Ownership

| Module | May read | Must emit |
|---|---|---|
| identities | game schedule and player registries | locked IDs and conflict flags |
| snapshots | canonical source payloads | revision, timestamp, and source hashes |
| starter | starter rows and opponent lineup features | IP, exit, traffic, damage, survival distributions |
| offense | lineup rows and starter shape | traffic, damage, response, dispersion, conversion inputs |
| bullpen_defense | pitcher usage, roles, park, weather, defense | entry bands, role quality, environment modifiers |
| segment_translation | simulation outputs and secured thresholds | first-five/full-game products and market eligibility |
| review | pregame artifact and official postgame artifact | component grades, causes, tags, and review evidence |

No module may create a second field with the same semantic ownership. A
consumer may derive a view, but the canonical field and its provenance remain
with the owner above.

The live compiler passes starter collapse and offense conversion facts to
segment translation as priority context. Segment translation may block a
priority with a reason code, but it cannot rescore either canonical field.

## Market Isolation

The live core receives only threshold and availability facts after baseball
projection. Changing odds or payout must leave every baseball feature,
simulation input, distribution, and win probability byte-identical. Changing a
threshold may change only the final market label.

## Contract Failures

Reject final scoring for post-first-pitch data, unknown source hashes,
unresolved IDs, missing required opportunity counts, invalid units, or undeclared
fields. Preserve the artifact with a reason code so review can distinguish
data uncertainty from a baseball-model miss.
