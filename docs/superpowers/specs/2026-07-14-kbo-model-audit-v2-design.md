# KBO Model Audit and V2 Design

Date: 2026-07-14
Status: approved direction, implementation pending
Owner: analytical_app

## 1. Purpose

The current KBO analysis system frequently identifies a useful baseball signal but does not consistently predict the scoring source, timing, margin, or bullpen transition that determines the final game script. This design turns the current narrative rulebook into a reproducible evaluation and prediction pipeline without using betting odds as predictive evidence.

The work has two linked outcomes:

1. Backfill and grade the 73 completed games from 2026-06-19 through 2026-07-09 using immutable pregame evidence and a consistent game-script rubric.
2. Build a V2 hybrid model in which structured baseball features produce first-five and full-game score distributions, from which win/loss, fixed `±1.5` handicap, and U/O judgments are derived.

This is one pipeline: the audit data defines the training and validation contract that the V2 model must satisfy.

## 2. Problem Statement

The current production guidance lives in `analysis-model/main.md`. It contains useful domain knowledge but has four structural weaknesses:

- It is a narrative rulebook rather than an executable scoring model.
- Postgame fixes have accumulated as overlapping caps, vetoes, exceptions, and next-slate rules.
- Several correlated signals can be counted repeatedly, including pitch AVG and velocity AVG, nested batting-cycle windows, lineup-wide and top-six averages, and multiple forms of starter traffic data.
- Pregame predictions, input snapshots, and postgame actuals are not stored in one versioned schema, so exact backtesting and leakage prevention are difficult.

The July 9 cache also exposes a concrete calculation gap: each batter response `score` is exactly the mean of pitch AVG and velocity AVG. Stored power, GDP, speed, and sample information do not affect that score. Small-sample response extremes can therefore influence lineup averages even when the written model says they should be reduced.

## 3. Design Principles

1. Baseball evidence is scored once at its owning stage.
2. Odds, payout, popularity, and line movement never influence predictions.
3. Market lines identify the evaluated threshold only.
4. Every official evaluation uses an immutable pregame-final snapshot created before first pitch.
5. Unknown data increases uncertainty; it does not automatically improve either offense.
6. Traffic creation and run conversion remain separate quantities.
7. First-five and full-game predictions share inputs but use different pitcher and bullpen segments.
8. All market judgments come from one coherent score distribution.
9. A correct market result with the wrong scoring source is not a full game-script success.
10. One completed game can create a review tag but cannot change production weights.

## 4. Scope

### 4.1 Included

- Recover genuine pregame analyses from the local Codex session and existing caches.
- Backfill 73 completed games from 2026-06-19 through 2026-07-09.
- Exclude canceled, suspended without an official result, and already-started games from normal scoring.
- Exclude post-result analyses that ask the model to pretend the result is unknown.
- Define immutable pregame, postgame, and audit artifact schemas.
- Freeze and preserve the current V1 model for comparison.
- Separate the live V2 core from the detailed postgame taxonomy.
- Implement sample shrinkage, starter survival, offense traffic/damage, bullpen timing, and score simulation contracts.
- Produce walk-forward evaluation reports.

### 4.2 Not Included

- Bet sizing, bankroll management, expected-value betting, or profit optimization.
- Using market odds as a model feature.
- Automated wagering or account interaction.
- Treating the park-factor project as a blocker. V2 accepts a neutral park prior until a versioned factor is available.
- Training a high-complexity black-box model before the structured audit dataset exists.
- Rewriting or deleting the V1 evidence before V2 passes promotion criteria.

## 5. Audit Population

The official initial audit window is 2026-06-19 through 2026-07-09.

Inclusion requirements:

- The game reached an official final result.
- A genuine pregame analysis can be recovered from the session or an existing artifact.
- The analysis occurred before scheduled first pitch or before the game began.
- The lineup/data phase is recorded as `prelineup`, `confirmed`, or `final`.

Exclusion requirements:

- Canceled or no-game result.
- Analysis produced after the game began unless it had already been frozen before play.
- Counterfactual postgame analysis, even when phrased as "assume the result is unknown."
- Missing pregame evidence that cannot be reconstructed without later data.

The initial manifest contains exactly 73 completed-game candidates. The backfill command must fail visibly if the candidate manifest count differs from 73, because that signals an extraction or date-window error.

