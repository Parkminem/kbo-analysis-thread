# KBO Review: 2026-08-02

## Audit Status

- Status: FINAL
- Scored games: HH-KT, LG-OB, SS-LT
- Excluded: KIA-NC (canceled), SSG-WO (final-lineup analysis before first pitch unavailable)
- V2 role: replay diagnostic, not production authority

## Results

| Game | Final | First 5 | V1 products | V2 products | V1 grade | V2 grade |
|---|---:|---:|---:|---:|---|---|
| HH-KT | HH 1-12 KT | HH 0-1 KT | 3/5 | 3/5 | B | C |
| LG-OB | LG 3-8 OB | LG 3-6 OB | 1/5 | 5/5 | C | B |
| SS-LT | SS 7-10 LT | SS 0-7 LT | 1/5 | 1/5 | C | C |

Priority hit rates:

- V1 priority: 2/6 (33.3%)
- V2 diagnostic priority: 3/6 (50.0%)
- Integrated priority: 1/4 (25.0%)

## Game Review

### HH-KT

- V1 correctly selected KT and the first-five KT/under path, but the projected close 4-5 game became an 11-run separation.
- White allowed four runs in 5 2/3 innings. The decisive break was the HH bullpen: Jo Dong-wook and Kim Jong-soo allowed eight runs while recording two outs.
- Traffic was HH 9 versus KT 20; scoreboard conversion was .111 versus .600. KT hit three home runs.
- V2 got the winner, first-five side, and KT +1.5, but both total directions were wrong. Its 50.1% KT side was not evidence for the observed blowout.
- Primary cause: bullpen_effect_inversion. Secondary tags: late_separation, conversion_tail, weak_under_edge.

### LG-OB

- V1's LG side and first-five under were reversed. Tolhurst exited after four innings and six runs; Benjamin survived six innings with three runs.
- Traffic was LG 7 versus OB 16; scoreboard conversion was .429 versus .500. OB scored eight without a home run, using 13 hits, three walks/HBP, and three steals.
- V2 correctly leaned OB, OB +1.5, full-game over, first-five OB, and first-five over. It also assigned the larger collapse risk to the LG starter.
- V2 remains B rather than A because the expected score was only 3.83-3.97 and the traffic/run-conversion magnitude was understated.
- Primary cause for V1: starter_collapse_inversion. Secondary tags: traffic_order_miss, contact_speed_conversion.

### SS-LT

- Boss allowed seven runs in three innings; Beasley worked seven innings. LT led 7-0 after five.
- Traffic was SS 13 versus LT 16; scoreboard conversion was .538 versus .625.
- V1's SS side, full under, first-five SS, and first-five under all failed; only LT +1.5 survived.
- V2's first-five over was correct, but the SS side, SS +1.5, and full under were wrong. Its newcomer uncertainty did not prevent a directional commitment against the actual collapse side.
- Primary cause: starter_collapse_inversion. Secondary tags: newcomer_sample_risk, early_timing_inversion, total_tail_miss.

## Worked

- V1 captured the HH-KT first-five suppression and KT winner.
- V2 identified the correct LG-OB starter-risk ordering and all five product directions.
- The full-game over path in LG-OB was supported by both final traffic and conversion.

## Failed

- No game received an A script grade.
- The integrated priority was 1/4; agreement between V1 and V2 did not protect the SS-LT under/SS side or HH-KT under.
- V1 first-five totals went 1/3, with both misses caused by early starter damage.
- Low bullpen confidence did not sufficiently suppress weak full-game under priorities.
- Small-sample starter uncertainty was represented but did not gate the SS-LT side and under selections.

## Approved Model Changes

Approved and implemented on 2026-08-03 without adding duplicate scoring
weights:

- Block a weak full-game under priority when either bullpen confidence is below
  0.20 and the under edge above 50% is no more than 5 percentage points.
- Block priorities that depend on a newcomer starter when recorded outs are at
  most 45 and pitch-mix opportunities are at most 200.
- Monitor V1 first-five under results until 30 eligible official outcomes are
  available; only source-marked V1 audit outcomes count and monitoring does not
  alter the current prediction.
- Block the integrated full-game side family when moneyline direction agrees
  but the preferred exact +/-1.5 team disagrees.

## Evidence

- Naver official record HH-KT SHA-256: `cd93c74f516fdb73aac49c4a1d5730d5a841ec07260410c7689923911637432a`
- Naver official record LG-OB SHA-256: `79fe4b2553419e85960fdce5124514c0968c2c9f92105dac0d76f6863b67862b`
- Naver official record SS-LT SHA-256: `a0d3c6c7ac2b7634cedede889d52ee755985c54e2ab25a78d024b232f4909eda`

## Merged Changes

- Priority guardrails implemented in V2 market translation and confirmed-lineup
  integrated ranking.
- V1 first-five under monitoring added to the audit summary.
- Raw V1/V2 selections and probabilities remain visible after every block.
- Cross-model priority blocks require matching direction, team, and exact
  market line; opposite or differently lined V1 exposures are not removed by
  a V2-only block.
