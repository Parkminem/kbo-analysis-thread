# V2 Repeated Error Calibration Design

Date: 2026-09-08
Status: approved in conversation, pending implementation plan

## Goal

Correct three repeated-error families that remain after the existing V2 SHADOW
guardrails:

- systematic first-five total overprojection;
- starter-to-bullpen handoff cluster risk;
- pitch and velocity response that creates traffic without enough run conversion.

The change must extend current ownership boundaries. It must not create a second
offense model, bullpen model, market translator, or priority system. V1 remains
the production authority, and every new behavior remains V2 SHADOW until the
existing promotion policy is satisfied and the user explicitly approves
promotion.

## Evidence Boundary

The repository contains 27 postgame audit summaries from 2026-07-19 through
2026-09-08. Explicit repeated-error tags, which begin consistently in the
August audits, contain:

| Candidate | Tagged audits | Disposition |
| --- | ---: | --- |
| `first_five_total_direction_instability` | 10 | implement |
| `visual_response_conversion_gate` | 10 | implement |
| `starter_to_bullpen_transition_cluster_risk` | 4 | implement |
| `short_window_batting_cold_overweight` | 6 | V1 reporting rule only |
| `starter_survival_inversion_gate` | 13 | monitor existing guard |
| `late_bullpen_defense_separation_underestimated` | 8 | monitor existing guard |

The tagged audit count is diagnostic evidence, not an independent-game sample
size. Promotion decisions continue to use frozen game-level enrollment data.

Across the 19 games audited on 2026-09-01, 2026-09-02, 2026-09-03, and
2026-09-08, V2 selected the first-five over in all 19 games and was correct in
5, or 26.3 percent. Its average projected first-five total was 6.43 while the
actual average was 4.89, a signed error of positive 1.54 runs. Projected
first-five scoring represented 70.9 percent of the projected full-game total;
the actual share was 59.2 percent. This is sufficient to quarantine the product
from priority selection and to design a calibration fix. It is not a fitting
sample.

The current live compiler derives offense `first_five_runs` by multiplying the
full-lineup expected runs by `5 / 9`. Simulation then applies traffic, damage,
starter pressure, collapse, uncertainty, and early bridge exposure. The design
therefore treats the problem as segment calibration and possible repeated
application of full-game evidence, not as a reason to add a blanket under bias.

## Existing Guards That Must Not Be Duplicated

The 2026-08-18 guardrail design already owns:

- starter survival uncertainty priority blocking;
- late bullpen low-leverage tail variance and weak-under blocking;
- suppression of an isolated three-day batting cold signal.

This design does not change those formulas or thresholds. In particular:

- starter survival remains a priority gate and is not added to expected runs a
  second time;
- late bullpen tail risk remains late-only and is not reused as handoff risk;
- three-day cold remains descriptive when unsupported and receives no second
  V2 weight.

## Considered Approaches

### 1. Targeted calibration and ownership-preserving extensions (selected)

Fit a first-five segment calibration from historical inning scores, extend the
existing bullpen bridge segment with explicit handoff evidence, and refine the
existing run-conversion gate. This is explainable, reversible, and compatible
with frozen pregame replay.

### 2. Add directional guardrails only

A rule that favors first-five unders or blocks high totals would reduce the
observed error quickly, but it would encode the recent result direction rather
than correct the simulation. It also would not repair score distributions or
handoff clustering.

### 3. Refit the entire scoring model

A broad refit could absorb the errors, but it would obscure which component
improved and would risk damaging the relatively stable full-game total. The
evidence supports narrower changes.

## Design Overview

The work is divided into four independently testable units:

1. a direction-aware first-five diagnostic monitor and temporary priority
   quarantine;
2. a fitted first-five segment calibration;
3. an extension of the existing bullpen bridge projection for handoff clusters;
4. an extension of the existing run-conversion priority gate.

The diagnostic monitor lands first. It establishes the baseline and prevents an
uncalibrated product from appearing in the integrated priority list. The three
modeling changes are then measured independently and together against the same
frozen replay set.

## First-Five Diagnostic And Priority Quarantine

The current V1-first-five-under-only monitor is replaced by a direction-aware
monitor. It reports V1 and V2 separately and groups each model by over, under,
and all selected directions.

Its authoritative input is a sequence of exact
`first-five-monitor-row.v1` objects:

