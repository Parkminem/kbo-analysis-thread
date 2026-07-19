# KBO V2 Live Projection Pipeline Design

Date: 2026-07-19
Status: approved
Owner: analytical_app

## 1. Purpose

The V2 repository already contains starter, offense, bullpen, context, simulation,
market translation, V1 capture, shadow enrollment, evaluation, and promotion
components. It does not yet contain the live bridge that turns a frozen final KBO
slate into the structured `baseball_input` consumed by those components.

This design completes that bridge. A confirmed-lineup workflow must be able to
compile locally cached baseball evidence, produce deterministic V2 probabilities
and score distributions for every eligible game, compare those outputs with V1,
and store prospective shadow evidence without giving V2 production authority
before promotion.

## 2. Authority Boundary

Until the existing promotion gates pass:

- V1 owns the final integrated priority order.
- V2 publishes shadow probabilities, expected scores, distributions, and
  product-level judgments.
- V1 and V2 disagreements are retained as evidence, not silently reconciled.
- V2 must not change V1 weights, vetoes, selections, or priority order.
- A V2 probability is always labeled as the probability of the displayed
  selection, not as an unlabeled home-team probability.

The initial `side priority calibration` status remains pending. V2 side outputs
are diagnostic until a future prospective promotion decision explicitly changes
that status.

## 3. Scope

### 3.1 Included

- A canonical live source-manifest and compiled-slate contract.
- Local adapters for final snapshot, official player/team evidence, Visual
  Baseball response evidence, bullpen usage, batting cycles, and optional game
  context.
- Deterministic compilation of starter, offense, bullpen, and context inputs.
- Actual use of the fitted artifact's frozen priors, schema, and shrinkage
  parameters during live feature compilation.
- One slate command that compiles, projects, translates exact market thresholds,
  compares V1 and V2, and stores outputs.
- Prospective and replay execution modes.
- Structured JSON and Korean Markdown reports.
- Automatic shadow enrollment only when all immutable causal requirements pass.
- Unit, integration, and end-to-end tests, including a 2026-07-19 replay.

### 3.2 Not Included

- Automatic wagering, bankroll, stake, or expected-value logic.
- Using odds, prices, payout, popularity, or line movement as model features.
- Giving V2 final priority authority before promotion.
- Parsing narrative V1 Markdown into official structured V1 predictions.
- Backdating or reconstructing prospective artifacts after first pitch.
- Installing new dependencies without user approval.

## 4. Current Gap

The current `project` command accepts a precomputed `baseball_input`. The test
fixture supplies numeric starter, offense, bullpen, and context projections, but
the live final snapshot contains lineups, starter pitch mix, team batting cycles,
summary bullpen status, and market lines instead. It lacks the deterministic
compiler between those two forms.

The current projection path validates the fitted feature-schema hash but otherwise
does not use `v2-initial.json` to build live priors. The live compiler must use the
artifact's selected prior strengths, training-only label means, schema hash, and
parameter hash. A projection whose compiler did not consume those values is not a
valid fitted V2 projection.

## 5. Architecture

### 5.1 `live_sources.py`

This module loads an explicit source manifest and normalizes locally frozen source
files. It never reads browser state, credentials, cookies, or an unlisted cache
file. Every source record carries:

- source kind and local path;
- captured-at KST timestamp;
- content SHA-256;
- public source identifier or URL when available;
- game, team, and player identity fields;
- availability and validation status.

The loader rejects a supplied hash mismatch and records an explicit unavailable
reason for an optional missing source.

### 5.2 `live_input.py`

This module converts normalized evidence into one canonical `live-pregame.v1`
game and its allow-listed `baseball_input`.

It owns:

- game, team, starter, and lineup identity locking;
- final-lineup and pre-first-pitch validation;
- fitted-prior and shrinkage application;
- starter projection input construction;
- per-batter traffic, damage, conversion, and matchup-response construction;
- bullpen tier and workload input construction;
- neutral context handling with uncertainty;
- field-level data-quality flags and confidence caps;
- baseball-only input hashing.