The number of scored games may be lower than 73 after pregame-evidence and postgame-evidence validation. Every candidate still receives a manifest entry and either:

- a complete `A`, `B`, or `C` audit record; or
- an `EXCLUDED` audit record with one or more reason codes.

Reports must show all three counts separately: candidate games, scored games, and excluded games.

## 6. Artifact Model

All artifacts use JSON, UTF-8, ISO-8601 timestamps with `+09:00`, stable team IDs, and stable player IDs.

### 6.1 Pregame Artifact

Path:

`data/pregame/YYYY-MM-DD/<game_id>.json`

Required fields:

```json
{
  "schema_version": "1.0",
  "model_version": "v1-legacy-or-v2.x",
  "game_id": "20260709HTLT02026",
  "scheduled_first_pitch": "2026-07-09T18:30:00+09:00",
  "generated_at": "2026-07-09T17:41:10+09:00",
  "phase": "final",
  "immutable": true,
  "teams": {},
  "starters": {},
  "lineups": {},
  "bullpen": {},
  "park_weather": {},
  "market_thresholds": {},
  "source_snapshots": [],
  "features": {},
  "prediction": {},
  "data_quality": {}
}
```

Rules:

- `generated_at` must be earlier than official first pitch for scored predictions.
- Market odds may be archived under source metadata for provenance but are not exposed to feature builders.
- The final artifact stores content hashes for every source snapshot.
- Once marked `immutable`, mutation is rejected. A correction creates a new artifact revision while preserving the original.

### 6.2 Postgame Artifact

Path:

`data/postgame/YYYY-MM-DD/<game_id>.json`

Required fields:

- Final and first-five score.
- Inning-by-inning score.
- Starter IP, batters faced, pitches, H, 2B, 3B, HR, BB, HBP, SO, and runs.
- Bullpen entry inning and each reliever's role, pitches, inherited runners, and runs.
- Team H, BB, HBP, XBH, HR, GDP, LOB, SB, CS, errors, and runs.
- BaseRuns estimate and RE24 estimate when play-by-play is available.
- Official status and exclusion reason when applicable.
- Source URLs or local source snapshot hashes.

### 6.3 Audit Artifact

Path:

`data/audits/YYYY-MM-DD/<game_id>.json`

Required fields:

```json
{
  "game_id": "20260709HTLT02026",
  "pregame_revision": "sha256:...",
  "postgame_revision": "sha256:...",
  "component_scores": {},
  "script_score": 0,
  "script_grade": "A|B|C|EXCLUDED",
  "primary_cause": "starter|offense|bullpen_defense|segment_translation|data_uncertainty|external_variance",
  "secondary_tags": [],
  "market_results": {},
  "evidence": []
}
```

## 7. Game-Script Grading

Market hit rate and script quality are recorded separately.

### 7.1 Components

| Component | Weight | What Is Graded |
|---|---:|---|
| Starter survival and collapse source | 25 | Expected IP, early exit, runs, and which starter was vulnerable |
| Scoring environment | 20 | First-five and full-game run range relative to prediction and line |
| Side and margin | 15 | Predicted winner, close-game/blowout shape, and separation |
| Traffic creation | 15 | Team baserunners, walks, hit volume, and pitch-count pressure |
| Run conversion | 15 | XBH/HR, BaseRuns/RE24, GDP, LOB, and runs per opportunity |
| Bullpen timing and effect | 10 | First exposure inning, role tier used, and late swing direction |

Each component receives `0`, `0.5`, or `1.0`, multiplied by its listed weight. Missing historical detail is marked `unscorable`; weights are renormalized only when at least four components and 70 total original weight points remain scorable. Otherwise the legacy game is `insufficient_evidence` and excluded from aggregate script percentages.

Component anchors:

| Component | `1.0` | `0.5` | `0` |
|---|---|---|---|
| Starter survival and collapse source | The named vulnerable/survival starter and timing are correct; numeric V2 IP error is at most 1.0 inning and runs-allowed error is at most 2 | General starter risk is correct but magnitude, hook timing, or one starter is wrong | The named collapse side is inverted, or a projected survivor exits before five with 4+ runs while the other starter survives |
| Scoring environment | Actual first-five and full-game totals fall inside predicted intervals, or both threshold directions are correct when legacy output has no interval | One segment direction is correct, or the full-game result misses the interval/line by at most one run | Both segment directions are wrong, or the full total misses the predicted direction by at least two runs |
| Side and margin | Winner and margin class are correct | Winner is correct but margin class is wrong, or the explicit underdog cover script is correct | Winner is wrong and the explicit cover/separation script is also wrong |
| Traffic creation | Both teams' high/neutral/low traffic classes and ordering match actual `H+BB+HBP` bands | One team or the ordering is correct | Both team traffic classes are materially inverted |
| Run conversion | The predicted primary damage label and both teams' scoreboard-conversion classes match | The primary damage label or at least one team class matches, or BaseRuns conversion supports the predicted class while scoreboard conversion does not | The primary damage label is inverted, neither team class matches, and BaseRuns conversion does not support the prediction |
| Bullpen timing and effect | Both teams' first-entry innings are within one inning and the decisive bullpen label/direction is correct | The entry-inning vector or decisive label/direction is correct, but not both | A bullpen predicted as decisive is not exposed, or the decisive bullpen label/direction is inverted |

Definitions used by those anchors:

- A V2 predicted run interval is the central 70% interval, from the 15th through 85th percentiles of the frozen simulation draws. Integer run outcomes use inclusive percentile endpoints. A legacy interval is scored only when the archived pregame text explicitly supplied a range; a point estimate is not expanded into an invented interval.
- Predicted winner is the team with win probability above 0.50; exactly 0.50 is `tie`. Predicted margin class is `separation` when the median absolute simulated margin is at least three runs and `close` otherwise. The observed margin class is `close` for a tie or a one-to-two-run final margin and `separation` for a margin of at least three runs. Legacy winner and margin classes are scored only when stated explicitly.
- Traffic is `H+BB+HBP` per team-game. `low`, `neutral`, and `high` use the below-33.33rd-percentile, 33.33rd-through-below-66.67th-percentile, and at-least-66.67th-percentile bands from the training-only KBO team-game distribution. Predicted classes use simulated expected traffic and observed classes use actual traffic. Cutpoints are stored in the fitted artifact and remain fixed for that model version.
- Scoreboard conversion is `R / max(H+BB+HBP, 1)`. Predicted conversion is simulated expected runs divided by simulated expected traffic. Both use training-only tertile cutpoints stored in the fitted artifact to assign `low`, `neutral`, or `high`.
- The predicted primary damage label is the team with at least 0.50 more expected runs; otherwise it is `balanced`. The observed label is the higher-scoring team; a tie is `balanced`. BaseRuns support is `BaseRuns / max(H+BB+HBP, 1)` mapped through the same frozen conversion tertiles. It may qualify an otherwise mismatched component for `0.5`, but never replaces the scoreboard class. RE24 is retained as explanatory evidence and a sequencing tag only; it does not change the component score.
- Each team's predicted first bullpen-entry inning is the smallest inning by which cumulative simulated starter-exit probability reaches 0.50; it is `none` if that probability never reaches 0.50 by the ninth. The observed inning is the earliest inning in which a non-starter throws an official pitch, or `none` for a complete game. Two `none` values match; otherwise an inning matches when its absolute difference is at most one.
- Bullpen effect uses the training-only league relief runs-per-inning baseline multiplied by projected or actual relief innings. An effect is `suppresses` when runs are at least 0.50 below that neutral value, `adds` when at least 0.50 above it, and `neutral` otherwise. The decisive bullpen is the team with the larger absolute deviation when the deviations differ by at least 0.50; otherwise the game label is `balanced`. Predicted values use simulated relief runs and innings, and observed values use actual relief runs and innings. The decisive label/direction matches only when both the team label and `suppresses|adds|neutral` class match.
- A legacy bullpen-timing claim is scorable only when it explicitly says `early` (innings 1-5), `normal` (6-7), `late` (8-9), or names an inning. A legacy effect claim is scorable only when it explicitly identifies the bullpen side and suppression/addition direction; no timing or effect is inferred from a generic bullpen-quality comment.
- `Starter-collapse inversion` means the predicted vulnerable starter records at least five innings with at most two runs while the opposing starter exits before five innings or allows at least four runs.
- `Primary scoring-source inversion` means the offense or pitching segment named as the main pregame scoring source is not the leading source, and the opposite team or segment contributes at least 60% of runs that determine the total or margin.
- `Timing inversion` means a predicted first-five event occurs only from the sixth inning onward, or a predicted late-bullpen event decides the first five through an early hook.
- A legacy analysis with no explicit claim for a component is `unscorable` for that component. The backfill must not infer a missing claim from the final pick alone.