```json
{
  "schema_version": "first-five-monitor-row.v1",
  "game_id": "20260908-AWAY-HOME",
  "game_date": "2026-09-08",
  "model": "v2",
  "pregame_artifact_sha256": "sha256:...",
  "market_line": null,
  "over_probability": null,
  "under_probability": null,
  "push_probability": null,
  "selected_direction": null,
  "predicted_first_five_total": 5.1,
  "predicted_full_game_total": 8.9,
  "actual_first_five_total": 4,
  "actual_full_game_total": 8,
  "official_result_sha256": "sha256:..."
}
```

`model` is `v1` or `v2`. Market line and all three probability fields are either
finite numeric values together or all `null`. `selected_direction` is `over`,
`under`, or `null`; it must be null when the line is missing or when over and
under probabilities are exactly equal.

Rows are built from the immutable artifact named by each final pregame snapshot
under `data/pregame/YYYY-MM-DD/final/` and the official result manifest under
`data/postgame/YYYY-MM-DD/`. The row stores both source hashes. The join key is
`game_id`; date, ordered teams, and scheduled first pitch must also agree. When
present, the three probabilities must be finite, bounded, and sum to one within
the public probability tolerance. The selected direction is the larger of over
and under; an exact tie has no selection and is excluded from directional
metrics.
Predicted and actual score metrics do not require a market line. Market hit rate
and Brier score require a line and exclude pushes. A push is an exact equality
between the official first-five score and market line.

First-five to full-game share is calculated only when the corresponding
full-game total is strictly positive. Zero-denominator rows are counted in
`excluded_share_rows`. Missing official innings, nonfinite projections,
identity mismatches, and post-first-pitch artifacts are rejected and counted by
reason. They are not converted into losses or zeroes.

For every group it reports:

- sample size and direction share;
- hit rate;
- mean predicted total and mean actual total;
- signed error and mean absolute error;
- predicted and actual first-five to full-game scoring share;
- Brier score when a market probability is available.

For Brier score, the selected binary event is over for an over selection and
under for an under selection; its probability is the matching pregame
probability and its outcome is one for a win and zero for a loss. Pushes have no
binary outcome and are excluded. Every metric reports its own denominator.

No direction is presumed correct. The historical monitor field may remain as a
deprecated compatibility projection for existing readers, but it cannot be the
authoritative decision input.

Until the calibrated implementation passes replay acceptance, first-five total
products remain visible in product tables with probabilities and reasons, but
are ineligible for the integrated priority list. The translator uses one new
reason:

`first_five_total_calibration_pending`

The Korean report label is:

`5이닝 득점 교정 검증 중이라 통합 우선순위 제외`

The quarantine does not alter the displayed direction, probability, projected
score, or any other market.

## Fitted First-Five Segment Calibration

### Ownership

The offense component continues to own lineup traffic, damage, conversion, and
pitch-response evidence. The simulation continues to own the joint first-five
and full-game score path. A new fitted calibration artifact owns only the
translation from full-game offense expectation to the neutral first-five
segment baseline.

### Training boundary

The calibrator is fitted from inning-level scores in the existing initial
training interval, 2024-03-01 through 2025-12-31. Structure selection,
coefficient fitting, shrinkage selection, optional split retention, and
activation-threshold selection for all three candidate models use only
forward-chaining temporal folds inside this interval. The existing initial
validation interval, 2026-03-01 through 2026-06-18, is a single untouched
acceptance holdout. All later pregame snapshots are replay-only evidence and
cannot change a structure, coefficient, bound, threshold, or eligibility rule.
Missing or incomplete inning lines are excluded rather than imputed from final
scores.

The exact `first-five-calibration.v1` payload is:

```json
{
  "schema_version": "first-five-calibration.v1",
  "created_at": "2026-09-08T00:00:00+09:00",
  "training_start": "2024-03-01",
  "training_end": "2025-12-31",
  "source_sha256": ["sha256:..."],
  "eligible_games": 0,
  "global_first_five_share": 0.0,
  "bootstrap_standard_error": 0.0,
  "calibration_confidence": 0.0,
  "minimum_calibration_confidence": 0.0,
  "park_adjustments": {},
  "starter_entry_band_adjustments": {},
  "shrinkage_strength": 0.0,
  "share_min": 0.0,
  "share_max": 1.0,
  "implementation_revision": "git-sha",
  "sha256": "sha256:..."
}
```

Dates and timestamp are ISO 8601 values, counts are nonnegative integers,
shares and confidence values are probabilities, standard error and shrinkage
are finite nonnegative numbers, and adjustment maps have stable string keys and
finite values. `share_min` cannot exceed `global_first_five_share` or
`share_max`. Source hashes are sorted and nonempty. The checksum covers the
canonical payload excluding its own `sha256` field. Unknown or missing keys are
invalid.