It does not own market translation, V1 selection, or promotion decisions.

### 5.3 `live_pipeline.py`

This module orchestrates an entire slate:

1. Load and hash the source manifest.
2. Compile every eligible final game.
3. Run one deterministic joint first-five/full-game simulation per game.
4. Translate only the supplied exact market thresholds.
5. Compare V1 and V2 outputs without changing V1 decisions.
6. Write immutable game and slate artifacts.
7. Attempt shadow enrollment only in prospective mode.

A failure in one game does not erase valid projections for other games. The slate
summary reports `projected`, `blocked`, and `market_partial` counts separately.

### 5.4 `comparison.py`

The comparison layer accepts structured `v1-shadow-input.v1` records and V2
projection artifacts. It produces:

- V1 final priority and V2 diagnostic judgment;
- displayed-selection probability for each V2 product;
- expected first-five and full-game scores;
- agreement or disagreement by side, handicap, first five, and total;
- unavailable and confidence-cap reasons;
- authority labels showing V1 as production and V2 as shadow.

It never infers an official V1 prediction from prose.

### 5.5 CLI

The root CLI gains a `project-slate` command. Its stable inputs are:

```text
--manifest <live-source-manifest.json>
--fitted <v2-initial.json>
--config <model_v2.yaml>
--v1-root <structured-v1-directory>       optional
--shadow-start <shadow-start.json>        optional
--mode prospective|replay
--output-root <data/predictions>
--report-root <reports/model_v2>
```

The command writes machine-readable status and uses the repository's existing
exit-code classes. The existing one-game `project` command remains supported.

## 6. Input Contract

The source manifest contains slate metadata and references to local immutable
evidence. It does not duplicate full payloads or include secrets.

Required slate fields:

- game date;
- manifest creation timestamp;
- execution phase `FINAL`;
- scheduled first pitch per game;
- final snapshot reference;
- fitted artifact reference supplied at execution;
- source references and hashes.

Required game evidence:

- stable game and team identities;
- stable starter identities and handedness;
- nine ordered batters per team;
- starter current/prior component evidence;
- hitter current/prior component evidence;
- bullpen reliever role and recent workload evidence.

Optional evidence:

- Visual Baseball pitch and velocity response rows;
- batting-cycle windows;
- daily park factor, weather, defense, and catcher context;
- market thresholds.

Optional evidence never becomes favorable merely because it is missing.

## 7. Feature Compilation

### 7.1 Starter

Starter compilation uses training-only fitted priors plus pregame current evidence
for appearances, outs, batters faced, traffic, home runs, strikeouts, runs,
rest, pitch count, role certainty, and pitch-mix quality. Opponent pitch/velocity
response is sample-shrunk once and passed to the existing starter projection.

Pitch-mix and velocity response must not be counted again in offense after their
single matchup-response family contribution is constructed.

### 7.2 Offense

Each final batter row supplies OBP, walk/contact rates, SLG/ISO, XBH/HR rates,
speed, GDP/CS/runner-out rates, and actual pitch/velocity response opportunities
when available. The existing offense projector separates traffic from damage and
conversion.

Batting-cycle windows modify the corresponding team prior once through a bounded,
sample-aware recent-form term. Season, 30-day, seven-day, and three-day windows are
not stacked as four independent bonuses. Opponent-handed split and overall form
are compiled into one owned cycle feature to avoid double counting.

### 7.3 Bullpen

Bullpen compilation uses reliever-level role evidence and recent appearance
workload. A/B/C/D tier classification remains role-based, so a poor recent outing
does not demote a core arm by itself. Availability reflects dates, consecutive
use, pitches, rest, and role tier. Non-core workload has less team impact than
unavailability of a high-leverage A/B arm.

Free-form status strings may remain report metadata but are not numeric model
inputs.

### 7.4 Context

Park, weather, defense, and catcher modifiers use the existing context projector.
Missing context produces neutral multipliers, an uncertainty flag, and the
configured confidence cap. It never blocks the baseball projection by itself.

