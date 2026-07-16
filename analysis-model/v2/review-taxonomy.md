# KBO V2 Review Taxonomy

Status: postgame review and audit vocabulary only.
Version: 2.0

## Scope and Ownership

This document owns game-script grading, the A/B/C rubric, six primary causes,
secondary tags, review restrictions, and the historical V1 mapping boundary.
It does not add live scoring rules. It does not edit the frozen V1 text. A
review explains what happened against the frozen pregame artifact; it cannot
rewrite that artifact or feed the same game's result back into a pick.

## A/B/C Rubric

Market result and script quality are recorded separately. A market hit cannot
create an A by itself.

Score six components at 0, 0.5, or 1.0 and multiply by the weights below:

| Component | Weight |
|---|---:|
| Starter survival and collapse source | 25 |
| Scoring environment | 20 |
| Side and margin | 15 |
| Traffic creation | 15 |
| Run conversion | 15 |
| Bullpen timing and effect | 10 |

Renormalize only when at least four components and at least 70 original weight
points are scorable. Otherwise mark the game `EXCLUDED` for insufficient
evidence.

- `A - script aligned`: score at least 75, the primary scoring source is
  correct, and the predicted starter-collapse side is not inverted.
- `B - partial alignment`: score 45-74, or score at least 75 with a primary
  source or timing inversion.
- `C - script diverged`: score below 45, or the central starter/offense script
  is reversed without side or scoring-environment support.
- `EXCLUDED`: cancellation, leakage, insufficient pregame evidence, or
  insufficient scorable postgame evidence.

Traffic and conversion remain separate. If traffic and BaseRuns or RE24 support
the pregame path but sequencing, GDP, or extreme LOB suppresses actual runs,
record `traffic_model_supported` with `sequencing_conversion_loss`. Do not lower
the underlying traffic feature for that sequencing result.

## Six Primary Causes

Every scorable miss has exactly one primary cause. Secondary tags may add
context but cannot create a second primary owner.

| Primary cause | Meaning | Default owner |
|---|---|---|
| `starter` | starter survival, collapse, command, workload, or history error | starter |
| `offense` | lineup traffic, damage, cycle, response, or conversion error | offense |
| `bullpen_defense` | relief timing, role quality, defense, speed, or environment path | bullpen_defense |
| `segment_translation` | first-five/full-game transfer, side/handicap/total translation, or product conflict | segment_translation |
| `data_uncertainty` | missing, weak, stale, tiny-sample, identity, or provenance evidence | contract boundary |
| `external_variance` | weather, cancellation, unusual event, or non-model game state | review boundary |

Primary cause selection is based on the failed pregame claim, not the market
that happened to lose. A single game receives one cause even when a secondary
tag records a contributing mechanism.

## Secondary Tags

The controlled secondary vocabulary is:

`sample`, `role_uncertainty`, `pitch_mix`, `stability`, `survival`, `history`,
`command`, `collapse`, `cluster`, `cycle`, `concentration`, `conversion`,
`traffic`, `damage`, `scoring_floor`, `hr`, `total_line`, `under_break`,
`segment`, `handedness`, `margin`, `separation`, `bullpen`, `bridge`, `timing`,
`volatility`, `top_six`, `gate`, `availability`,
`blowout`, `defense`, `speed`, `lower_third`, `handicap`, `market_selection`,
`weather`, `external_event`, `sequencing`, `data_missing`, `provenance`,
`identity`, `market_rule`, `first_five`, `full_game`, `late_add_on`,
`opponent_resistance`.

Tags describe evidence such as traffic, sequencing, or role tier. They do not
change component scores, add independent votes, or become live rules merely by
appearing more than once.

## Single-Game Review Restrictions

- Grade only against the immutable pregame-final snapshot and official result.
- Keep market result, script grade, component scores, and causes separate.
- Do not use postgame facts, odds, payout, or later refetches as pregame inputs.
- Do not tune weights, priors, thresholds, or gates on one game.
- Do not add a live rule from one result. A candidate adjustment needs repeated
  evidence and an approved versioned change outside the audit record.
- Do not infer a missing legacy claim from the final pick or final score.
- Do not score a cancelled, delayed, shortened, leaked, or unscorable game as a
  normal A/B/C result.
- If a first-five read is correct but the full game fails, retain the segment
  distinction and do not label the entire side model wrong.
- A review may preserve a correct traffic read while assigning a conversion
  miss. This is not permission to rewrite the traffic feature.
- The 73-game diagnostic window is for audit evidence, not hyperparameter
  selection or a promotion claim.

## Legacy Map Dispositions

`rule-map.csv` is an evidence index for the 74 V1 miss classes at
`analysis-model/main.md:L1625-L1698`.

- `live`: the rule has a current pregame counterpart owned by `core.md` or a
  contract gate owned by `feature-contract.md`. The mapped legacy label remains
  review evidence; the live counterpart is the only scoring owner.
- `review_only`: retain the V1 label for postgame classification and evidence,
  but do not execute it during pregame scoring.
- `historical`: preserve the V1 wording and source anchor for audit traceability
  only. It is not an active V2 gate or a new rule.

When multiple V1 labels describe one mechanism, the map records one of these
ownership notes: `consolidated` for one live owner, `retained` for a distinct
first-five/full-game or market product, or `historical` for review context only.
No row silently deletes a source label or transfers ownership to two documents.

## Review Record

Each review record must include the game ID, pregame and postgame revision
hashes, component scores, script grade, exactly one primary cause, secondary
tags, market results, and evidence references. A review adjustment states the
next analysis check as historical guidance. It does not mutate V1 or the live
V2 core in place.