Optional splits are retained only when their training-fold sample, forward-fold
gain, and coefficient-sign stability meet predeclared thresholds. Otherwise the
global shrunk share is used. Initial validation never selects a split.

### Runtime contract

The offense compiler emits the unmodified full-lineup expected-runs evidence.
The calibration component emits a bounded neutral first-five share, its
bootstrap standard error, and a fitted confidence value on `[0, 1]`. The
standard error is diagnostic-only and is not added to simulation variance.
Confidence controls artifact validity: a value below the fitted training-only
minimum leaves the lifecycle `legacy_uncalibrated`. This avoids duplicating the
existing offense, starter, and context uncertainty terms. Simulation constructs
the first-five offense baseline once:

`first_five_offense_base = full_lineup_expected_runs * calibrated_share`

The current model does not derive late offense from
`full_lineup_expected_runs`; late scoring begins with the opposing bullpen
projection. This change does not introduce a complementary late-offense base
or attempt to conserve `full_lineup_expected_runs` across segments. Instead,
it replaces only the legacy `5 / 9` first-five scale and leaves the late-rate
equation unchanged.

For each team and draw, the expected first-five rate before mean-preserving
randomization is exactly:

```text
offense_rate = first_five_offense_base
offense_rate *= context_traffic_multiplier
offense_rate *= context_damage_multiplier
offense_rate *= starter_duration_pressure
offense_rate *= pitcher_only_traffic_ratio
offense_rate *= pitcher_only_damage_ratio

bridge_rate = existing_bridge_runs * early_exit_exposure
first_five_poisson_rate = randomized(offense_rate) + randomized(bridge_rate)
```

`full_lineup_expected_runs` already owns lineup traffic, damage, conversion,
and pitch-response effects. Those inputs are not multiplied into
`first_five_offense_base` again. Context multipliers apply once in first-five
and once in the existing late equation because they describe different inning
segments. `pitcher_only_traffic_ratio` and `pitcher_only_damage_ratio` are the
starter's shrunk season-to-date posterior rates divided by the matching league
starter prior. They are computed without opponent lineup, batting-cycle, or
Visual Baseball inputs and are bounded by training-only fitted limits. The
opponent-conditioned starter projection remains available to collapse and
reporting logic, but its traffic and damage values cannot enter the calibrated
first-five mean. The collapse multiplier must remain mean-preserving, so its
opponent interaction changes distribution shape rather than applying offense
mean a second time. Existing bridge mean and uncertainty apply only to
`bridge_rate`. Existing late bullpen mean, late exposure, offense pressure, and
late-tail sigma apply only to the unchanged late equation.

The joint-score invariant remains:

`full_game_score = first_five_score + late_score`

No independently sampled full-game score may replace this relationship.

Random streams become component-scoped while the public baseball-input hash
continues to cover the complete input:

- starter-duration material excludes all bullpen late-only and handoff fields;
- first-five material includes first-five calibration and handoff fields but
  excludes late-only bullpen fields;
- late material excludes first-five calibration and handoff fields but includes
  late bullpen fields;
- a dedicated handoff stream is derived from the first-five material.

Adding or changing a first-five-only field must therefore leave every late draw
byte-equivalent under a fixed seed.

### Missing artifact behavior

A missing, stale, or checksum-invalid calibration artifact activates an
explicit legacy diagnostic path. The simulator uses `5 / 9` internally so the
joint full-game draw remains reproducible, but the artifact records:

```json
{
  "first_five_calibration": {
    "schema_version": "first-five-calibration-runtime.v1",
    "status": "legacy_uncalibrated",
    "artifact_sha256": null,
    "effective_share": 0.5555555555555556,
    "source_quality_reason": "first_five_calibration_artifact_unavailable"
  }
}
```

The first-five total product is emitted with `status: diagnostic_only`, no
public probability, and the same source-quality reason under
`market_evaluation.products.first_five_total`. The internal probability remains
available only under `diagnostics.legacy_first_five_total` for paired baseline
replay. Full-game products may remain available because they preserve the
already-certified legacy joint path. The integrated priority quarantine remains
active. A partial or malformed artifact never silently falls back.

## Starter-To-Bullpen Handoff Cluster Risk

### Ownership boundary

The existing bullpen bridge segment is extended. No new bullpen layer is
created. The signal describes the first relief handoff, not innings seven
through nine, so existing `late_tail_risk` remains unchanged.

