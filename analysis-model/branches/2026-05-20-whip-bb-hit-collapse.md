# Branch: WHIP + BB + Hit Collapse Segmentation

Created: 2026-05-20
Status: merged

## Hypothesis

When a pitcher has high BB risk, team BB rank should not be used as a blanket offset. The offset depends on whether the pitcher is only walk-prone or also allowing many hits.

## Trigger Condition

- Pitcher BB is high.
- Then classify by WHIP and hits allowed.
- If WHIP is 2.0+ with high BB and many hits allowed, keep scoring risk high even against a low-BB offense.

## Expected Effect

- Raise opponent scoring risk.
- Raise over risk.
- Lower confidence in unders.
- Reduce overconfidence in weak offensive teams when facing collapse-type starters.

## Test Game

- 2026-05-19 SSG @ Kiwoom: Takeda had high WHIP/BB/hit risk. Kiwoom low team BB rank did not offset enough; Kiwoom scored 7.

## Merge Decision

`merge`

