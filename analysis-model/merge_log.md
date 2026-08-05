# Merge Log

## 2026-08-03 August 2 Repeated-Error Guardrails

Integrated into the existing market-translation, starter uncertainty, bullpen
confidence, audit, and integrated-priority owners without adding a scoring
layer:

- A full-game under with no more than a 5-point edge above 50% is blocked from
  priority when either bullpen confidence is below 0.20.
- A starter with at most 45 recorded outs and at most 200 pitch-mix
  opportunities triggers a newcomer-sample gate for own-team side/handicap and
  first-five/full-game under priorities.
- V1 first-five unders are tracked as a separate audit sample. No directional
  adjustment is allowed before 30 eligible official results; only selections
  carried from the immutable V1 comparison into official audit evidence count.
- Moneyline agreement plus opposite exact +/-1.5 preference blocks both
  full-game side-family products from the integrated ranking while preserving
  their raw V1/V2 outputs.
- Integrated filtering matches direction, team, and exact market line, so a
  V2 under cannot remove another total and a team-specific block cannot remove
  the opposite V1 exposure.
- Newcomer handicap gating follows the final displayed cover team and sign,
  never the raw threshold team when cover probability flips the selection.

Reason:

- The 2026-08-02 한화-KT and 삼성-롯데 reviews showed that weak or
  sample-sensitive under reads were promoted despite unresolved bullpen and
  newcomer tails.
- The same slate showed that moneyline agreement alone did not make the
  integrated side family stable when the preferred +/-1.5 team disagreed.
- V1 first-five totals went 1/3, but one slate is not enough to justify a new
  directional penalty, so the response is monitoring rather than immediate
  recalibration.

## 2026-07-18 Repeated-Error Gate Consolidation

Integrated into existing V2 owners without adding a scoring layer. The frozen V1 baseline remains unchanged for shadow comparison:

- Weak full-game side promotion is now controlled by the existing full-game priority and side-conversion gates. Raw win/draw/loss, no-tie conditional probability, raw probability gap, calibration state, and V1/V2 direction agreement remain separate; no arbitrary probability cutoff was approved.
- One-starter early collapse now hard-blocks top first-five under priority inside the existing first-five BB/HR break audit.
- Traffic and hit volume can no longer transfer into side priority without independent conversion evidence; the traffic score remains intact inside the existing traffic/conversion split.
- K/BB command suppression and multi-HR damage risk are retained as independent starter outputs, fixing the prior command-suppression direction while leaving the existing HR trap as the damage owner.
- Team batting cycle remains the lineup-floor owner, while connected key-hitter damage remains the upper-tail guard inside the existing key-hitter cycle and conversion checks.

Repeated evidence used for approval:

- 2026-06-28 롯데-LG, 2026-07-05 삼성-SSG, 2026-07-09 LG-삼성, and 2026-07-17 LG/한화 reviews repeatedly showed a cleaner total or segment than the promoted full-game side.
- 2026-06-20 삼성-한화, 2026-06-21 두산-LG, 2026-06-25 NC-롯데, and 2026-07-17 KIA-SSG repeatedly showed first-five unders broken by one starter's early tail.
- 2026-06-30 롯데-두산, 2026-07-04 한화-LG, and 2026-07-17 LG/NC reviews separated correct traffic pressure from failed run or side conversion.
- 2026-05-30 KIA-LG, 2026-06-21 두산-LG, 2026-07-08 키움-KT, and 2026-07-17 KT-LG showed why K/BB or ERA cannot erase a concentrated multi-HR path.
- 2026-06-24 두산-한화, 2026-07-08 롯데-KIA, and 2026-07-17 키움-한화 showed that team-cycle averages can hide connected key-hitter damage.

Explicitly not merged:

- A hardcoded 53% side cutoff before historical calibration.
- A standalone defense-error scoring rule.
- A standalone team-transition layer for 키움 or any other club.

## 2026-07-09 Postgame Calibration