### Evidence

The current bridge projection remains the offset and continues to own team
penalty, aggregate bridge quality, aggregate availability, workload, and its
existing uncertainty. The new model is fitted only to the remaining handoff
residual. A feature already consumed by the offset may be used only in an
explicit interaction with a handoff-specific field; it cannot enter as another
main effect.

Source records use `bullpen-handoff-source.v1`. Every timestamp must be earlier
than the scheduled first pitch. Season-to-date role and quality values end at
the previous completed game. Workload uses the previous three calendar days.
Inherited-runner form uses the previous 30 calendar days and a season-to-date
prior. The normalized reliever fields are:

```json
{
  "player_id": "string",
  "role": "canonical bullpen role",
  "tier": "A",
  "component_quality": 0.6,
  "availability_probability": 0.8,
  "average_entry_inning": 6.2,
  "recent_appearances": [
    {
      "days_ago": 1,
      "pitches": 18,
      "entered_with_runners": 2,
      "inherited_runners_scored": 1
    }
  ],
  "season_inherited_runners": 14,
  "season_inherited_runners_scored": 4,
  "inherited_runner_fields_observed": true
}
```

Counts are nonnegative integers and scored runners cannot exceed inherited
runners within either scope. Missing inherited-runner fields remain `null` with
`inherited_runner_fields_observed: false`; ingestion must not normalize them to
zero. Existing historical bullpen inputs without these fields remain valid for
the base projection and produce prior-only handoff evidence.

At runtime, the discrete `projected_handoff_inning` follows the existing inning
convention:

```text
completed_innings = floor(expected_starter_outs / 3)
projected_handoff_inning = clamp(completed_innings + 1, 1, 9)
outs_recorded_in_handoff_inning = expected_starter_outs - 3 * completed_innings
expected_outs_remaining = 3 - outs_recorded_in_handoff_inning
```

`expected_outs_remaining` is on `(0, 3]`; exactly 15 expected outs therefore
means inning six with three outs remaining. The tier appearance mixture uses
the discrete projected inning, clamped to its existing supported keys five
through nine. Earlier innings use the inning-five mixture plus an explicit
early-entry flag rather than an invented tier row.

Candidate arms require a modeled availability probability greater than zero.
They are ranked deterministically by:

1. descending tier appearance probability for the projected handoff inning;
2. ascending absolute distance between average entry inning and projected
   handoff inning;
3. descending availability probability times component quality;
4. ascending stable player ID.

The first two candidates form the handoff pair. The replacement-quality drop is
the first candidate's availability-weighted component quality minus the
second's, floored at zero. If fewer than two candidates exist, missing positions
use the training league prior and lower confidence. Starter exit timing,
candidate availability, and workload remain visible as evidence but enter the
new fitted mapping only through interactions with expected outs remaining,
inherited-runner pressure, or replacement-quality drop.

### Output contract

Training first computes the existing bridge expected mean and uncertainty for
every row. The official bridge label starts with the first relief pitch after
the starting pitcher leaves and ends at the earlier of the third defensive out
recorded by relief pitchers or the 15th team defensive out. All runs that cross
home during this interval are attributed to the bridge segment by scoring time,
including inherited runners, regardless of the pitcher to whom the official
earned run is charged. If the starter records at least 15 outs, the row has no
first-five bridge label and is excluded from handoff fitting.

The fit target in runs is:

`observed_runs_scored_in_bridge_interval - existing_bridge_expected_runs_for_the_same_out_exposure`

The baseline exposure uses the current `(15 - starter_outs) / 6` rule and its
current bounds. Structure selection and fitting use training-only temporal
folds; initial validation and later replay never determine the numeric mapping.

The bullpen simulation input adds one bridge-owned object:

```json
{
  "handoff_cluster": {
    "residual_mean_delta_runs": 0.0,
    "residual_sigma_delta": 0.0,
    "residual_upper_tail_probability": 0.0,
    "residual_cluster_increment_runs": 0.0,
    "confidence": 0.0,
    "evidence": {
      "projected_handoff_inning": 5,
      "expected_outs_remaining": 2.0,
      "eligible_bridge_relief_count": 0,
      "replacement_quality_drop": 0.0,
      "inherited_runner_sample": 0,
      "inherited_runner_fields_observed": false,
      "base_bridge_mean_runs": 0.0,
      "base_bridge_uncertainty": 0.0
    }
  }
}
```