### 7.2 Grades

- `A - 전개 일치`: score at least 75, correct primary scoring source, and no inversion of the predicted starter-collapse side.
- `B - 부분 일치`: score 45-74, or score at least 75 with a primary-source or timing inversion.
- `C - 전개 불일치`: score below 45, or the central starter/offense scenario is reversed and neither side nor scoring environment is supported by the actual game.
- `EXCLUDED`: cancellation, leakage, insufficient pregame evidence, or insufficient scorable postgame evidence.

A market result cannot by itself create an `A`. For example, an under that wins because the opposite offense was suppressed from the one predicted is at most `B` unless the rest of the scenario remains aligned.

### 7.3 Sequencing Variance

Traffic and conversion are compared through both actual runs and expected-run estimates:

- If traffic and BaseRuns/RE24 support the pregame over path but actual runs are low because of sequencing, GDP, or extreme LOB, record `traffic_model_supported` and `sequencing_conversion_loss`.
- This remains a conversion miss, but it does not lower the underlying traffic feature.
- Errors and unusual reliever events remain part of the actual script while also receiving `external_variance` secondary tags when they exceed configured historical thresholds.

This rule handles games such as a 28-baserunner, 3-run result without declaring either the entire analysis correct or the entire model wrong.

## 8. V1 Freeze and Rule Reorganization

Before V2 implementation:

1. Copy the current production rulebook into a versioned V1 snapshot with its Git commit and content hash.
2. Keep `analysis-model/main.md` unchanged during the initial audit.
3. Map the existing 74 miss classes to six primary causes and optional secondary tags.
4. Move next-slate calibration language out of live scoring. It remains historical review guidance only.
5. Do not delete old rules until the mapping report proves where each rule moved.

The six primary causes are:

- `starter`
- `offense`
- `bullpen_defense`
- `segment_translation`
- `data_uncertainty`
- `external_variance`

## 9. V2 Core Architecture

V2 uses five stages.

### 9.1 Stage 1: Data Quality and Uncertainty

Responsibilities:

- Lock game, team, starter, and hitter IDs.
- Record lineup phase and source freshness.
- Validate pitch-mix coverage and sample counts.
- Apply missing-data priors and confidence caps.
- Prevent post-first-pitch inputs from entering a pregame artifact.

Output:

- Validated feature inputs.
- Field-level provenance.
- Uncertainty flags and usable-sample counts.

### 9.2 Stage 2: Starter Projection

This is the highest-priority V2 improvement because starter survival or collapse was the primary or co-primary cause in 12 of the 13 manually identified full-script misses.

The starter model produces:

- Expected IP and batters faced.
- Probability of exiting before 4, 5, and 6 innings.
- Expected H, BB/HBP, HR, SO, and runs.
- Times-through-order degradation.
- Hit-heavy, walk-heavy, HR-heavy, mixed-collapse, command-suppression, and traffic-survivor probabilities.

Inputs include:

- Season and recent component rates with sample shrinkage.
- K-BB%, HR rate, hit rate, HBP, pitch count, and innings history.
- Pitch usage, velocity, whiff/CSW, movement or release shape when available.
- Opposing confirmed lineup contact and damage profiles.
- Rest, role certainty, and recent workload.

Opponent history is context only. It cannot outweigh current component form and lineup quality without a configured minimum sample.

### 9.3 Stage 3: Offense Traffic and Damage

This stage produces separate team rates for traffic and conversion.

Traffic features:

- Shrunk pitch-type and velocity response.
- Batter handedness and starter handedness.
- OBP, BB, contact, strikeout, speed, and expected plate-appearance position.

Damage features:

- SLG, ISO proxy, HR and XBH density.
- Adjacency of table-setters and damage hitters.
- GDP, CS, and runner-out drag.
- Lower-order extension.

Rules:

- Pitch AVG and velocity AVG form one correlated matchup family, not two independent votes.
- Lineup-wide and top-six views are reports from one expected-PA-weighted lineup estimate.
- Concentration is stored separately as dispersion and top-two share.
- Season and recent windows become one season baseline plus one shrunk recency residual.
- The 3-day view is descriptive only unless it contains the configured minimum opportunities.

