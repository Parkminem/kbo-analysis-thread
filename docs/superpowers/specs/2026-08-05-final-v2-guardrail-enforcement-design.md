# FINAL V2 Guardrail Enforcement Design

Date: 2026-08-05
Status: approved and implemented

## Problem

The approved weak-under bullpen guardrail exists in V2 market translation and
the confirmed-report integration layer. The 2026-08-04 confirmed analysis did
not execute it because that slate was saved as a manual `directional_only`
snapshot instead of a source-backed automated FINAL publication. The report
therefore had no exact V2 probability, bullpen confidence, or machine-readable
priority block to consume.

## Immediate Boundary Fix

The confirmed report accepts a V2 game only when all of the following hold:

- status is `projected`;
- data quality classification is `source-backed`;
- the approved priority-guardrail policy is present in `priority_context`;
- `market_evaluation.priority_blocks` is present, including an empty list when
  no block applies.

A directional-only diagnostic can still be discussed separately, but it cannot
produce or preserve an integrated FINAL priority table. Missing V2 evidence
therefore fails closed instead of silently bypassing an approved guardrail.

## Repeated-Error Decision

Postgame audits contain harmful late-bullpen exposure or stability misses on at
least six audit dates between 2026-07-24 and 2026-08-04. This is distinct from
the existing low-confidence weak-under rule. The current bullpen model computes
`low_leverage_exposure`, but that value is retained only in detail output and is
not yet an input to the score distribution or an approved priority gate.

Register `bullpen_noncore_exposure_tail` as a repeated-error candidate. Do not
change bullpen run weights from this audit alone. The candidate should first be
evaluated in shadow replay as either a marginal-under priority gate or a
mean-preserving late-run tail adjustment. Promotion requires a separately
approved threshold backed by replay results.

Starter suppression and pitch/velocity response weights remain unchanged. The
2026-08-04 starter inversion stays under monitoring because one additional game
does not identify a stable recalibration direction.

## Verification

- A directional-only V2 game must be rejected by confirmed report rendering.
- A source-backed game without the executed guardrail contract must be rejected.
- Existing source-backed confirmed-report behavior and priority filtering must
  remain unchanged.