`residual_mean_delta_runs` is a finite run offset bounded by fitted training
quantiles and configuration. `residual_sigma_delta` is a finite nonnegative
addition to the existing bridge lognormal sigma. The residual upper-tail value
is a probability on `[0, 1]`. `residual_cluster_increment_runs` is a finite
nonnegative conditional run increment bounded by the fitted artifact and YAML
safety cap. `confidence` is on `[0, 1]`. Training centers and shrinks all
residual terms against the unchanged base bridge projection. `late_runs`,
`late_tail_risk`, and `late_tail_sigma` do not consume these fields.

For a simulated starter duration below 15 outs, handoff values enter the current
bridge path in this exact order:

```text
handoff_exposure = clamp((15 - simulated_starter_outs) / 6, 0, 1.5)
bridge_mean = max(
    0,
    (existing_bridge_runs + residual_mean_delta_runs) * handoff_exposure,
)
bridge_sigma = existing_bridge_sigma
bridge_sigma += residual_sigma_delta * handoff_exposure

cluster_probability = residual_upper_tail_probability
cluster_probability *= min(1, handoff_exposure)
cluster_increment = residual_cluster_increment_runs * handoff_exposure

noncluster_mean = bridge_mean - cluster_probability * cluster_increment
```

The compiled contract is invalid unless `noncluster_mean` is nonnegative.
Neither runtime clamping nor probability renormalization may hide a fitted
contract that violates this centering constraint. The dedicated bridge stream
draws a mean-preserving lognormal value with mean `noncluster_mean` and
`bridge_sigma`. The dedicated handoff stream independently adds
`cluster_increment` with `cluster_probability`. Their expected sum is therefore
exactly `bridge_mean`. The resulting nonnegative value is added once to the
randomized offense rate and passed once as the first-five Poisson rate. At 15 or
more simulated starter outs, handoff exposure and every residual contribution
are exactly zero and the existing bridge path is unchanged.

The handoff signal may change first-five outcomes only when the simulated
starter exits before 15 outs. It may affect full-game outcomes through the joint
score identity, but it cannot be applied again in the late segment.

Simulation uses a dedicated handoff random stream. Handoff fields are removed
from late random material before hashing. Under a fixed seed, adding a neutral
handoff object or changing only handoff evidence must leave every late draw
byte-equivalent.

## Run-Conversion Gate Refinement

### Ownership boundary

The existing `run_conversion_gate` remains the only market-facing conversion
gate. The offense mean is not modified by the gate. The gate decides whether a
pitch-response-supported selection has enough evidence for priority placement.

### Evidence contract

The gate retains current traffic, damage, and conversion lifts and adds:

- top-six extra-base-hit density;
- top-six adjacency and lineup break count;
- supported ground-ball and double-play exposure;
- runner-advancement evidence when source-backed;
- effective plate appearances and coverage for every component.

The numeric `conversion_support_score`, response-activation threshold, and
support threshold are selected and fitted only with forward temporal folds in
the initial training interval. They are frozen before initial validation. They
are not assembled from manually chosen postgame weights. Every component
exposes its value, sample, prior, observed flag, and modeled eligibility.
Missing components lower confidence and do not become favorable zeroes.

The outer market context has exact keys `schema_version`, `status`, `reason`,
`home`, `away`, and `aggregation_policy`. Its schema version is
`run-conversion-gate.v2`; `status` is `available` or `artifact_unavailable`, and
`reason` is null when available or
`run_conversion_support_artifact_unavailable` otherwise. `home` and `away` each
use the exact `run-conversion-gate-side.v2` shape below.
`aggregation_policy` has exact keys and values:

```json
{
  "full_game_side": "selected_team",
  "full_game_handicap": "displayed_selected_team",
  "first_five_handicap": "displayed_selected_team",
  "full_game_total_over": "any_active_team_supported",
  "first_five_total_over": "any_active_team_supported",
  "total_under": "not_applicable"
}
```