### 9.4 Stage 4: Bullpen, Defense, Park, and Weather

Bullpen projection is inning-aware rather than a collection of usage warnings.

It produces:

- Probability each role tier appears by inning.
- Expected available relief quality for innings 5-9.
- Penalty for unavailable or limited Tier A/B relievers.
- Bridge quality after each starter-exit band.
- Blowout exposure to low-leverage relief.

Defense, catcher control, park, and weather modify run conversion and uncertainty. Missing park or weather data uses a neutral prior and cannot create a strong pick.

### 9.5 Stage 5: Score Distribution and Market Translation

The initial V2 statistical core uses explainable, regularized count models and Monte Carlo simulation rather than a high-complexity black box.

Required outputs:

- Team first-five and full-game run means.
- 10th, 25th, 50th, 75th, and 90th percentiles.
- Win probability.
- Probability of winning or losing by at least two runs.
- Probability over and under the secured full-game and first-five thresholds.
- Most likely primary scoring source and bullpen entry band.

All products derive from this one simulation. Opposite-side contradictions are therefore detected before priority ranking.

## 10. Statistical Treatment

### 10.1 Sample Shrinkage

Pitch and velocity response use empirical-Bayes shrinkage:

`adjusted_rate = (n * observed_rate + k * league_rate) / (n + k)`

Requirements:

- `n` is the actual opportunity count for the pitch type or velocity band, not season PA.
- `k` is selected using only dates before the evaluated game through walk-forward validation.
- Missing `n` means the response is not eligible for a strong matchup contribution.
- Pitcher short samples shrink toward role-specific league priors.

### 10.2 Recency

Nested season, 30-day, 14-day, 7-day, and 3-day windows are not independent features.

V2 stores:

- Season baseline.
- Exponentially weighted recent residual.
- Opportunity count.
- Trend uncertainty.

The initial EWMA half-life is 14 days. Alternative half-lives are selected only through walk-forward training data.

### 10.3 Simulation

The simulation separates:

- Starter first-through-lineup and later-times-through-lineup scoring.
- Bridge and late-relief scoring.
- Shared park/weather game environment.
- Team-specific traffic and conversion.

At least 10,000 deterministic-seed simulations are run per final snapshot. Re-running the same artifact and model version must reproduce identical probabilities.

## 11. Market Isolation

The feature pipeline receives only baseball inputs.

- Betman supplies full-game and first-five U/O thresholds.
- OddsPortal supplies full-game `±1.5` market shape and team mapping.
- Totocan is a fallback threshold source.
- Full-game handicap evaluation is always `±1.5`; `±2.5` is discarded before model evaluation.
- Odds and payout values are stored outside the feature payload.
- Changing only odds must produce byte-identical baseball projections and probabilities.
- Changing only a threshold may change market classification but cannot change team run projections or win probability.

## 12. Backfill Process

1. Extract all relevant user and assistant messages from the local session JSONL.
2. Identify the last genuine pregame-final analysis for each game.
3. Link it to local lineup, Visual Baseball, batting-cycle, and market snapshots when available.
4. Fetch or reconstruct postgame box-score and play-by-play data from stable endpoints.
5. Create pregame and postgame artifacts without rewriting source evidence.
6. Grade each game using the script rubric.
7. Run a second consistency pass that checks identical patterns receive identical grades.
8. Produce an audit report with grade counts, primary causes, market results, and unscorable fields.

Legacy predictions may lack numeric component values. The backfill stores the exact narrative claim and maps only explicit claims. It must not infer precision that was not present in the original analysis.

## 13. Evaluation and Promotion

### 13.0 Training and Fitting Contract

The 2026-06-19 through 2026-07-09 audit window is diagnostic evidence, not an unbiased V2 promotion holdout. This design was informed by those results, so V2 may use the window for regression fixtures and failure analysis but not to claim prospective improvement.

Initial fitting population:

- Completed KBO regular-season games from 2024 opening day through 2025 season end form the initial training population.
- Completed 2026 games before 2026-06-19 form the initial validation and recency-calibration population.
- The 73-game audit manifest is a locked diagnostic set. It may be scored but not used to tune weights, priors, thresholds, shrinkage strength, EWMA half-life, or promotion gates.
- Games after V2 implementation begins form the prospective shadow set.

