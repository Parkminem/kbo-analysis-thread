# KBO V2 Core

Status: live pregame scoring and gates only.
Version: 2.0
Revision: 2026-08-03 approved repeated-error guardrails

## Scope and Ownership

This document owns the live pregame decision path after the feature contract has
validated an immutable, as-of snapshot. It defines scoring families, gates, and
the order in which first-five and full-game products are translated from one
simulation. It does not own field definitions, sample-size formulas,
provenance, postgame grades, miss labels, or next-slate calibration.

The core never reads odds, payout, line movement, or market consensus as a
baseball feature. It may read the secured total threshold and the availability
of the exact full-game +/-1.5 product only at the final product-translation
step.

## Pregame Gates

Before scoring, require:

- A game, team, starter, and confirmed hitter identity for every used player.
- A final-lineup snapshot timestamped before official first pitch.
- Measured pitch-type and velocity-band response when a final analysis claims
  a pitch or velocity matchup.
- Explicit missing-data flags and neutral priors for unavailable fields.
- A fixed full-game +/-1.5 handicap. Full-game +/-2.5 is discarded.
- A separate first-five threshold and a full-game threshold when both products
  are evaluated.
- An integrated FINAL priority report requires a source-backed projected V2
  artifact that records the approved priority-guardrail contract and its
  market evaluation. A directional-only diagnostic may remain visible, but it
  cannot authorize integrated priority publication.

If an input fails a gate, produce a capped or pass result with the reason. Do
not silently remove the affected input or upgrade another module to compensate.

## Scoring Order

1. Project each starter's expected innings, early-exit probability, traffic,
   damage, and survival or collapse path.
2. Score each confirmed lineup's traffic and damage using the feature contract's
   expected-PA weighting. Pitch and velocity response are one matchup family.
3. Project bullpen and defense by entry band, role tier, availability, and
   inning. Treat park and weather as environment modifiers and uncertainty.
4. Draw first-five and full-game score distributions from the same deterministic
   simulation snapshot.
5. Translate those draws to side, +/-1.5, and U/O products. Resolve opposite
   side/handicap conflicts before priority ranking.

Before step 5 ranks products, enforce the shared run-conversion gate and the
first-five side/under consistency gate. These gates preserve raw probabilities
and emit machine-readable priority-block reasons; they do not add scoring
weights.

Also enforce the approved priority-only guardrails:

- Block a full-game under when either bullpen confidence is below 0.20 and the
  under probability is no more than 5 percentage points above 50%.
- Treat a starter with at most 45 recorded outs and at most 200 pitch-mix
  opportunities as a newcomer sample. Block priorities that rely on that
  starter's own side/cover or on first-five/full-game under survival.
- Apply a V2 block to an integrated V1 product only when its direction, team,
  and exact market line match; an under block cannot remove an over or an under
  at another total, and a team-specific block cannot remove the opponent.
  Handicap matching uses the final displayed team and sign after the
  cover-probability flip.
- When V1/V2 agree on moneyline but prefer opposite exact +/-1.5 teams, remove
  the full-game moneyline and handicap from integrated priority only.
- Monitor source-marked V1 first-five under results without changing
  predictions until 30 eligible official outcomes make the sample ready for
  review.

These checks act after simulation. They never alter expected runs, raw product
probabilities, bullpen quality, or starter collapse scores.

## Starter Stability and Collapse

Starter scoring uses current component evidence, workload, role certainty, and
the confirmed lineup. ERA or WHIP alone cannot override a connected damage
path. Opponent history is context and cannot beat current K/BB, HR, workload,
and conversion evidence without a sufficient sample.

Apply these live gates:

- Short or role-uncertain starter samples cap side and handicap confidence.
- A short-sample starter may be treated as two-way variance when the opponent
  has weak response, low damage density, or runner-drag risk.
- Low BB does not suppress a hit-heavy contact chain without K, ground-ball,
  defense, and workload support.
- A stable 6-7 inning survival path suppresses opponent scoring when the lower
  third cannot extend innings.
- A connected top-six response with OBP, speed, or conversion can override
  stable-starter suppression.
- WHIP, BB, HR, or short-sample collapse risk remains active even when the
  lineup-wide response is weak.
- K/BB command suppression can cap a contact-only edge, but it is independent
  from HR/hard-contact suppression. A credible strikeout escape path never
  subtracts from a live multi-HR collapse tail; retain both outputs.

Starter outputs must retain expected innings, early-exit bands, traffic class,
damage subtype, and the reason for every confidence cap.

## Offense Traffic and Conversion

The offense score has two non-interchangeable paths:

- Traffic: pitch/velocity response, handedness, OBP, BB, contact, speed, and
  expected plate appearances.
- Conversion: SLG/ISO proxy, HR/XBH density, lineup adjacency, GDP and runner
  drag, lower-third extension, and the opposing starter or bullpen damage path.

Use season baseline plus one shrunk recency residual. Do not treat nested
30-day, 14-day, 7-day, and 3-day windows as independent votes. A 3-day signal
below its opportunity minimum is descriptive only.