```json
{
  "response_active": true,
  "supported": false,
  "conversion_support_score": 0.0,
  "confidence": 0.0,
  "activation_threshold": 0.0,
  "support_threshold": 0.0,
  "minimum_confidence": 0.0,
  "components": {
    "traffic_lift": {
      "value": 0.0,
      "opportunities": 0,
      "prior": 0.0,
      "observed": false,
      "eligible": false
    },
    "damage_lift": {
      "value": 0.0,
      "opportunities": 0,
      "prior": 0.0,
      "observed": false,
      "eligible": false
    },
    "conversion_lift": {
      "value": 0.0,
      "opportunities": 0,
      "prior": 0.0,
      "observed": false,
      "eligible": false
    },
    "top_six_extra_base_hit_density": {
      "value": 0.0,
      "opportunities": 0,
      "prior": 0.0,
      "observed": false,
      "eligible": false
    },
    "top_six_adjacency": {
      "connected_pairs": 0,
      "lineup_break_count": 0,
      "opportunities": 0,
      "prior": 0.0,
      "observed": false,
      "eligible": false
    },
    "ground_ball_double_play_exposure": {
      "value": 0.0,
      "opportunities": 0,
      "prior": 0.0,
      "observed": false,
      "eligible": false
    },
    "runner_advancement": {
      "value": 0.0,
      "opportunities": 0,
      "prior": 0.0,
      "observed": false,
      "eligible": false
    }
  },
  "coverage": {
    "visual_players": 0,
    "lineup_size": 9,
    "effective_plate_appearances": 0
  }
}
```

`response_active` is true when at least one eligible Visual Baseball traffic,
damage, or conversion lift is greater than or equal to the fitted activation
threshold and Visual coverage meets the existing minimum-hitter requirement.
`minimum_confidence` copies the fitted artifact's frozen minimum into each
available side so strict readers can verify the support claim. `supported` is
true only when the response is active, the fitted support score meets the
frozen support threshold, and confidence meets `minimum_confidence`. An
inactive response is not a failed response.

In outer status `artifact_unavailable`, each side retains raw component and
coverage evidence, but `conversion_support_score`, `activation_threshold`, and
`support_threshold` are `null`, `minimum_confidence` is `null`, `supported` is
false, and confidence is zero. The numeric example above represents only status
`available`.

Product aggregation is keyed to the existing market product names:

- `full_game_side` uses the independently selected team's gate;
- `full_game_handicap` uses the displayed selected team's gate;
- `first_five_handicap` uses the displayed selected team's gate and is gated;
- `full_game_total` and `first_five_total` are gated only when their selected
  direction is over, at least one team is response-active, and every
  response-active team is unsupported;
- selected unders are never justified or blocked by a positive-response gate;
- an inactive selected team, or two inactive teams for an over, produces no
  conversion block.

There is no separate `first_five_side` product in the current translator; its
zero-line side semantics are owned by `first_five_handicap`.

Failure blocks priority eligibility for the independently selected product. It
does not reverse the raw side or total direction and does not subtract runs
from the simulation. The market context accepts the historical unversioned
boolean side shape and normalizes it read-only as `run-conversion-gate.v1`. It
also accepts the exact versioned v2 outer and side shapes above. New writers
emit only v2.

## V1 Short-Window Reporting Rule

No new V2 feature or weight is added. In V1 reports, a three-day or seven-day
batting-cycle decline may adjust confidence but cannot independently reverse a
side or total direction unless both of the following are true:

- the 30-day window and opponent-hand split confirm the same direction;
- each confirming window meets its configured plate-appearance requirement.

The report records the window samples and whether the short-window signal was
suppressed. This is an authoring and auditability rule, not a projection layer.

## Configuration And Frozen Artifacts

New settings stay within existing sections. Their exact configuration contract
is:

```yaml
live:
  first_five_calibration_artifact: string
  bullpen_handoff_residual_artifact: string
  run_conversion_support_artifact: string
  calibration_artifact_max_age_days: nonnegative integer
  handoff_residual_mean_min: finite number
  handoff_residual_mean_max: finite number
  handoff_residual_sigma_max: nonnegative finite number
  handoff_upper_tail_probability_max: probability
  handoff_cluster_increment_runs_max: nonnegative finite number
```

Minimum bounds cannot exceed maximum bounds. Artifact age is measured from the
artifact's `created_at` timestamp to scheduled first pitch; a negative age or
an age above the configured maximum is invalid. Fitted artifacts may impose
narrower bounds than YAML, never wider ones.

There is no configuration switch for first-five quarantine. New v2 artifacts
always require the lifecycle manifests below. Consequently a YAML edit cannot
disable or clear quarantine.

The run-conversion artifact is the sole authority for its fitted activation,
support, and minimum-confidence thresholds. YAML contains no duplicate
conversion threshold. When that artifact is missing, malformed, or
hash-mismatched, compilation still emits the complete v2 gate contract with
`status: artifact_unavailable`. Each side's `response_active` uses the legacy
observable condition of sufficient Visual coverage and at least one positive
traffic, damage, or conversion lift; `supported` is false and confidence is
zero. The ordinary product-aggregation rules then priority-block every active
response-supported claim with reason
`run_conversion_support_artifact_unavailable`. Inactive products remain
unaffected because they make no positive response claim. This is fail-closed
for the affected claim and never silently disables the guard.