Training units:

- Starter-appearance rows for expected IP, early-exit, traffic, strikeout, walk/HBP, HR, and run models.
- Team-game first-five and full-game segment rows for traffic and run-conversion models.
- Reliever-appearance and bullpen-segment rows for role availability, entry timing, and relief-run models.

Fitting rules:

- Regularized count or survival models are fitted only from records dated before the prediction date.
- Hyperparameters and empirical-Bayes `k` values use rolling date blocks inside the training population.
- A fitted artifact stores source date range, feature schema hash, parameters, random seed, and training-data hash.
- Walk-forward evaluation refits or advances the model using only data available through the prior date.
- Team, player, and season effects use partial pooling or regularization so new and short-sample players revert toward role-specific league priors.
- No market odds, payout, line movement, or result from the prediction date enters fitting.

### 13.1 Metrics

Primary metrics:

- Script `A/B/C` distribution.
- Full-script `C` rate.
- Starter IP MAE and starter runs MAE.
- Team runs MAE and total-runs MAE.
- Win-probability Brier score.
- U/O probability Brier score at the actual threshold.

Secondary metrics:

- Straight hit rate by product.
- First-five vs full-game transfer error.
- Correct-total/wrong-source rate.
- Calibration by predicted probability bucket.
- Error by lineup phase and data-quality tier.

Comparison contracts:

- Frozen V1 is compared only on metrics it actually emitted or can emit prospectively without changing its baseball logic: script grade, market direction, hit rate, and explicit score-projection MAE when present.
- V1 historical records are not assigned invented win probabilities, starter IP projections, or missing score ranges.
- During prospective shadow operation, frozen V1 and V2 both produce timestamped artifacts. V1 keeps its existing categorical logic; V2 adds numeric distributions.
- V2 numeric metrics are compared with a predeclared non-market baseline, not fabricated V1 numbers.
- The non-market runs baseline is the mean of each team's season-to-date runs scored per game and the opponent's season-to-date runs allowed per game, adjusted by the training-only league home-run environment.
- The non-market win baseline converts the two baseline team-run means to a win probability using the same fixed simulation family but no lineup, starter, bullpen, pitch-response, market, or recency features.

### 13.2 Validation

- A historical walk-forward fold is one KST calendar month. For each fold, fitting uses only completed games before 00:00 KST on the first day of that month; the entire month is validation. A month with fewer than 30 eligible games is joined to the next month before scoring.
- A prospective shadow block is 30 consecutive eligible final-lineup games, ordered by official KST first pitch and then `game_id`, beginning with the first eligible game after the V2 implementation commit. Blocks never overlap and a game appears in exactly one block.
- An eligible game has a timestamped final-lineup artifact created before first pitch, an official completed result, resolved identities, and no leakage exclusion.
- All tuning uses the historical walk-forward folds. Prospective shadow blocks are evaluation-only and cannot change fitted parameters or gates.
- No random train/test split may place a later game in training for an earlier prediction.
- V1 and V2 are evaluated on the same eligible games and thresholds.
- Postgame rule changes are tested on later dates only.

### 13.3 Promotion Gate

V2 remains shadow-only until it has at least 100 eligible prospective games and at least three completed 30-game shadow blocks. Games in an incomplete trailing block count toward the aggregate 100-game metrics but not block-stability checks.

Promotion requires all of the following:

- On the prospective shadow set, full-script `C` rate improves by at least 3 percentage points over simultaneously frozen V1.
- At least two of the first three completed shadow blocks have a lower `C` rate than V1, and no completed block is more than 5 percentage points worse than V1.
- Starter IP MAE and starter-runs MAE both beat a role-specific training-only baseline that predicts from season-to-date starter or role averages.
- Team-runs MAE and win-probability Brier score beat the predeclared non-market baseline.
- V2 explicit score-projection MAE is not worse than V1 explicit score-projection MAE on the subset where V1 supplied a numeric projection.
- No odds-isolation, leakage, snapshot, or identity-lock test fails.
- Leave-one-group-out sensitivity does not reverse the result. Groups are each team (remove every game involving it), each park, and each KST Monday-through-Sunday week with at least five eligible games. After removing each group, at least 60 games must remain; otherwise promotion is deferred. On every remaining subset, V2's `C` rate must stay at least 1 percentage point below V1, and the V2-minus-comparator deltas for starter IP MAE, starter-runs MAE, team-runs MAE, and win-probability Brier score must each remain at most zero. The comparison source for each metric is the same one declared above: V1 for script grade and the predeclared baseline for numeric metrics.

