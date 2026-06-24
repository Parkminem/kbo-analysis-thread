# Merge Log

## 2026-06-25 Visual Baseball Snapshot Cache

Merged into `main.md`:

- Visual Baseball data should be cached by game date and analysis phase.
- The final pregame analysis must preserve the Visual Baseball `final` snapshot timestamp.
- Postgame review should grade against the pregame `final` snapshot, not a later refetch.

Reason:

- This speeds up lineup-confirmed analysis and prevents look-ahead data drift during review.
- Visual Baseball response values can change after later games or data correction, so the model needs the exact pregame data context.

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