The confirmed and standalone reports render that reason as
`득점 전환 교정 근거가 없어 우선순위 제외`.

Fitted values are stored in versioned artifacts, not copied into YAML from the
recent audit outcomes. Every final pregame V2 artifact preserves the effective
first-five calibration, handoff evidence, conversion-gate evidence, config
hash, and source checksums.

New fitted contracts use:

- `first-five-calibration.v1`;
- `bullpen-handoff-residual.v1`;
- `run-conversion-support.v1`.

New live writers emit `v2-live-game.v2` and `v2-live-slate.v2`. Readers accept
v1 and v2 top-level artifacts. A v1 artifact is replayed with its historical
behavior and is never silently upgraded. A v2 artifact requires all declared
v2 nested contracts. An explicitly unavailable conversion artifact uses the
complete `artifact_unavailable` contract above; absence of that contract is
invalid. All other unknown, missing, nonfinite, future-dated, or
checksum-invalid calibration evidence is rejected. Comparison and postgame
readers normalize both versions into a common read-only view while retaining
the original schema version.

The first-five calibration lifecycle is exact:

1. `legacy_uncalibrated`: artifact absent or invalid; diagnostic internal
   fallback and priority quarantine are mandatory;
2. `replay_accepted`: a machine-readable acceptance manifest names the fitted
   artifact hash, config hash, paired baseline hash, cohort hash, and passing
   metrics, plus the compiler commit, simulator commit, model revision, and
   acceptance-evaluator schema version;
3. `shadow_monitoring`: explicit user approval records the acceptance manifest
   hash and clears only the first-five product quarantine in V2 SHADOW;
4. `promotion_eligible`: the separate 100-game promotion policy has passed.

YAML alone cannot advance lifecycle state. The live compiler verifies the
acceptance or approval manifest appropriate to the requested state. A stale or
mismatched manifest, implementation revision, model revision, or evaluator
version returns to `legacy_uncalibrated`; it does not retain a previous
clearance.

No new third-party library or data provider is required. If implementation
later proves that an additional dependency or source is necessary, work stops
for user approval before installation or account access.

## Replay And Acceptance

Validation uses only frozen pregame inputs and official postgame inning lines.
The recent 19-game diagnostic slice remains evaluation-only and never enters
fitting.

All comparisons use a paired cohort: a game is included only when the current
baseline and candidate both have valid pregame inputs and the same official
result. The cohort manifest records every available game, included game, and
exclusion reason. Candidate-specific exclusions cannot exceed 10 percent of
otherwise baseline-eligible games. Tagged repeated-error games are reported as
diagnostic slices and never determine acceptance by themselves.

Initial validation must contain at least 100 paired score rows and at least 60
non-push market rows. It is divided chronologically into three blocks with at
least 30 score rows each. Metrics are reported for the full cohort and every
block. Paired uncertainty uses 2,000 game-level bootstrap resamples with a
fixed seed stored in the acceptance manifest. Confidence intervals are
two-sided 95 percent percentile intervals.

Frozen replay uses every eligible immutable snapshot after the initial
validation interval through the design freeze date. It requires at least 50
paired score rows, 30 paired non-push market rows, and three chronological
blocks containing at least 15 score rows each. Candidate-specific exclusions
remain capped at 10 percent. It uses the same 2,000-resample paired bootstrap
and fixed seed contract. Handoff replay additionally requires at least 20
eligible handoff rows, and conversion replay requires at least 30 active
non-push products. If any replay floor is not met, acceptance is `deferred`,
not failed, and the affected quarantine remains active until more frozen games
are available.

First-five calibration must satisfy all of the following on initial validation
and frozen replay:

- candidate absolute signed first-five total error is no greater than 0.35 runs
  for the full cohort and no greater than 0.50 in any block;
- candidate first-five to full-game scoring-share error is no greater than 0.05
  for the full cohort;
- the point estimate of candidate first-five mean absolute error improves on
  baseline and the upper confidence bound of the paired delta is no greater
  than positive 0.05 runs;
- the upper confidence bound of the paired first-five Brier-score delta is no
  greater than positive 0.01;
- the upper confidence bound of the paired full-game total mean-absolute-error
  delta is no greater than positive 0.10 runs;
