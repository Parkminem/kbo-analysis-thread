# V2 Repeated Error Shadow Guardrails Design

Date: 2026-08-18
Status: approved in conversation, pending implementation

## Goal

Implement the three repeated-error candidates that have enough audit support in
V2 SHADOW without changing V1 production authority:

- starter survival inversion;
- late bullpen tail-risk underestimation;
- short-window batting cold overweight.

The implementation must refine existing projections and priority contracts. It
must not create parallel starter, bullpen, or batting-cycle layers.

## Evidence Boundary

Starter survival inversion appears on five recent explicit audit dates and has
equivalent observations on earlier audits. Late bullpen misses appear under
several child labels on at least six audit dates. Short-window batting cold
overweight appears on three recent explicit audit dates.

These counts are enough to implement SHADOW candidates. They are not enough to
promote the changes into V1. Promotion continues to require the existing
100-game, three-block policy in `config/model_v2.yaml`.

## Considered Approaches

### 1. Guardrail-first refinement (selected)

Reuse the existing starter projection, bullpen projection, recency feature, and
market priority contracts. Add only the evidence needed to express uncertainty
and tail risk, then apply narrowly scoped SHADOW behavior.

This approach is explainable, reversible, and compatible with frozen pregame
replay.

### 2. Refit or directly reweight the core models now

This could change score means more aggressively, but the recent sample is too
small to identify stable coefficients. It also risks hiding whether a gain came
from better projection or from a broad directional bias.

### 3. Record more games without implementation

This avoids immediate risk but wastes the existing frozen snapshots. The
candidate behavior can be implemented behind V2 SHADOW contracts and replayed
without affecting V1.

## Design

### Starter survival uncertainty gate

The starter model already emits expected outs, exit-before-five probability,
collapse probability, and uncertainty. The live compiler will preserve the
exact market evidence contract below in `priority_context`:

```json
{
  "starter_survival": {
    "home": {
      "expected_outs": 16.2,
      "exit_before_5": 0.31,
      "uncertainty": 0.24
    },
    "away": {
      "expected_outs": 15.8,
      "exit_before_5": 0.36,
      "uncertainty": 0.27
    }
  }
}
```

All values are finite. Expected outs are in outs on `[0, 27]` and
`exit_before_5` is a rate on `[0, 1]`. Uncertainty is the starter model's raw
nonnegative scale and may exceed `1.0`; it is neither clamped nor interpreted
as a probability. Survival probability is
`1 - exit_before_5`. For each segment, the selected side is the side with the
higher simulated win probability, with home winning an exact tie. Its survival
edge is `selected_survival - opponent_survival`.

Market translation will block a selected first-five side when its projected
survival edge is not robust:

- `survival_edge <= starter_survival_minimum_edge`; and
- `max(home_uncertainty, away_uncertainty) >= starter_uncertainty_threshold`.

Each product is evaluated independently using the team selected by that
product. A fragile first-five selection never propagates to an opposite
full-game or handicap selection. The condition always blocks the independently
selected first-five side. It blocks an independently selected full-game side or
displayed handicap selection only when that selected team lacks a meaningful
bullpen tail advantage. Tail advantage is
`opponent_late_tail_risk - selected_late_tail_risk`; the full-game selection is
blocked when this value is less than or equal to
`full_game_bullpen_tail_advantage`. Handicap selection uses the displayed team
after cover/no-cover probability flipping. This prevents a first-five
uncertainty signal from automatically erasing a real late-game edge.

The rule changes priority eligibility only. It does not reverse a pick or alter
starter expected runs.

### Unified late-inning tail risk

The bullpen model already emits late quality, team availability penalty,
low-leverage exposure, and uncertainty. Late quality and availability already
change the late-run mean, while uncertainty already changes late-run variance.
They must not be counted again. The incremental SHADOW signal is therefore:

`late_tail_risk = low_leverage_exposure`

The value is bounded on `[0, 1]`. The live compiler stores it in the bullpen
simulation input and exposes this exact market evidence contract:

```json
{
  "bullpen_tail_risk": {
    "home": {
      "risk": 0.28,
      "variance_weight": 0.45,
      "effective_sigma": 0.126
    },
    "away": {
      "risk": 0.44,
      "variance_weight": 0.45,
      "effective_sigma": 0.198
    }
  }
}
```

The component value remains visible in bullpen detail for explanation. Park
home-run and defense/catcher effects continue to enter through the existing
game-context multipliers. They are not duplicated in `late_tail_risk`.

The live compiler also stores
`late_tail_sigma = bullpen_late_tail_variance_weight * late_tail_risk`.
Simulation adds only `late_tail_sigma` to the existing late-inning lognormal
sigma. It will not replace or repeat the existing bullpen uncertainty term.
The per-side `risk`, configured `variance_weight`, and resulting
`effective_sigma` are all copied into `priority_context.bullpen_tail_risk`,
which is retained verbatim by the frozen V2 artifact. This is the authoritative
replay location; the artifact's config hash remains an additional integrity
check rather than the only record of the effective weight.
Both new late-only fields are removed from first-five seed material, so changing
either one must leave every first-five draw exactly equal. Over 10,000 fixed
draws, the full-game total mean must remain within 0.20 runs while the upper
late-run tail widens.