### 7.5 Markets

Betman supplies full-game and first-five totals. OddsPortal supplies moneyline
provenance and exact full-game `+1.5` or `-1.5` run-line thresholds. Other run-line
sizes are rejected.

Market thresholds are translated after simulation. Changing odds provenance or a
threshold must not change the baseball input hash, draw hash, or expected scores.

## 8. Data-Quality Policy

Hard blockers for a game:

- unresolved or conflicting game, team, starter, or player identity;
- fewer or more than nine final lineup slots, duplicate slots, or non-final phase;
- generated/captured source evidence at or after first pitch in prospective mode;
- missing required starter component profile;
- missing required hitter component profile for enough of the lineup that the
  configured coverage floor cannot be met;
- missing required bullpen role/workload profile;
- fitted schema, parameter, or artifact hash mismatch.

Soft degradation:

- individual Visual response unavailable with known missing opportunities;
- partial but adequate hitter coverage;
- optional batting cycle unavailable;
- context unavailable;
- one or more market products unavailable.

Soft degradation uses neutral shrinkage, raises uncertainty, and lowers confidence
through configured caps. It does not invent samples or copy another player's
response.

## 9. Execution Modes

### 9.1 Prospective

Prospective mode requires every official artifact to be generated and stored after
the shadow epoch starts and before first pitch. When matching V1 and V2 final
artifacts satisfy the epoch pins, the pipeline appends a shadow-enrollment row.

### 9.2 Replay

Replay mode reproduces a past frozen slate for diagnostics. It writes projections
with `prospective_eligible: false` and reason `retrospective_replay`. It never
writes to the prospective enrollment ledger, even if payload timestamps precede
first pitch.

The 2026-07-19 slate is the first replay fixture and cannot count toward promotion.

## 10. Outputs

Per game:

- `data/predictions/YYYY-MM-DD/<game_id>.json`
- `reports/model_v2/YYYY-MM-DD/<game_id>.md`

Per slate:

- `data/predictions/YYYY-MM-DD/slate.json`
- `reports/model_v2/YYYY-MM-DD-final.md`

The slate report includes:

- matchup, starter handedness, and top pitch mix;
- V2 first-five and full-game expected scores and intervals;
- V2 displayed-selection probabilities by product;
- V1 production judgment and V2 shadow judgment;
- agreement/disagreement markers;
- data-quality and unavailable-product reasons;
- final V1-owned priority order;
- an explicitly separate V2 diagnostic ordering.

## 11. Testing

Implementation follows test-driven development. Required coverage includes:

- source-manifest and hash validation;
- identity and final-lineup validation;
- fitted artifact consumption and mismatch rejection;
- starter, hitter, Visual sample, batting-cycle, and bullpen compilation;
- neutral missing-context behavior;
- deterministic baseball input and simulation hashes;
- market metadata and odds isolation;
- exact `+1.5` and `-1.5` support and rejection of other sizes;
- no opposite-team side/handicap priority conflict;
- displayed-selection probability labeling;
- one-game failure isolation within a slate;
- prospective timing and immutable-store gates;
- replay exclusion from shadow enrollment;
- one-command end-to-end slate output;
- 2026-07-19 replay reproducibility.

Focused tests run first. The complete repository `unittest` suite must pass before
completion. No success claim is made from the focused tests alone.

## 12. Acceptance Criteria

The system is complete when:

1. A valid final source manifest can produce V2 outputs for every eligible game
   with one command.
2. The fitted artifact materially participates in live input compilation and its
   hashes are present in every projection artifact.
3. V1 remains the sole production-priority authority.
4. V2 probabilities clearly name the selected outcome they measure.
5. Missing or invalid evidence produces explicit blocking/degradation reasons.
6. Odds and threshold changes leave baseball simulation outputs unchanged.
7. Prospective artifacts can enroll automatically and replay artifacts cannot.
8. The 2026-07-19 snapshot completes as replay evidence without entering the
   promotion sample.
9. Focused and full tests pass using the existing environment.