Merged into `main.md`:

- Bad opponent-history fade guard inside existing starter survival and stability rules.
- Recent team-cycle side transfer cap inside the existing batting-cycle and side-conversion flow.
- Plus-handicap opponent separation audit inside the existing `+1.5` run-conversion gate.
- Low-total full-game over add-on check inside the existing low-total over and one-team over rules.
- Postgame miss classes for `bad opponent-history fade overtrusted`, `recent team-cycle side overtransferred`, `plus-handicap opponent separation missed`, and `low-total full-game over add-on missed`.

Reason:

- 2026-07-09 KIA-롯데 showed that a hot recent team cycle should not automatically move a side or `+1.5` above the opponent's compact damage path. KIA won 5-2 through 김도영, 나성범, and 카스트로 power, so the model must cap side transfer from recent cycle until damage density and separation are checked.
- 2026-07-09 LG-삼성 showed that the total and handicap read can be cleaner than the favorite side. The over and 삼성 `+1.5` were right while LG moneyline failed, so side confidence should remain separate from U/O validation.
- 2026-07-09 NC-한화 showed that a poor prior opponent split can over-fade a starter when current K/BB, HR suppression, workload, and opponent conversion point to survival. 화이트 worked five scoreless innings, so opponent-history fades now need current collapse evidence.
- 2026-07-09 SSG-두산 showed that a 7.5 full-game over needs late add-on or second-offense support when the first-five over path is mostly one team's early burst. 두산 reached seven by the fifth, but the game stayed 7-0, so future low-total overs must split first-five burst from full-game add-on.
- 2026-07-09 키움-KT was canceled/no official result and remains excluded from normal model calibration.

## 2026-07-08 Postgame Calibration

Merged into `main.md`:

- No-walk hit-heavy collapse check inside existing starter stability and hit-heavy collapse rules.
- Recent-cycle surge under-break guard inside the existing batting-cycle and under-validation rules.
- Non-favorite one-team under break audit inside existing under path validation, without duplicating the favorite one-team under audit.
- Modest-response contact-chain check inside the existing pitch/velocity contact-to-damage split.
- Postgame miss classes for `no-walk hit-heavy collapse missed`, `modest-response contact chain underweighted`, `non-favorite one-team under break missed`, and `recent-cycle surge under-break underweighted`.

Reason:

- 2026-07-08 롯데-KIA showed that a strong-starter under can fail when the lower-projected team has a short-term scoring surge, speed/contact pressure, defensive help, and a hit-heavy collapse path. 네일 allowed 5 runs in 3.1 innings, KIA made three errors, and 롯데 scored 11 despite the pregame under lean.
- 2026-07-08 LG-삼성 showed that a modest pitch/velocity response should not become a hard scoring cap when the opposing starter is contact-prone. 오러클린 allowed 10 hits and 5 runs in 3.2 innings with no walk damage, so the issue was hit-heavy contact-chain conversion rather than BB risk.
- 2026-07-08 LG-삼성 also showed that a market under can be correct while the projected scoring source is wrong. The model should preserve the U/O result but recalibrate side and scoring-source transfer.
- 2026-07-08 키움-KT reinforced that weak team offense does not erase concentrated HR pockets; this remains inside the existing low-AVG HR path and under-break audits rather than adding another standalone layer.

## 2026-07-07 Postgame Calibration

Merged into `main.md`:

- Short-sample starter survival offset inside the existing Short-Sample Starter Confidence Cap.
- Bullpen-to-over timing gate inside the existing bullpen stress and U/O validation rules.
- High-total pass guard inside the existing asymmetric high-total over recheck.
- Lower-third extension support for asymmetric high-total over paths, without adding a separate lower-order layer.

Reason:

- 2026-07-07 SSG-두산 showed that a short-sample starter should not be faded into side plus over when the opponent lineup has weak pitch/velocity response and low conversion; 김민준 worked six scoreless innings and delayed the stressed SSG bullpen.
- 2026-07-07 롯데-KIA showed that a 10.5 total should not be erased solely by the high line when one starter has a live 7+ run allowance path through hit-heavy traffic, speed, lower-order extension, and errors.
- 2026-07-07 삼성-LG and NC-한화 reinforced that high totals can still break through one-team separation plus late bullpen/defense conversion, but these signals should live inside the existing high-total and run-conversion gates rather than adding duplicate layers.

## 2026-07-05 Postgame Calibration

Merged into `main.md`:

- Same-staff collapse side filter inside existing Bullpen Win/Loss Conversion and Early-Collapse Total Priority rules.
- Tier A/B depletion cover gate inside existing Bullpen Role-Tier Split and Plus-Handicap Run-Conversion Gate rules.
- First-five under precedence when starter-run suppression is cleaner than full-game bullpen protection.
- Calibration actions for `scoring-environment wrong market selected` and late low-scoring `+1.5` failures without adding a duplicate miss class.

Reason:

- 2026-07-05 삼성-SSG showed that the total read can be correct while the selected side is wrong when the over path comes from that selected team's own starter/bullpen collapse. The model should keep the over signal but block that same team's moneyline or handicap unless offense and remaining bullpen protection are independently positive.
- 2026-07-05 롯데-KT showed that a low-scoring or under script does not automatically protect the depleted team's `+1.5`. 롯데 stayed inside the total but lost by two after the late bullpen/bridge path mattered, so 5-inning under and full-game under must be separated from the same team's cover case.

## 2026-06-28 Postgame Calibration

Merged into `main.md`:

- Pitch/velocity concentration and dispersion check inside the existing pitch-matchup concentration rule.
- Plus-handicap opponent explosion path inside the existing `+1.5` conversion and starter-collapse gate.
- Under vs favorite separation conflict check inside the existing over run-conversion and under-break logic.
- Scoring-environment wrong-market check inside Early-Collapse Total Priority Over Handicap.
- Postgame miss classes for `pitch/velocity concentration overread`, `under vs favorite separation conflict missed`, and `scoring-environment wrong market selected`.

Reason:

- 2026-06-28 두산-KIA showed that top-six pitch/velocity average can be inflated by a small number of hitters; 두산's response read did not convert into a cover, while KIA's damage path produced a 12-1 result.
- 2026-06-28 삼성-KT showed that underdog or close-game `+1.5` must be blocked when the opponent has a confirmed 6+ run path through current batting cycle, connected damage, and starter vulnerability; 삼성 won 7-4.
- 2026-06-28 NC-키움 showed that `NC -1.5` and a full-game under were in tension because NC had a live separation path against 와일스; NC scored nine and the under failed.
- 2026-06-28 롯데-LG showed that the scoring environment can be correctly read while the selected market is wrong; both staffs leaked traffic and the cleaner market was the over rather than a fragile LG side.

## 2026-06-25 Visual Baseball Snapshot Cache

Merged into `main.md`:

- Visual Baseball data should be cached by game date and analysis phase.
- The final pregame analysis must preserve the Visual Baseball `final` snapshot timestamp.
- Postgame review should grade against the pregame `final` snapshot, not a later refetch.

Reason:

- This speeds up lineup-confirmed analysis and prevents look-ahead data drift during review.
- Visual Baseball response values can change after later games or data correction, so the model needs the exact pregame data context.

## 2026-06-25 Postgame Calibration

Merged into `main.md`:

- 5-inning under one-starter break gate inside the existing first-five under audit.
- HR suppression mistaken for run suppression inside traffic vs scoreboard total split.
- Plus-handicap starter-collapse veto inside the existing plus-handicap and close-game handicap gates.
- Postgame miss classes for `5-inning under one-starter break missed`, `HR suppression mistaken for run suppression`, and `plus-handicap starter-collapse veto missed`.

Reason:

- 2026-06-25 NC-롯데 showed that a full-game under can still be right while a first-five under fails when one vulnerable starter allows an early crooked inning; 이민석 allowed 8 runs in 4 innings, but 롯데 scored only 2 and the 11.5 full-game under survived.
- 2026-06-25 SSG-KT showed that home-run suppression alone is not enough for an under lean; 소형준 allowed 11 hits in 4 innings, and the game went over through clustered hits and doubles rather than a pure HR script.
- 2026-06-25 삼성-LG showed that close-game `+1.5` priority must be blocked when the selected underdog starter has a live one-team 6+ run allowance path; 이정용 allowed 8 runs with 6 walks/HBP traffic and LG +1.5 failed despite the pregame close-game read.

## 2026-05-20

Merged into `main.md`:

- WHIP 2.0+ forced risk adjustment.
- Walk matchup segmentation by pitcher type.
- Early starter exit plus alternative bullpen quality.
- Pitch-matchup overconfidence prevention.
- One-team over exception when bullpen collapse risk is high.
- Bullpen availability vs bullpen stability separation.

Reason:

- 2026-05-19 review showed that low team BB rank did not sufficiently offset a WHIP 2.0+ collapse-type starter.
- LG-KIA showed that under picks need early-exit and alternative bullpen risk.
- NC-Doosan showed pitch matchup can be over-weighted when starter run suppression is better than expected.

## 2026-05-25

Merged into `main.md`:

- WHIP 1.70+ collapse watch.
- Confirmed-lineup connectivity check.
- Late bullpen risk for full-game unders.

Reason:

- 2026-05-24 NC-KT showed that WHIP 1.70+ combined risk can beat weak-bottom-lineup offsets and cause early scoring/5-inning U/O failure.
- 2026-05-24 삼성-롯데 showed that pitch-matchup scores can be misleading when lineup production is concentrated or sample-driven; confirmed lineup connectivity must be re-checked.
- 2026-05-24 키움-LG showed that a 5-inning under can be correct while the full-game under fails through late bullpen/late scoring paths, so full-game unders need a separate late-bullpen downgrade.

## 2026-05-27

Merged into `main.md`:

- WHIP 2.0+ forced-risk calibration with neutralizers before upgrading to strong opponent scoring or over.
- Managed starter 5-inning exposure for pitch-count, return, ramp-up, or workload-managed starters.
- Stronger 8.5+ total over confirmation and weak-over operational filter.
- Outdoor cancellation/interruption risk handling and review exclusion rule.

Reason:

- 2026-05-26 KIA-키움 showed that WHIP 2.0+ risk can be over-applied when the starter shows command/escape quality and the opponent does not convert early traffic.
- 2026-05-26 KIA-키움 also showed that a premium starter who exits after 4 innings must not be treated as covering the full first five.
- 2026-05-26 KT-두산 showed that a correct side and strong one-team scoring edge can still fail an 8.5+ over when the opponent offense is fully suppressed.
- 2026-05-26 한화-NC and 삼성-SSG required no-game/weather separation from normal model miss scoring.

## 2026-05-27 Postgame

Merged into `main.md`:

- Hit-heavy collapse without walks.
- HR/SLG under veto.
- 5-inning to full-game conversion split.
- High-total under veto.

Reason:

- 2026-05-27 KT-두산 showed that a starter with moderate WHIP can still collapse through clustered hits without walks, and a recently quiet offense should not be treated as fixed suppression.
- 2026-05-27 KIA-키움 showed that stable ERA/WHIP can be outweighed by HR risk when the opponent has power distributed through the lineup; full-game under at 7.5 was too fragile.
- 2026-05-27 LG-롯데 showed that a correct 5-inning side can fail full-game when the opposite starter also collapses and late bullpen/bench paths matter.
- 2026-05-27 한화-NC and LG-롯데 showed that 10.5 is not automatically an under when one starter has collapse risk and the other side has HR/contact paths.

## 2026-05-29

Merged into `main.md`:

- HR risk needs run-conversion support.
- Bullpen and defense big-inning risk.
- Starter edge to full-game split.
- Game-tempo contagion after starter collapse.

Reason:

- 2026-05-28 KIA-키움 showed that pitcher HR risk alone should not create an over when the opposing lineup does not convert traffic into runs.
- 2026-05-28 KT-두산 showed that a strong opposing starter can win the first six innings, while the full-game side flips through bullpen and defensive collapse.
- 2026-05-28 한화-NC and KT-두산 showed that late bullpen/defense failures can turn correct side reads into much higher full-game totals than projected.
- 2026-05-28 LG-롯데 showed that when one starter collapses early, the game tempo can also pull the other starter into damage, so full-game unders need a second check.

## 2026-05-30

Merged into `main.md`:

- First-five starter survival check.
- Over run-conversion gate.
- Close-game handicap priority.

Reason:

- 2026-05-29 KT-키움 showed that a risky starter can still survive the first five, while the full-game edge appears later through bullpen and late scoring.
- 2026-05-29 KT-키움 also showed that baserunners and walks are not enough for an over if the weaker offense cannot convert traffic into runs.
- 2026-05-29 롯데-NC and 두산-삼성 showed that close-game handicap reads can be better than low-confidence moneyline sides; both +1.5 handicap reads were correct and both underdogs won outright.
- 2026-05-29 두산-삼성 reinforced that late bullpen failure should downgrade favorite moneyline confidence and elevate underdog +1.5 in mixed-market priority lists.

## 2026-05-30 Postgame

Merged into `main.md`:

- Multi-HR starter side trap.
- One-team over contribution floor.
- Confirmed power-insertion total path.
- Early-collapse total priority over handicap.

Reason:

- 2026-05-30 KIA-LG showed that a stable WHIP starter can still lose the side and first-five side through two home runs while the full-game under remains correct.
- 2026-05-30 롯데-NC showed that favorite-side 6-run scoring is not enough for an 8.5+ over when the opponent has no realistic 3+ run support.
- 2026-05-30 SSG-한화 showed that an added middle-order power bat should raise full-game total and late comeback volatility, not only moneyline resistance.
- 2026-05-30 SSG-한화 also showed that when one starter has a live early-collapse path, total/team-total priority can be better than close-game +1.5 handicap priority.

## 2026-06-01

Merged into `main.md`:

- K/BB command suppression override.
- Missing-lineup confidence cap.
- Stronger 9.5+ one-team over contribution floor.
- Previous-game slugfest reset.

Reason:

- 2026-05-31 KT-키움 showed that a good pitch/velocity response can be neutralized by a starter with no-walk command and strikeout suppression.
- 2026-05-31 롯데-NC showed that a missing confirmed lineup must cap side confidence and priority; proxy lineup scoring should not drive a moneyline pick.
- 2026-05-31 SSG-한화 showed again that a favorite can score 6 and still fail a 9.5 over when the opponent is capped at 1-2 runs.
- 2026-05-31 SSG-한화 also showed that the previous day's slugfest should not carry into the next day's over unless the new starters and bullpen availability support the same run environment.

## 2026-06-19 Postgame

Merged into `main.md`:

- Betman 기준점 support while keeping odds and market direction out of prediction.
- Full-game handicap hard lock to `±1.5`; ignore full-game `±2.5` completely.
- Low-response starter collapse exception.
- 5-inning over strict gate.
- Asymmetric high-total over recheck.
- Low-total plus-handicap exception.
- Same-side safer handicap check.
- Stronger favorite `-1.5` downgrade when the underdog top six has a connected response floor.

Reason:

- 2026-06-19 KIA-KT showed that weak lineup-wide pitch/velocity AVG should not erase a vulnerable starter's WHIP, BB, and HR collapse path; KIA scored 11 after 오원석 allowed 5 runs in 3 innings.
- 2026-06-19 한화-삼성 showed that a 5.5 first-five over needs stricter starter-survival checks; 박준영 survived 5 innings with 2 runs allowed despite pregame WHIP risk.
- 2026-06-19 NC-SSG showed that a 10.5 total should not be deleted solely because one offense looks weaker when one starter has a realistic 8+ run collapse path; 베니지아노 allowed 9 runs in 5 innings and the game reached 12.
- 2026-06-19 키움-롯데 showed that a low-total underdog can win or cover with only 2-3 runs when the favorite offense is capped; 롯데 won 2-1 despite 알칸타라's starter edge.
- 2026-06-19 LG-두산 showed that same-side `+1.5` can be the cleaner market than a playable moneyline and should not be omitted from the integrated priority list.
- 2026-06-19 한화-삼성 showed that favorite `-1.5` should be downgraded when the underdog top six has a strong contact/velocity response and a credible 3-run floor, even if the favorite starter edge is real.

## 2026-06-20 Market Source Policy

Merged into `main.md`:

- OddsPortal is now the first-choice source for full-game market 기준점 and available market shapes.
- Totocan and Betman remain backup sources, especially for 5-inning markets or when OddsPortal is unavailable.
- Odds, payout level, market direction, and line movement are explicitly blocked from win/loss, handicap, and U/O prediction.

Reason:

- OddsPortal is more likely to expose the full-game `±1.5` handicap and broader full-game line set than Betman.
- The model must use market sources only to identify the playable 기준점; betting odds themselves are not predictive evidence and must not affect priority ranking.

## 2026-06-20 Market Source Policy Revision

Merged into `main.md`:

- Betman is restored as the first-choice source for full-game and 5-inning U/O 기준점.
- OddsPortal is limited to full-game `±1.5` handicap availability and market-shape confirmation when needed.
- Market-favorite `+1.5` is blocked from the integrated priority list as a product-suitability issue.
- Same-side `+1.5` priority now applies only when the selected side is the market underdog.

Reason:

- Betting odds must not affect the prediction, but market favorite/underdog role is still needed to avoid nonsensical handicap recommendations such as a favorite `+1.5`.
- U/O 기준점 should remain consistent with the Betman line set used in prior model calibration.

## 2026-06-21 Postgame Conservative Calibration

Merged into `main.md`:

- Short-sample starter side cap: a hot batting cycle is treated as volatility first, not a top side or handicap anchor, unless command/damage risk and bullpen bridge weakness also confirm it.
- Low-total under solo-break audit: totals of 7.5 or lower require a one-team 6+ run path check before ranking the under high.
- Blowout-script late bullpen under break: full-game unders are downgraded when an early 4+ run margin can expose Tier C/D or low-trust relievers late.
- 5-inning under BB-HR break audit: first-five unders are downgraded when a starter combines walk traffic with HR/hard-contact risk.
- Postgame miss classes were added for those conservative gates.

Reason:

- 2026-06-20 NC-SSG showed that short-sample starter volatility should cap side and handicap confidence before hot batting-cycle signals are used as side anchors; 김준원 allowed 5 runs in 2 innings and SSG won 12-5.
- 2026-06-20 롯데-키움 showed that a 7.5 under can fail through one team's solo 6+ run path even when the opponent offense remains suppressed; 롯데 won 7-1.
- 2026-06-20 KIA-KT showed that a full-game under can fail late after a large lead exposes low-trust relief; KT scored 6 in the ninth after trailing by five.
- 2026-06-20 삼성-한화 showed that first-five unders need a BB plus HR big-inning check when a starter has collapse traits; 한화 scored 8 in the fourth.

## 2026-06-21 Market-Only Refresh Lock

Merged into `main.md`:

- Market-source-only refresh lock.
- Betman/OddsPortal/Totocan updates can correct 기준점, product availability, and team/product mapping, but cannot re-score model grades or reorder picks by themselves.
- Favorite moneyline to underdog `+1.5` switches require either a full baseball re-analysis or a previously flagged conditional handicap, and must be justified by projected margin, scoring floor, separation weakness, and bullpen path rather than odds.