Market translation will extend the existing weak-full-game-under guardrail. An
under is marginal when it is the selected direction and
`under_probability <= 0.5 + weak_under_edge_ceiling`, including the boundary.
A marginal under is blocked when either bullpen has
`late_tail_risk >= late_bullpen_tail_risk_threshold`, even if aggregate
confidence is above the old low-confidence threshold. A stronger under remains
eligible under this rule. When both the existing low-confidence condition and
the tail condition hold, the existing low-confidence reason wins so one product
does not receive duplicate equivalent blocks. The
child labels `late_bullpen_home_run_density`,
`full_game_under_late_tail_risk`, and
`late_bullpen_defense_separation_underestimated` are represented by this one
parent behavior rather than separate weights.

### Short-window batting cold confirmation

The batting-cycle feature builder already makes a three-day window descriptive
when it has fewer than the configured minimum plate appearances. For an
otherwise sample-eligible three-day window, confirmation is calculated
independently for traffic and damage, and independently for overall and
opposing-hand scopes.

The function computes the ordinary decay- and opportunity-weighted recent rate
from every eligible non-three-day window. A three-day window is suppressed only
when all of the following are true:

- its rate is strictly below the season baseline;
- there is no eligible non-three-day sample, or the non-three-day weighted rate
  is greater than or equal to the season baseline.

If the non-three-day weighted rate is below season, the cold signal is
confirmed and remains modeled. Exact equality with season does not confirm a
cold signal.

An isolated three-day cold spell remains reportable, but it is excluded from
the EWMA residual and marks `three_day_cold_suppressed=true`.
`three_day_sample_eligible` remains true while `three_day_model_eligible` becomes
false. A confirmed cold signal has both eligibility flags true and suppression
false. Positive and season-equal three-day signals retain existing behavior
because the approved candidate concerns cold overweight, not a general recency
rewrite.

## Configuration

New thresholds live under the existing `market.priority_guardrails` and `live`
sections. They are V2 SHADOW parameters and must be serialized into frozen
artifacts:

- `market.priority_guardrails.starter_survival_minimum_edge: 0.08`, range
  `[0, 1]`;
- `market.priority_guardrails.starter_uncertainty_threshold: 0.35`, range
  `[0, 4]`, on the raw nonnegative starter-uncertainty scale;
- `market.priority_guardrails.full_game_bullpen_tail_advantage: 0.10`, range
  `[0, 1]`;
- `market.priority_guardrails.late_bullpen_tail_risk_threshold: 0.35`, range
  `[0, 1]`;
- `live.bullpen_late_tail_variance_weight: 0.45`, range `[0, 1]`.

No V1 configuration changes are allowed.

## Reporting and Audit

New priority-block reasons are
`starter_survival_uncertainty_gate` and
`weak_under_late_bullpen_tail_risk`. Both the confirmed-report renderer and the
standalone V2 live-report renderer must show Korean labels rather than raw
machine names. The exact shared labels are:

- `starter_survival_uncertainty_gate`:
  `선발 생존 우위가 불확실해 우선순위 제외`;
- `weak_under_late_bullpen_tail_risk`:
  `후반 불펜 꼬리 위험과 근소한 언더가 겹쳐 우선순위 제외`.

Frozen V2 artifacts expose the `starter_survival` and
`bullpen_tail_risk` priority-context objects used by each decision.

Postgame audit candidates keep their current names. Replay analysis may group
the three late-bullpen child labels under the unified parent candidate, but the
historical source labels remain unchanged.

## Tests

Tests must prove:

- isolated three-day cold is descriptive but cannot reverse the modeled cycle;
- confirmed three-day cold remains eligible;
- starter uncertainty blocks fragile first-five sides;
- raw sparse-starter uncertainty above `1.0` is accepted and compared without
  clamping;
- a genuine bullpen advantage preserves the full-game side while the
  first-five side remains blocked;
- divergent first-five, full-game, and displayed-handicap selections are
  evaluated independently;
- late-tail risk widens full-game tails, preserves the full-game total mean
  within 0.20 runs over 10,000 fixed draws, and leaves every first-five draw
  unchanged;
- weak full-game unders are blocked by high tail risk;
- unders stronger than the weak-edge ceiling are not blocked by tail risk;
- all new block reasons render with Korean labels;
- V1 files and authority are unchanged;
- frozen source-backed V2 output contains the new evidence and reasons.

Implementation follows red-green-refactor for each behavior. Promotion remains
separate and requires replay evidence plus explicit user approval.