## 14. Error Handling

- Missing confirmed lineup: create `prelineup` output only; do not call it final or include it in final-lineup promotion metrics.
- Starter identity conflict: stop matchup scoring and record `starter_identity_conflict`.
- Same-name player conflict: require game-specific player ID resolution.
- Missing pitch opportunity counts: shrink to neutral and cap matchup confidence.
- Missing market threshold: produce baseball projections but omit market grading.
- Source disagreement: preserve both snapshots, apply documented source priority, and record the discrepancy.
- Post-first-pitch generation: reject official pregame-final status.
- Cancellation or no-game: store the artifact and grade `EXCLUDED`.
- Incomplete postgame data: mark affected components `unscorable`; never substitute narrative guesses.

## 15. Proposed Repository Structure

```text
analysis-model/
  versions/
    v1-frozen.md
  v2/
    core.md
    review-taxonomy.md
    feature-contract.md
analysis_tools/
  model_v2/
    schemas.py
    snapshots.py
    legacy_extract.py
    postgame.py
    audit.py
    features.py
    starter.py
    offense.py
    bullpen.py
    simulation.py
    evaluate.py
config/
  model_v2.yaml
data/
  pregame/
  postgame/
  audits/
reports/
  model_v2/
tests/
  model_v2/
```

Generated data directories may use compressed JSONL if repository size becomes excessive. Raw authenticated session data and browser credentials must never be committed.

## 16. Testing Strategy

Required automated tests:

- Schema validation for all three artifact types.
- Snapshot immutability and revision behavior.
- Pregame timestamp before first pitch.
- Cancellation and leakage exclusion.
- Stable player and starter ID resolution.
- Actual pitch-opportunity sample shrinkage.
- No raw small-sample extreme can drive a final lineup score without shrinkage.
- Correlated feature families are emitted once.
- Odds perturbation leaves baseball projections unchanged.
- Threshold perturbation changes only market evaluation.
- First-five output excludes late bullpen evidence.
- Same seed and artifact reproduce identical simulation output.
- Backfill count and excluded-game reason report.
- Walk-forward split contains no future data.
- Legacy manual grading consistency fixtures.

## 17. Deliverables

1. Frozen V1 snapshot and rule-mapping report.
2. A 73-game candidate manifest, with complete pregame/postgame/audit records for every scorable game and explicit `EXCLUDED` records for the remainder.
3. Human-readable audit report listing all `A`, `B`, `C`, and excluded games.
4. Primary-cause frequency report and detailed secondary tags.
5. Executable V2 feature and simulation pipeline.
6. V1 vs V2 walk-forward evaluation report.
7. Shadow-run daily output compatible with the existing Korean analysis template.

## 18. Acceptance Criteria

- The official audit population is reproducible from one command.
- The candidate manifest contains exactly 73 games; reports separately state scored and excluded counts.
- Every included game points to immutable pregame evidence and official postgame evidence.
- Counterfactual postgame analyses are absent from official scores.
- Script grade and market result are stored separately.
- Small-sample pitch response uses actual pitch opportunities and shrinkage.
- Starter expected innings and early-exit probability are explicit outputs.
- Full-game and first-five products derive from one coherent simulation.
- Odds cannot change baseball projections.
- The current V1 model remains recoverable and unchanged until V2 promotion.
- No new live rule is added from a single-game result.

## 19. Implementation Sequence

1. Freeze V1 and define schemas.
2. Build session extractor and 73-game backfill manifest.
3. Build postgame ingestion and BaseRuns/RE24 calculation.
4. Implement script grader and publish the formal audit.
5. Consolidate rule taxonomy without changing V1 behavior.
6. Implement V2 starter, offense, bullpen, and simulation stages.
7. Run V2 in shadow mode and collect at least 100 final-lineup games.
8. Evaluate promotion criteria and decide whether to replace V1.

The next implementation plan must decompose these steps into independently verifiable tasks and must complete the audit foundation before fitting or tuning V2.