- first-five probability expected calibration error, using five fixed bins
  `[0.0, 0.2)`, `[0.2, 0.4)`, `[0.4, 0.6)`, `[0.6, 0.8)`, and `[0.8, 1.0]`,
  is no greater than 0.08 on non-push rows;
- no hindsight field appears in a pregame feature lineage.

Over and under selection shares remain mandatory diagnostics but are not hard
acceptance gates; probability calibration and paired score error prevent the
recent one-direction failure without forcing artificial directional balance.

Handoff validation uses the paired subset whose pregame expected starter outs
are below 15 or whose actual starter exit occurred before 15 outs. It requires
at least 40 validation games and at least five represented teams. The candidate
bridge-segment mean-absolute-error point estimate must not increase, and the
upper confidence bound of its paired delta must be no greater than positive
0.10 runs. Its predicted 90th-percentile bridge total must cover between 85 and
95 percent of official bridge-segment outcomes, and its 0.90 pinball-loss point
estimate must improve on baseline. It must leave every late-only random draw
byte-equivalent when all other inputs and seeds are fixed.

Conversion-gate validation uses products for which `response_active` is true,
requires at least 60 paired non-push products, and permits no more than 10
percent candidate-specific exclusion. The gate must retain at least 60 percent
of baseline priority-eligible products. Raw probabilities and per-product Brier
values on retained products must be byte-equivalent to baseline because the gate
does not modify simulation or probability.

Selective risk compares the candidate-retained cohort with the complete
baseline-eligible active cohort. The retained cohort's mean selected-event
Brier score must be lower, and the upper confidence bound of that difference
must be no greater than positive 0.01. Rejected products must have a higher
point-estimate Brier score than retained products; both denominators and their
overlap by game are reported. Tests also require byte-equivalent score arrays
before and after the gate.

These are implementation acceptance gates, not V2 promotion gates. Promotion
still requires at least 100 shadow games, three completed blocks, the configured
C-rate improvement, sensitivity checks, and separate user approval.

## Tests

Tests must prove:

- the new monitor covers V1 and V2, over and under, without direction leakage;
- monitor pushes, tied probabilities, missing lines, missing innings, and zero
  full-game totals use the declared denominators and exclusion counters;
- pending first-five calibration blocks only integrated priority eligibility;
- missing or invalid calibration artifacts use only the labeled internal legacy
  path and cannot publish a first-five probability;
- the calibrator uses training rows only and records source checksums;
- calibration standard error is diagnostic-only and cannot widen score draws;
- first-five and late scores retain the joint-score identity;
- offense evidence is not applied twice to the first-five baseline;
- pitcher-only traffic and damage ratios remain unchanged when only opponent
  offense evidence changes;
- bridge handoff risk activates only on an early starter exit;
- projected handoff inning and remaining outs follow the exact discrete inning
  convention at 14.5, 15, and 18 expected outs;
- bridge labels use scoring time, include inherited runners, and stop at the
  third relief out or team out 15 as declared;
- bridge handoff changes leave late-only random draws unchanged;
- handoff cluster centering preserves the declared bridge mean and rejects a
  negative `noncluster_mean` contract;
- missing inherited-runner evidence remains missing through ingestion and
  shrinks to a prior rather than zero;
- handoff residual features cannot repeat a base bridge main effect;
- conversion-gate failure changes priority eligibility but not simulations;
- unavailable conversion artifacts emit the exact unavailable contract and
  fail closed only for active response claims;
- conversion selective-risk evaluation compares retained products with the
  complete baseline-eligible active cohort rather than identical paired scores;
- full-game side, both handicap products, both total products, active, and
  inactive conversion aggregation follow their exact product rules;
- unsupported short-window cold cannot independently flip a V1 direction;
- old starter-survival, late-tail, and cold-suppression guards remain unchanged;
- Korean block reasons render in confirmed and standalone V2 reports;
- v1 frozen artifacts replay unchanged through compatibility readers;
- v2 artifact validation rejects missing lineage, invalid lifecycle manifests,
  post-first-pitch evidence, future-dated evidence, unknown fields, and
  nonfinite values;
- editing YAML cannot clear first-five quarantine without the matching
  acceptance and user-approval manifests;
- lifecycle manifests become invalid when compiler, simulator, model, or
  evaluator revisions change.

Implementation follows red-green-refactor for each unit. The diagnostic and
quarantine change is delivered first, followed by the first-five calibrator,
handoff extension, and conversion-gate refinement. Each unit receives a focused
replay report before the combined replay is evaluated.