Reason:

- 2026-06-21 pregame market refresh showed that adding OddsPortal `±1.5` odds after the baseball analysis can accidentally trigger a side/handicap reinterpretation. The correct model behavior is to freeze baseball grades during market-only refreshes and adjust only eligible product labels or previously conditional picks.

## 2026-06-21 Postgame Four-Game Calibration

Merged into `main.md`:

- 5-inning under HR/SLG concentration gate.
- 5-inning over/full-game over split, so bullpen-collapse evidence does not automatically raise first-five overs.
- Bullpen-bridge moneyline cap when the projected winner must protect a lead through a recently damaged or unclear sixth-to-eighth bridge.
- Postgame miss classes for `5-inning under HR concentration missed`, `bullpen-driven first-five over overpromoted`, and `bullpen-bridge moneyline overtrusted`.

Reason:

- 2026-06-21 두산-LG showed that low lineup-wide pitch/velocity AVG cannot carry a top first-five under when the opponent has multiple HR/SLG bats and the starter allows early HR damage; LG hit five HR and the 5-inning total reached 7.
- 2026-06-21 SSG-NC showed that a full-game over path built partly on NC bullpen exposure should not automatically become a first-five over; the first five ended 4 despite late scoring.
- 2026-06-21 KIA-KT showed that a moneyline side can lose even after the starter holds a lead when the sixth-to-eighth bridge collapses; KT allowed nine runs from the seventh through eighth.
- 2026-06-21 삼성-한화 showed again that good pitch/velocity response must still pass conversion and starter-survival checks before supporting a side.

## 2026-06-23 Postgame Calibration

Merged into `main.md`:

- 9.5+ over starter-survival veto inside the existing traffic vs scoreboard conversion split.
- K/BB command suppression review trigger for strong pitch/velocity lineups that fail to score.
- Plus-handicap vs over-script conflict check inside Early-Collapse Total Priority Over Handicap.
- First-five traffic-to-lead conversion check for 5-inning side picks.
- Postgame miss classes for command suppression, high-total starter survival, over-script plus-handicap conflict, and first-five traffic-to-lead conversion.

Reason:

- 2026-06-23 NC-롯데 showed that strong NC top-six pitch/velocity response can be neutralized by a starter survival and command game; 박세웅 worked 7 innings with 10 strikeouts and the 9.5 over failed 2-3.
- 2026-06-23 SSG-KT showed that an over can be correct because the underdog starter and bridge collapse, while the same underdog `+1.5` is the wrong market; KT won 13-2 after 김건우 and SSG middle relief allowed the margin.
- 2026-06-23 두산-한화 showed that shaky starter risk is not enough for a first-five side; early traffic must convert into a lead before the sixth, and GDP/runner outs can leave the game tied.

## 2026-06-24 Postgame Calibration

Merged into `main.md`:

- Batting cycle now uses season -> 30 days -> 14 days -> 7 days -> 3 days, with a separate key-hitter cycle split for the hitters driving the pitch/velocity edge.
- Short-sample starter side-stack cap: a starter with fewer than 10 current-season starting-role innings can support scoring volatility, but cannot by itself create a top moneyline plus `-1.5` stack unless the other starter has a clean survival path.
- Key-hitter batting cycle override: when team cycle and key-hitter cycle disagree, team cycle is used for lineup floor and key-hitter cycle for damage/conversion concentration without double counting.
- First-five over collapse-source split: a correct 5-inning over with the wrong projected collapse starter preserves the total read but blocks side/handicap transfer.
- Postgame miss classes were added for `short-sample starter side-stack overpromoted`, `key-hitter cycle underweighted`, and `correct total / wrong collapse source`.

Reason:

- 2026-06-24 SSG-KT showed that 김민준's eight-inning sample created real volatility but was over-transferred into KT moneyline and KT `-1.5`; 김민준 survived five innings with one run while 사우어 allowed five runs, so the 5-inning over hit but the side stack failed.
- 2026-06-24 두산-한화 showed that a cold team cycle can hide active key-hitter damage; 김민석 and 박준순 had strong individual cycles and both homered off 에르난데스, flipping the side while the full-game under still survived.
- 2026-06-24 KIA-키움 showed that a hot lineup with multiple key hitters in strong cycles can beat K/BB suppression and expose the bridge; 안우진 struck out nine but KIA scored six in the sixth and won 10-3.
- 2026-06-24 삼성-LG showed that strong starter-specific suppression and opponent team-cycle decline can still carry a first-five under despite some key-hitter name value; 톨허스트 held 삼성 scoreless over six innings.

## 2026-06-30 Postgame Calibration

Merged into `main.md`:

- Stricter dominant-strikeout starter gate inside K/BB Command Suppression Override.
- Tiny-sample pitch/velocity response overpromotion guard inside Pitch/Velocity Contact-to-Damage Split.
- One-team over second-offense floor guard inside One-Team Over Contribution Floor.
- Mixed-collapse starter exception inside favorite `-1.5` strict gate, so volatile WHIP/BB/HR starters can still support separation when the favorite has connected damage and bullpen protection.
- Postgame miss classes and next-slate calibration rules for tiny-sample response overpromotion, one-team over second-offense floor overread, and volatile starter separation underweighting.

Reason:

- 2026-06-30 LG-키움 showed that a strong pitch/velocity response and hot right-handed-pitcher cycle can be neutralized by a dominant strikeout starter; 안우진 held LG scoreless with 11 strikeouts, so contact AVG alone should not create top side, `-1.5`, first-five side, or over confidence.
- 2026-06-30 LG-키움 also showed that one tiny-sample response hitter can inflate top-six matchup averages; those edges now require a second connected hitter, damage support, or lower-order extension before moving a market into the top five.
- 2026-06-30 롯데-두산 showed that an over can miss even when one starter allows five runs if the second offense produces hit volume without run conversion; 롯데 had eight hits and zero runs, so one-starter-collapse overs need a verified second-offense scoring floor.
- 2026-06-30 SSG-KIA showed that modest confirmed-lineup pitch/velocity AVG should not erase a mixed-collapse starter fade; 김건우's WHIP/BB/HR profile produced a 10-3 KIA separation win, so favorite `-1.5` should not be downgraded mechanically when the vulnerable starter has a live early-exit collapse path.

## 2026-07-04 Postgame Calibration

Merged into `main.md`:

- Recent-cycle crash side guard inside Lineup Scoring Power, so a team with both recent 1-week and 3-day integrated cycle decline cannot stay high in moneyline or handicap priority only because of starter name value.
- Plus-handicap traffic-to-cover conversion trigger inside the existing plus-handicap starter-collapse/conversion gates.
- Over review split for `traffic creation`, `scoreboard conversion`, and `line gap`, preserving correct traffic reads while adjusting only the conversion subcheck.
- Postgame miss classes for `recent-cycle crash side underweighted` and `plus-handicap traffic-to-cover conversion overread`.

Reason:

- 2026-07-04 롯데-KT showed that KT's sharp recent batting-cycle decline should have capped KT moneyline confidence despite the starter edge; KT produced only three hits and one run while committing three errors.
- 2026-07-04 한화-LG showed that a hot underdog cycle and real traffic are not enough for `+1.5` when the selected underdog falls into an early multi-run deficit and loses run conversion through GDP and isolated scoring.
- 2026-07-04 한화-LG also showed that an over miss with heavy traffic should not automatically weaken the traffic model; the correction belongs in the conversion layer, especially GDP, stranded traffic, and extra-base density.
- 2026-07-04 삼성-SSG confirmed that strong connected damage and pitch/velocity fit can still support same-side moneyline plus `-1.5`; no new duplicate side layer was added.