Use the confirmed batting-order positions 1 through 6 as the top-six view. A
top-six mean must be accompanied by dispersion and concentration. One or two
extreme hitters cannot create a broad lineup upgrade without a connected
conversion path.

Apply these live gates:

- A recent-cycle crash caps side and handicap priority unless key-hitter damage
  or independent starter collapse clears it.
- A recent-cycle surge is an under-break or volatility signal until starter
  risk and conversion support independently upgrade a side.
- Team cycle sets the lineup-wide floor. Key-hitter cycle sets upper-tail
  damage: one-game noise adds no side weight, while two connected hitters with
  current extra-base damage can block a strong opponent side or under.
- Modest response can still support runs through connected traffic, doubles,
  speed, or lower-third extension against a hit-heavy starter.
- High hits or AVG do not imply runs, a side, or an over without conversion.
  A traffic edge cannot enter side priority without an independent conversion
  edge; keep the cleaner total or pass when those paths disagree.
- A low-response lineup can still score when the opposing starter has mixed
  collapse risk and confirmed damage bats.
- A favorite -1.5 needs separation conversion. An underdog +1.5 needs a
  credible scoring floor and survival path.

## Bullpen, Defense, and Environment

Project the probability of starter exit and the quality of the roles exposed in
innings 5-9. Split Tier A/B core arms from bridge, middle, long, and low-trust
roles. Previous usage is evidence only after availability and today's starter
length are joined.

Apply these live gates:

- Back-to-back use, 25+ pitches yesterday, or three appearances in four days
  limits a high-leverage reliever unless current availability is confirmed.
- Bullpen stress upgrades a full-game over only when today's starter path exposes
  the stressed roles early enough.
- A short or traffic-heavy start plus weak bridge quality can veto an underdog
  +1.5 and downgrade the associated full-game side.
- A first-five leader needs a usable sixth-to-eighth path before its full-game
  side or favorite -1.5 ranks high.
- Depleted Tier A/B arms block an underdog +1.5 unless starter length avoids the
  bridge.
- A full-game under checks early-margin exposure to Tier C/D or low-trust arms.
- Speed, catcher control, defense, and errors modify conversion and uncertainty;
  they cannot be silently omitted.

Weather and park are environment modifiers. Meaningful cancellation,
interruption, or shortened-game risk produces a weather-variable or pass result
and is not scored as a normal completed game.

## Segment and Product Translation

The first-five output is starter-segment evidence. The full-game output adds
the bullpen, defense, park, and weather path. Do not transfer a first-five edge
to the full game without the required handoff protection.

Apply these live gates:

- A 5.5+ first-five over needs early starter damage and confirmed top-six
  conversion. Full-game bullpen collapse alone is insufficient.
- A first-five under needs both starters to avoid an early 4+ run inning. If
  either starter retains that path after sample, command, HR/hard-contact,
  top-six connectivity, and bridge checks, block top priority; the stable
  starter cannot average away the vulnerable starter's tail.
- When the selected first-five side has a 4+ run upper-quartile path and the
  opposing starter retains at least as much collapse risk as the selected
  side's starter, block a simultaneous first-five under from priority. Keep
  both product probabilities visible and record
  `first_five_side_under_collapse_conflict`.
- Low lineup-wide response cannot create a first-five under when three or more
  credible HR/SLG bats face a starter with HR or hard-contact risk.
- A strong-starter first-five side is capped by broad opponent top-six
  resistance.
- A first-five side can outrank its full-game counterpart when bullpen protection
  is unproven. A full-game side cannot outrank a cleaner segment or total when
  it depends on an unprotected handoff.
- A total driven by one team's starter or bullpen collapse does not automatically
  support that team's moneyline or handicap.

Translate simulation probabilities only after these gates. Moneyline requires a
scoring-conversion edge. Favorite -1.5 requires separation. Underdog +1.5
requires a scoring floor and close-game survival. Opposite side and handicap
positions from one game cannot both enter the final integrated priority list.
When traffic improves without damage or conversion support, block the affected
team exposure or over with `run_conversion_gate_failed`; do not alter an under
or a separately supported pitching-side result.

Report raw home/away/draw probabilities separately from no-tie conditional
probabilities. Full-game side priority additionally requires historically
calibrated minimums for no-tie probability and raw win-probability gap. When
that calibration is pending, or V1/V2 disagree where agreement is required,
keep the side available for review but block automatic priority promotion. Do
not invent a slate-level cutoff, and do not transfer a blocked side into its
linked same-direction handicap without independent conversion and separation.

## Determinism and Boundary

The core consumes only fields declared by `feature-contract.md` and emits the
pregame claims consumed by downstream audit code. A final snapshot uses at
least 10,000 deterministic draws. Re-running the same snapshot and model
version must reproduce the same distributions and product grades.

Postgame observations and audit classifications belong to
`review-taxonomy.md`; they never change a live score during the same game.
