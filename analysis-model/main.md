# KBO Analysis Model Main

Updated: 2026-07-09
Status: active

## Non-Negotiable Rules

- Odds never influence win/loss, handicap, or U/O prediction.
- Betman, OddsPortal, and Totocan are used only to obtain market 기준점 and available market shapes. Odds, payout level, and line movement never influence the prediction.
- Market favorite/underdog role can be used only as a product-suitability filter for handicap recommendations. It cannot upgrade or downgrade the model's win/loss, handicap, or U/O grade.
- Market-source-only refresh lock: when a rerun changes only Betman/OddsPortal/Totocan data and no baseball layer changed, preserve the previous model grades and integrated priority order except for product availability, exact 기준점 correction, favorite `+1.5` product errors, or a previously conditional market becoming confirmed.
- Minimize browser automation during analysis. Prefer official APIs, public data endpoints, direct HTTP requests, and local files; use an authenticated browser only when no practical alternative exists, such as obtaining authenticated market 기준점.
- Full-game handicap analysis is always fixed at `±1.5`. Ignore full-game `±2.5` handicap completely; do not use it as a substitute, conditional note, or priority-list input.
- Every analysis must include a pitch/velocity response table, full-game win/loss, full-game `±1.5` handicap, full-game U/O, 5-inning win/loss, 5-inning handicap, 5-inning U/O, and an integrated priority list.
- The pitch/velocity response table must use measured batter pitch-type AVG and velocity-band AVG from Visual Baseball or an equivalent measured source. If these measured values are not fetched, do not present the analysis as final.
- Starter pitch mix and pitch velocity should use Visual Baseball as the primary source when available; use Naver preview only as confirmation or fallback when Visual Baseball starter mix is unavailable.
- Starter identity must be locked by game-specific player ID before pitch/velocity scoring. Never merge players by name only; if a team has same-name players, use Naver game pCode or another game-specific source to identify the actual starter, then fetch that exact Visual Baseball profile.
- When Visual Baseball has the actual starter profile, calculate batter response from the starter's full measured pitch mix, not only the top-three pitch list shown in a preview. Use Naver top-three pitch mix only as fallback or discrepancy check.
- Every game review must include an explicit bullpen path: expected starter length, first bridge/long-relief risk, late bullpen stability, and how that changes win/loss, handicap, and U/O.
- `Top six` always means batting-order positions 1 through 6, not the six hitters with the highest batting average.
- If a module or subcheck lacks data, mark it as `미확보` or `약반영`; never silently omit it.
- U/O, win/loss, and handicap analysis must separate traffic creation from scoreboard run conversion. A traffic read can be right even when the final market pick misses.
- Opponent-starter handedness batting cycle is starter-segment evidence. Use it strongly for 5-inning and starter matchups, but do not carry it unchanged into full-game sides or totals after the bullpen path matters.
- If the 5-inning edge is cleaner than the full-game edge because of bullpen conversion risk, rank the 5-inning market or a cleaner U/O above the full-game side or handicap unless bullpen protection passes.
- When the cleanest total read comes from one team's own starter or bullpen collapse, do not rank that same team's moneyline or handicap unless its offense has an independent scoring floor and its remaining bullpen path can still protect a close game.
- Model modules or subchecks can only be changed when explicitly approved.

## Fixed Module Order

The original 50 checks are preserved as subchecks inside 10 modules. Evaluate modules in this order.

### 1. Data Status and Inputs

- Confirmed-lineup delta, lower-third extension, and weak bottom-order risk. (former layer 28)
- Missing-lineup confidence cap. (former layer 29)
- Mark unavailable or weakly supported data as `미확보` or `약반영`.
- Cache Visual Baseball data by game date and analysis phase. The final analysis must record the Visual Baseball `final` snapshot time, and postgame review must grade the pick against that pregame `final` snapshot rather than a later refetch.
- Obtain U/O 기준점 from Betman first for both full-game and 5-inning totals when available. Use Totocan as backup. Use OddsPortal primarily to confirm full-game `±1.5` handicap availability and market shape. Never use odds, payout level, or line movement to alter the prediction.
- If only market-source data is refreshed after an analysis, do not re-score side, handicap, or U/O from scratch. Keep the existing baseball-grade order, then apply only:
  - remove markets that do not match the active standard, such as full-game `±2.5`;
  - confirm a market that was already marked conditional because the exact `±1.5` product was not yet verified;
  - correct team/product mapping errors, including market-favorite `+1.5`;
  - update displayed 기준점 or odds labels without moving the pick.
- A side-to-handicap switch, such as favorite moneyline to underdog `+1.5`, is allowed only during a full baseball re-analysis or when the prior review already flagged that handicap as the cleaner conditional market. The switch must be justified by model layers such as projected margin, underdog scoring floor, favorite separation weakness, and bullpen path; odds cannot be part of that justification.

### 2. Starter Stability and Collapse Risk

- Starter role classification, expected innings, and early bullpen intervention risk. (former layers 1-3)
- Starter ERA, WHIP, BB, hits allowed, and recent run suppression. (former layer 4)
- WHIP type and pitcher damage subtype: walk-heavy, hit-heavy, hard-contact/HR, or mixed. (former layers 5-6)
- Hit-heavy collapse without walks, WHIP 2.0+ forced risk, and WHIP 1.70+ collapse watch. (former layers 7, 10-11)
- No-walk hit-heavy collapse check: low BB totals cannot protect a starter when hit volume, contact-chain pressure, or recent opponent surge can create a big inning.
- Short or role-uncertain starter sample confidence cap.
- Short-sample starter side cap: do not convert a hot batting cycle into a top side or handicap against a short-sample starter unless starter command/damage risk and bullpen bridge weakness also confirm it.
- Short-sample starter survival offset: if the opponent lineup has weak pitch/velocity response, low damage density, or GDP/runner-drag risk, treat the short-sample starter as two-way variance instead of an automatic fade.
- Starter stability overtrust guard: season ERA/WHIP cannot override confirmed-lineup damage, HR, and current-form risk.
- Stable starter survival suppression: a 6-7 inning survival path can cap opponent scoring even when pitch/velocity AVG is decent, especially when the opponent lower third cannot extend innings.
- Bad opponent-history fade guard: do not fade a starter only from a poor prior opponent split when current K/BB, HR suppression, workload, and confirmed-lineup conversion point to a 5+ inning survival path.
- Top-six cluster override: a strong confirmed batting-order 1-6 response can cancel stable-starter suppression when it is connected by OBP, speed, or run-conversion paths.
- Low-response starter collapse exception: weak lineup-wide pitch/velocity AVG does not erase starter WHIP, BB, HR, or short-sample collapse risk when the opponent has enough confirmed damage bats.
- K/BB command suppression override. (former layer 22)

### 3. Pitch and Velocity Matchup

- Pitcher hand and batter-side matchup. (former layer 16)
- Pitcher primary pitch mix and velocity. (former layer 17)
- Starter pitch mix source priority: Visual Baseball first, Naver preview second, manual/other measured source third; mark source and discrepancies when possible.
- Same-name starter guard: confirm player ID before applying starter pitch mix, recent appearances, bullpen usage, or fatigue. If ID confirmation fails, cap the matchup and mark `동명이인 확인 필요`.
- Batter measured pitch/velocity response. (former layer 18)
- Pitch-matchup distribution: lineup-wide edge vs 1-2 hitter concentration. (former layer 19)
- Pitch/velocity concentration and dispersion check: top-six averages must show breadth, not only one or two extreme hitters.
- Missing starter-mix variance cap: missing pitch mix is not an automatic opponent scoring upgrade; it caps both suppression and collapse confidence.
- Sample-size adjustment: PA < 30 neutral/variable, PA 30-60 weak, PA >= 60 normal. (former layer 20)
- Pitch-matchup overconfidence prevention. (former layer 21)
- Split pitch/velocity response into contact fit and damage/run-conversion fit before using it for side, handicap, or total.
- Do not convert handedness or pitch-response edge into a moneyline pick until the edge has run-conversion support.
- Top-order pitch matchup weighting, where `top six` means batting-order positions 1-6. (former layer 25)

### 4. Lineup Scoring Power

- Season AVG/SLG/OPS. (former layer 23)
- Batting cycle: season -> recent 30 days -> recent 2 weeks -> recent 1 week -> recent 3 days. (former layer 24)
- Opponent-starter handedness cycle vs integrated cycle split: use pitcher-hand cycle for starter/5-inning reads, then use integrated cycle and bullpen handedness for full-game conversion.
- Key-hitter batting cycle split: for the hitters driving the pitch/velocity edge, check the same cycle separately from the team average.
- Recent-cycle crash side guard: when both the recent 1-week and recent 3-day integrated OPS are at least `.080` below the season or 30-day baseline, or when recent 1-week OPS is below `.700` and recent 3-day OPS is below `.650`, do not let starter name value or season-side strength keep that team high in moneyline or handicap priority. Do not activate this cap when two or more key hitters have current damage cycles or the opponent starter has an independent collapse path. This is a market-specific confidence cap, not a duplicate batting-cycle penalty.
- Recent-cycle surge under-break guard: when the opponent's recent 1-week or 3-day OPS/R/G materially rises above its season baseline, use it as a volatility and under-break trigger if the opposing starter also has hit-heavy, command, HR, short-hook, defense, or bridge-bullpen risk. This is not a second batting-cycle bonus; it only prevents starter reputation or a high total from suppressing the live scoring path.
- Recent team-cycle side transfer cap: a hot team cycle cannot outrank confirmed top-six damage density, opposing-starter HR risk, and the opponent's separation path when choosing moneyline or `±1.5`.
- Batting-order run impact. (former layer 26)
- Confirmed power-insertion total path. (former layer 30)

### 5. On-Base and Run Conversion

- Team BB count/rank and OBP tendency. (former layer 12)
- BB matchup: pitcher walk risk vs team walk-taking ability. (former layer 13)
- BB/OBP to run-conversion ability. (former layer 14)
- GDP/run-conversion suppression risk. (former layer 15)
- Over run-conversion gate. (former layer 27)
- Low-total over conversion gate for totals of 7.5 or lower.
- Low-total under solo-break audit for totals of 7.5 or lower: before ranking the under, check whether either offense can reach 6+ runs by itself through starter BB/HR risk, speed pressure, errors, or weak bridge bullpen.
- Hit-volume to run-conversion split: high hits or AVG do not automatically mean side, handicap, or over support.
- Traffic creation vs scoreboard conversion split: separate baserunner pressure from actual scoring conversion before grading U/O, side, and handicap confidence.
- Score conversion score: extra-base density, HR/SLG distribution, lineup adjacency, GDP/runner drag, starter damage subtype, and bullpen conversion path.
- Plus-handicap run-conversion gate: underdog `+1.5` needs a credible scoring floor, not only pitch/velocity contact AVG.
- Favorite `+1.5` is not an eligible integrated-priority recommendation. When the selected side is the market favorite, evaluate moneyline or `-1.5`; when the selected side is the market underdog, evaluate moneyline or `+1.5`.
- Plus-handicap vs over-script conflict: when the same underdog starter or bridge collapse is the main reason for an over, do not rank that underdog `+1.5` unless starter survival and a 3-run floor independently pass.
- Plus-handicap opponent separation audit: before ranking underdog `+1.5`, check whether the favorite has a compressed HR/extra-base path that can win by 2+ even without high traffic.
- Speed, steal pressure, catcher control, and lower-order run conversion.

### 6. Bullpen and Defense

- Previous-game bullpen usage and high-leverage bullpen availability. (former layers 31-32)
- Named reliever availability check: before full-game side, handicap, or U/O outputs, read the last two games' pitcher box scores and mark high-leverage relievers with back-to-back appearances, 25+ pitches yesterday, or three appearances in four days as limited or unavailable.
- Bullpen role-tier split: separate core high-leverage arms from bridge, middle, long-relief, and low-leverage relievers before applying usage or damage weight.
- Blowout-script bullpen exposure: full-game unders must check whether an early 4+ run margin can expose Tier C/D or low-trust relievers late, even when Tier A/B arms are rested.
- Bullpen stress carryover from previous-day blowouts, heavy middle-relief exposure, or late collapses.
- Bullpen stress quality split: previous-day damage is separated from today's starter-length path and available bridge quality before upgrading an over.
- Bullpen-to-over timing gate: bullpen stress supports full-game over only when today's starter path is likely to expose the stressed roles early enough; if the starter can cover six innings with command or K/ground-ball escape tools, keep bullpen stress as side-protection risk before using it as a total upgrade.
- Bridge-bullpen handicap veto: weak middle relief after a short or traffic-heavy start can block that team's `+1.5`.
- First-five lead protection gate: a projected 5-inning leader must have a usable sixth-to-eighth bullpen path before its full-game side or `-1.5` can rank high.
- Tier A/B depletion cover gate: when a team's core or bridge relievers are limited and likely to decide the sixth through ninth innings, downgrade that team's full-game side and block its `+1.5` unless the starter projects deep enough to avoid the depleted bridge.
- Alternative bullpen quality after early starter exit. (former layer 33)
- Bullpen stability and win/loss conversion risk. (former layer 34)
- Bullpen and defense big-inning risk. (former layer 35)
- Late bullpen risk for full-game unders. (former layer 36)
- Bullpen BB risk, defense/error risk, and late baserunning pressure. (former layers 37-38)

### 7. Ballpark and Weather

- Weather and ballpark. (former layer 42)
- Outdoor cancellation/interruption risk. (former layer 43)

### 8. Game Script and Total Guardrails

- U/O conviction score: line gap, scoring paths, bullpen path, 5-inning/full-game alignment, and park/weather.
- High-total over recheck: totals of 10.5+ can still be playable when both top-six groups and both starters support run pressure.
- Asymmetric high-total over recheck: high totals can remain playable when one starter has a 7+ run collapse path and the other offense has a modest 2-3 run floor, even if the game is not a balanced two-offense over.
- High-total pass guard: totals of 10.5+ should not be erased solely by the number when one starter has a live 7+ run allowance path through hit-heavy traffic, errors, lower-order extension, or weak middle relief.
- HR/SLG under veto and multi-HR starter side trap. (former layers 8-9)
- Early-collapse total priority over handicap. (former layer 39)
- Previous-game slugfest reset. (former layer 40)
- Game-tempo contagion after starter collapse. (former layer 41)
- Strong-starter under opponent resistance check.
- Favorite one-team under break audit: an under is downgraded when the favored offense has a realistic 7+ run path even if the opponent is suppressed.
- One-team under break can come from either side, not only the favorite. Before ranking a full-game under, check whether either offense has a realistic 7+ run path through current cycle, hit-heavy starter collapse, errors, speed, lower-order extension, or exposed middle relief.
- Low-total one-team under break audit: totals of 7.5 or lower require a stricter check for one offense reaching 6-7 runs; a cold opponent offense is not enough for a top under if the leading offense has a solo break path.
- Low-total one-team over add-on check: a 7.5 full-game over needs either a second-offense scoring floor or a late add-on path from the leading offense; a one-team 6-7 run early burst may fit 5-inning over better than full-game over.
- Apply high-total under veto and other U/O guardrails from the detailed adjustments below.

### 9. First-Five Judgment

- 5-inning win/loss. (former layer 44)
- First-five starter survival check. (former layer 45)
- 5-inning handicap judgment.
- 5-inning U/O 기준점 and pick. (former layer 48)
- 5-inning over strict gate: a 5.5+ first-five over needs early starter damage, not only full-game offensive quality.
- 5-inning over/full-game over split: bullpen-collapse evidence can support full-game over only; it cannot raise first-five over unless the starter and confirmed top-six conversion also support early scoring.
- 5-inning under HR/SLG concentration gate: low lineup-wide pitch/velocity AVG cannot create a top first-five under when one lineup has three or more credible HR/SLG bats against a starter with HR or hard-contact risk.
- 5-inning under one-starter break gate: first-five under needs both starters to avoid an early 4+ run inning; one clear hit-heavy, BB/HBP, or short-hook starter can block a top first-five under even when the full-game under remains playable.
- First-five strong-starter resistance cap: do not rank a 5-inning side high behind a strong starter when the opponent top six has broad pitch/velocity resistance.

### 10. Full-Game Judgment and Priority

- Starter edge to full-game split. (former layer 46)
- Close-game `±1.5` handicap priority. (former layer 47)
- Favorite `-1.5` strict gate and backdoor-cover risk.
- Clustered-contact cover risk: opponent top-six contact pressure can block favorite `-1.5` even without a clear HR path.
- Side and handicap run-conversion split: moneyline needs a scoring-conversion edge, `-1.5` needs separation conversion, and `+1.5` needs a credible scoring floor.
- Plus-handicap starter-collapse veto: a close-game `+1.5` script is blocked when that team's starter has a live 6+ run allowance path through hits plus walks/HBP, early pitch stress, or weak bridge exposure.
- Same-side safer handicap check applies only to a selected underdog side. When an underdog moneyline is playable but the game remains close or starter variance is high, evaluate that same team's `+1.5` before the moneyline in the integrated list.
- First-five to full-game priority split: do not rank a full-game side above a matching 5-inning side or cleaner total when the full-game case depends on an unprotected bullpen handoff.
- First-five under precedence: if the run-suppression read is starter-driven but the full-game bullpen path is unstable, rank 5-inning under above full-game under and remove same-team side or `+1.5` cover plays that rely on the depleted bullpen.
- Full-game win/loss. (former layer 49)
- Full-game `±1.5` handicap judgment.
- Full-game U/O 기준점 and pick. (former layer 50)
- Integrated priority across win/loss, `±1.5` handicap, and U/O, with same-side side/handicap allowed and opposite-side side/handicap conflict banned.
- Verified U/O priority boost: a fully validated total can rank above side or handicap when its evidence is cleaner.
- 9.5+ over starter-survival veto: a high total needs at least one early-collapse or forced-bullpen path; if both starters have 6+ inning K/BB survival paths, cap the over even when pitch/velocity AVG is attractive.

## Weighting and Duplication Rules

- Each evidence item receives weight only once, inside its owning module.
- Detailed adjustments are subchecks, not additional independent layers.
- Vetoes, traps, caps, and guardrails can block or downgrade a recommendation, but they do not add a second positive or negative weight for the same evidence.
- A starter collapse signal can affect side, handicap, and total outputs, but the underlying starter evidence is scored once in Module 2.
- Confirmed-lineup information is registered in Module 1, then used by later modules without being counted again as a separate lineup bonus.
- Run-conversion gates are confidence controls, not automatic over bans, unless a specific rule says to mark the market `패스`.
- When an over miss has strong traffic evidence, preserve the traffic score and adjust only the conversion layer.
- When a conversion gate downgrades an over that later wins through sustained traffic, review whether the conversion gate was too strict before lowering the traffic model.
- For side and handicap misses, adjust the market-specific conversion layer first before weakening the underlying traffic read.

## Run-Conversion Data Source Map

Use stable public data first and browser automation only when a source cannot be reached directly.

| Subcheck | Primary Data | Derived Use |
|---|---|---|
| Pitch/velocity response | Visual Baseball measured batter pitch-type AVG, velocity-band AVG, starter pitch mix, and average velocity | Traffic creation, contact fit, starter mix fit |
| Extra-base and HR density | KBO hitter basic records: 2B, 3B, HR, TB, AB, PA | Damage fit, top-six power density, ISO proxy |
| OBP/SLG/OPS/RISP/GDP | KBO hitter detail records | Conversion fit, GDP drag, runners-in-scoring-position risk |
| Speed and runner drag | KBO runner records: SBA, SB, CS, SB%, OOB, PKO | Singles-to-runs conversion, late pressure, run-erasing risk |
| Starter subtype | KBO pitcher records: IP, H, HR, BB, HBP, SO, WHIP, QS and pitch count indicators | Hit-heavy, walk-heavy, HR/hard-contact, or traffic-survival profile |
| Lineup adjacency | Confirmed batting order plus player OBP, SLG, ISO proxy, GDP, and speed data | Whether good responders are connected or isolated |
| Bullpen conversion | Recent box scores, bullpen usage, bridge role quality, BB/HR profile, and inherited-traffic proxy | Late add-on path or traffic-suppression path |
| Market 기준점 | Betman first for full-game and 5-inning U/O; OddsPortal for full-game `±1.5` market-shape confirmation; Totocan as backup | Determines which `±1.5` handicap and U/O 기준점 can be reviewed; odds are excluded from prediction; market-only refreshes cannot re-rank picks except for product availability or mapping correction |

## Required Output Format

1. `구종/구속 대응표`
   - Show each game, team, opposing starter, opposing starter's primary pitch mix and velocity bands, lineup-wide response, batting-order 1-6 response, key hitters, sample/data status, and a short interpretation.
   - In every response table, write the starter's pitch mix next to the starter name, such as `타카다 (포심 145km/135-150km, 슬라이더 131km/120-135km, 투심 142km/135-150km)`.
   - Do not use the tilde character in velocity-band labels because some renderers treat it as strikethrough. Write bands as `120km 이하`, `120-135km`, `135-150km`, and `150km 이상`.
   - Use numeric response metrics instead of `상/중/하` labels. Prefer pitch/velocity AVG, SLG, OPS, HR/extra-base indicators, and PA/sample size when available.
   - If exact pitch/velocity response data is unavailable, mark the numeric fields as `미확보` or `약반영`; do not invent tier labels as a substitute.
   - Flag tiny-sample key hitters as `소표본 약반영`. Do not let a tiny-sample pitch/velocity AVG drive the team average, top-six average, or key-hitter interpretation without that note.
   - Always include measured pitch-type AVG and velocity-band AVG for the confirmed lineup and batting-order positions 1-6. If a starter has no measured pitch mix, state that the matchup cannot be fully scored.
2. `전경기 리뷰`
   - Review full-game win/loss, full-game `±1.5` handicap, full-game U/O, 5-inning win/loss, 5-inning handicap, 5-inning U/O, and score projection.
   - Include a separate bullpen note for every game. Do not bury bullpen inside starter or total comments.
   - The bullpen note must state whether the bullpen path supports, weakens, or blocks the side/handicap/U/O recommendation, and must list name-level role tiers and availability flags such as core high-leverage, bridge, middle/long, back-to-back use, 25+ pitches yesterday, or likely high-leverage unavailability.
   - Include a side/handicap conversion note for every game: which team has the traffic edge, which team has the run-conversion edge, whether the projected favorite can separate, and whether the underdog has a credible 3-run floor.
   - Include a separate U/O validation note for every game: market total line, projected score/total, line gap, over path, under break risk, bullpen direction, and whether 5-inning U/O agrees with full-game U/O.
   - The U/O validation note must separately state `출루 생성` and `득점 변환` so a traffic-heavy miss is not treated as a generic over failure.
3. `승패/핸디/언오버 통합 우선순위`
   - Rank all eligible markets together. Use `±1.5` for full-game handicap and never let odds determine the predicted side.
   - If the current request only adds or corrects market-source data, keep the previous baseball-model priority order. Move a pick only when the previous output used an unavailable product, an incorrect line, a favorite `+1.5`, or a market that was explicitly conditional on exact `±1.5` availability.
   - Do not rank market-favorite `+1.5` in the integrated priority list. If the model side is the favorite, rank moneyline or `-1.5` only when they pass; if the model side is the underdog, rank moneyline or `+1.5` only when they pass.
   - The final integrated priority list may include a total pick and side/handicap picks from the same game when they have independent support.
   - Same-direction side/handicap may both be ranked when both pass their gates, such as `A 승` and `A -1.5`.
   - Do not list opposite-direction side/handicap positions from the same game, such as `A 승` and `B +1.5`. Choose the better side/handicap market and leave the other inside the game review.
   - Do not bury a verified U/O pick below weaker side or handicap picks. If the U/O conviction is cleaner than the side market, rank the U/O higher.

## Current Adjustments

### WHIP 2.0+ Forced Risk

If a starter has WHIP 2.0+, raise opponent scoring risk even if the opponent has weak pitch-matchup numbers or low BB rank.

Before converting WHIP 2.0+ risk into a strong opponent side or over pick, check neutralizers:

- Recent start quality or visible command rebound.
- K/whiff profile that can escape traffic.
- Opponent lineup connectivity across the top six.
- Ballpark or weather that suppresses scoring.
- Opponent GDP/run-conversion weakness.

If at least two neutralizers are present, keep the starter as a risk alert, but cap U/O confidence at `패스 또는 오버 약` or `패스` unless the confirmed lineup and bullpen path both support scoring.

### WHIP 1.70+ Collapse Watch

WHIP 1.70+ is not automatically the same as WHIP 2.0+, but it must trigger a collapse watch before team BB offsets or weak-bottom-lineup offsets are applied.

Escalate the opponent scoring and early-exit risk when at least two of these are true:

- WHIP >= 1.70.
- Hits and walks are both elevated, not only one category.
- The starter has a short or volatile sample.
- K/command profile does not show a clear escape tool.
- The confirmed opponent lineup has at least four credible bats in the top six.

If this watch is active, do not let opponent low-BB tendency, weak 7-9 hitters, or a modest pitch-matchup score fully offset the starter risk. For 5-inning picks, treat the starter as a live first-five collapse path unless the opposing lineup is weak across the full top six.

### Short-Sample Starter Confidence Cap

Do not turn a volatile or role-uncertain starter into a strong side, handicap, or over signal only from ERA/WHIP.

Activate this cap when at least one is true:

- The starter has fewer than three starts in the current season role.
- The starter has fewer than 15 current-season innings in the current role.
- Most of the ERA/WHIP sample comes from relief appearances, opener usage, or emergency starts.
- The starter recently changed role, pitch count, injury status, or team usage pattern.

When active:

- Cap the opposing moneyline at `중` unless confirmed lineup strength, bullpen bridge weakness, and command/damage risk all support the same side.
- Do not grade the opposing 5-inning side stronger than `중` unless the starter has both poor command and poor contact suppression in the current role.
- Do not use one ugly season ERA alone to justify a 9.5+ over; require run-conversion support and a second scoring path.
- If the opponent batting-order 1-6 pitch/velocity response is below neutral, roughly under `.260/.260`, or the opponent has weak damage density plus GDP/runner-out risk, do not rank the short-sample starter fade as a top side or over without direct command collapse evidence from this starter's current role.
- If backing the starter's team, also cap confidence unless the starter has a clear survival path or quick-hook bridge support.
- Treat a hot opposing batting cycle as volatility first, not a side anchor. Do not rank a side or `+1.5` from that game in the top five unless the short-sample starter also shows BB/HR damage, poor escape tools, or a likely weak bridge handoff.
- When the short-sample starter has fewer than 10 current-season innings in the starting role, separate `opponent scoring volatility` from `opponent side certainty`: the risk can support a total, but do not rank both opponent moneyline and opponent `-1.5` in the top three unless the other starter also has a clean run-suppression path and the opponent lineup has conversion-backed separation.
- If the other starter has a live collapse path against the short-sample starter's team, prefer the total or pass the handicap stack; do not let the short-sample fade alone create a top side plus top handicap pair.
- If both starters are short-sample or role-uncertain, cap all side and handicap outputs at `중` and prefer U/O or pass unless one bullpen path clearly separates.

Review trigger: if a short-sample starter survives 3+ innings with 0-1 run allowed, mark the miss as a sample-cap failure rather than a pitch-matchup failure.

Review trigger: if a short-sample starter survives 5+ innings against a weak-response lineup and breaks an opponent side, opponent over, or bullpen-stress over, classify it as `short-sample starter side-stack overpromoted`.

Review trigger: if a short-sample starter collapses and flips the side or handicap, classify it as `short-sample starter volatility missed`; if the starter-backed team was ranked high mostly because the opponent's batting cycle was hot, reduce the batting-cycle-to-side transfer on the next slate.

### Low-Response Starter Collapse Exception

Weak pitch/velocity AVG is a lineup contact signal, not a full starter-risk eraser. Do not use low response AVG by itself to create an under or suppress the opponent side when the opposing starter has a live collapse shape.

Activate this exception when at least three are true:

- The starter has WHIP 1.40+ with either elevated hits, BB, HR, or HBP risk.
- The starter has a short role sample, unstable recent starts, or repeated exits before six innings.
- The confirmed opponent lineup has at least two credible HR or extra-base bats in the top six.
- The opponent has at least one lower-order or catcher damage/extension path, not only isolated top-three bats.
- The under or favorite-side case depends on the vulnerable starter allowing 0-2 runs through five innings.

When active:

- Keep the weak pitch/velocity response in the traffic score, but raise starter-driven scoring volatility by one tier.
- Do not rank a 9.5+ under in the top five unless the vulnerable starter also has K/BB suppression, ground-ball escape, and a clean bridge plan.
- For side and handicap, downgrade the vulnerable starter's team moneyline and `-1.5` first; do not automatically upgrade the opponent over unless run-conversion support also exists.
- For 5-inning markets, treat the first-five under as `조건부` unless starter survival indicators clearly offset the collapse shape.

Review trigger: if a low-response lineup scores 5+ early because the starter issues walks, allows HR, or exits before four innings, classify the miss as `low-response starter collapse missed`, not as a pitch/velocity data failure.

### Starter Stability Overtrust Guard

Do not treat strong season ERA, WHIP, or recent run suppression as a standalone side anchor.

Before using starter stability to support moneyline, `-1.5`, or under confidence, re-check whether the opponent has a current damage path that can beat the starter despite normal traffic control:

- Confirmed lineup has two or more credible HR or extra-base threats against the starter's pitch mix or velocity band.
- The opponent's recent batting cycle shows improved contact quality, not only AVG.
- The opponent's recent 1-week or 3-day R/G and OPS show a real scoring surge, and at least two key hitters from the matchup table are part of that surge.
- The starter's good surface line depends on strand rate, weak recent opponents, or low HR variance.
- The starter has a recent times-through-order drop, pitch-count uncertainty, or bullpen handoff risk.
- The projected pick depends on the starter allowing 0-1 runs through five or six innings.

If at least two are present, cap the starter-backed moneyline at `중`, downgrade favorite `-1.5` by at least one tier, and avoid using the starter as the main reason for a full-game under. Keep the starter edge in the review, but require lineup conversion and bullpen support before ranking it high.

Review trigger: if a stable starter allows 5+ earned runs or exits before six innings because the opponent's damage path connected, classify the miss as `starter stability overtrusted`, not as a generic lineup miss.

### Stable Starter Survival Suppression

When a starter has a credible 6-7 inning survival path, opponent pitch/velocity AVG must be converted more conservatively.

Activate this suppression when at least three are true:

- The starter has stable ERA/WHIP, low walk risk, and a normal workload path of 90+ pitches or 6+ innings.
- Recent outings or season profile show strikeout, ground-ball, or weak-contact escape tools.
- The opponent's pitch/velocity edge is mostly AVG/contact and not backed by multiple extra-base or HR paths.
- The opponent lower third has weak extension, low OBP, or limited pinch-hit damage.
- The starter's bullpen handoff is likely to begin after the sixth inning rather than in the middle innings.

When active:

- Cap the opponent projected runs by one tier even when lineup-wide pitch/velocity AVG is above average.
- Downgrade full-game over unless the opposing lineup has a second scoring path through bullpen stress or late HR/BB risk.
- Upgrade 5-inning under or full-game under only if the opponent's HR path and speed/defense pressure are also limited.
- Do not use this rule to erase a clear damage-supported matchup; it only suppresses contact-only or conversion-thin edges.

Review trigger: if a stable starter works 6+ innings with 0-2 runs allowed despite opponent AVG fit, classify the miss as `stable starter survival underweighted`.

### Bad Opponent-History Fade Guard

Do not fade a starter mainly because of one poor opponent-specific history line, prior head-to-head split, or a previous start against the same club. Treat that history as context, not as a scoring layer.

Activate this guard when the starter is being downgraded mostly from opponent history and at least three are true:

- Current K/BB, strikeout, or ground-ball escape profile is stable enough to survive traffic.
- Current HR allowance and extra-base damage are not showing a live collapse trend.
- Normal workload points to 5+ innings or 85+ pitches rather than an opener or short hook.
- The confirmed opponent lineup has contact AVG but limited damage density, weak lower-third extension, GDP risk, or poor run-conversion support.
- The starter's own bullpen handoff is not the main source of late scoring risk.

When active:

- Keep the bad opponent-history note in the starter review, but cap the opponent side, opponent `-1.5`, and full-game over unless current starter risk and confirmed-lineup conversion also support the fade.
- Prefer 5-inning under, starter-backed side caution, or pass over a direct opponent side stack when the opponent history is the only strong negative.
- If the opponent has a current top-six damage path or the starter's command/HR profile has worsened, deactivate this guard and score through the normal collapse rules.

Review trigger: if a starter with bad opponent history works 5+ innings with 0-2 runs allowed and breaks an opponent side, handicap, or over, classify the miss as `bad opponent-history fade overtrusted`.

### Top-Six Cluster Override

Stable starter survival suppression must be reversed when the confirmed batting-order 1-6 has a connected contact cluster that can score without home runs.

Activate this override when at least three are true:

- The opponent batting-order 1-6 pitch response is roughly `.310+`, or velocity response is roughly `.280+` with multiple table-setters.
- At least four of the opponent's top six are credible contact or OBP bats, not one isolated low-sample hitter.
- The top six contains a clear traffic chain: leadoff/on-base, two or more bat-control hitters, and at least one run converter.
- The starter's stability case depends on a 6+ inning survival path rather than dominant strikeout or ground-ball suppression.
- The projected under or favorite side depends on the opponent being capped at 0-2 runs through five innings.

When active:

- Do not use stable ERA/WHIP alone to rank the starter-backed side or under in the top five.
- Cap the starter-backed moneyline at `중` and downgrade favorite `-1.5` by at least one tier unless the favorite lineup and bullpen also pass cleanly.
- Upgrade opponent scoring pressure, `+1.5`, or first-five resistance even when the lineup has no obvious HR path.
- For U/O, treat clustered singles, walks, and speed pressure as a valid early multi-run path; do not require HR/SLG to block an under.

Review trigger: if a stable starter exits before five innings with 4+ runs allowed because the opponent top six strung together contact, classify the miss as `top-six cluster override missed`, not only `starter stability overtrusted`.

### Walk Matchup Segmentation

Do not treat all pitcher BB risk the same.

| Pitcher Type | Opponent Low-BB Team Offset |
|---|---|
| BB-only type | Strong offset |
| High BB + normal WHIP | Medium offset |
| High BB + many hits allowed | Weak offset |
| WHIP 2.0+ + high BB + many hits allowed | Almost no offset |
| Stuff-driven pitcher with temporary BB spike | Team BB tendency matters more |

### Pitcher Damage Subtype

Separate walk risk from damage risk before applying team BB offsets.

| Pitcher Risk Type | Main Read |
|---|---|
| BB-only risk | Low-BB opponent can meaningfully offset scoring risk |
| Hit-heavy risk | Team BB rank matters less; contact quality and BABIP risk matter more |
| Hard-contact/HR risk | Do not offset with opponent low-BB rank; check SLG, ISO, HR, and pitch/velocity damage |
| Mixed collapse risk | Treat as high run risk unless opponent lineup is weak across the full order |

### Hit-Heavy Collapse Without Walks

A starter can collapse through contact even when BB risk is low. Do not treat low walk totals as stability when the hit profile is dangerous.

Trigger hit-heavy collapse watch when at least two are true:

- Hits allowed are near or above 1.0 per inning.
- WHIP is 1.30+ mostly from hits rather than walks.
- The starter allows frequent barrels, extra-base hits, or clustered singles.
- The opponent confirmed lineup has at least four credible contact bats in the top seven.
- The opponent adds speed/contact pressure near the bottom order, making singles easier to convert.
- The starter's low-BB profile is being used as the main reason to protect an under or favorite side even though recent starts or season shape show frequent hit clusters.

If active, do not downgrade the opponent offense only because it was recently shut down or has low BB traits. For side picks, raise upset/underdog scoring risk. For 5-inning U/O, treat the starter as capable of a 3-5 run contact inning even with zero walks.

If the opponent also has a short-term cycle surge or speed/defense pressure, do not require HR support to block an under. A no-walk starter can still allow a crooked inning through singles, doubles, steals, errors, and pitch-count stress. Keep the contact traffic score separate from HR/SLG, but downgrade under and favorite `-1.5` confidence before downgrading the opponent offense.

Review trigger: if a starter allows 5+ runs or exits before five innings with low walks but high hit volume, classify the miss as `no-walk hit-heavy collapse missed`.

### HR/SLG Under Veto

Stable ERA/WHIP is not enough for an under when the home-run path is live.

Before taking any full-game under, check:

- Starter HR allowed and recent HR/contact trend.
- Opponent SLG/ISO and whether power is distributed across at least four lineup spots.
- Ballpark and weather carry.
- Whether the total is low enough that two swings can break it.

If the total is 7.5 or lower, two credible HR paths are enough to downgrade full-game under to `패스`. If the total is 8.5 or higher, downgrade under when both teams have either HR risk or bullpen HR/BB risk. Prefer 5-inning under only when starter HR suppression is strong on both sides.

For 5-inning unders, apply a stricter early-HR check. If either offense has three or more confirmed HR/SLG bats in the top seven and the opposing starter has HR, hard-contact, or first-inning command risk, do not rank the 5-inning under in the top three even when the lineup-wide pitch/velocity AVG is low. A cluster of solo HR can break the first-five under without requiring walks or sustained traffic.

### U/O Conviction Score

Every game must receive a separate U/O conviction read before the integrated priority list is built.

Score the total direction through seven checks:

- Line gap: projected total vs the secured full-game total. `1.5+` runs is strong, `1.0-1.4` is medium, below `1.0` is weak unless other signals are extreme.
- Traffic creation: projected baserunners from pitch/velocity contact, OBP, walks, starter WHIP, pitch-count stress, and bullpen exposure.
- Scoreboard conversion: projected runs from extra-base density, HR/SLG, lineup adjacency, GDP/runner drag, starter damage subtype, and bullpen conversion path.
- Under break-risk audit: under needs HR, bullpen BB, defensive error, speed pressure, and weather/carry risks to be limited or clearly offset.
- Pitch/velocity conversion: strong response AVG must pass damage or run-conversion checks; weak response AVG must still be checked for HR concentration.
- Bullpen direction: late bullpen path must support or at least not block the total direction.
- 5-inning/full-game alignment: a full-game total is stronger when the 5-inning total points the same way or when the bullpen clearly explains the difference.

Grade U/O conviction:

- `강`: line gap `1.5+`, at least five of seven checks support the same direction, and no major veto is active.
- `중`: line gap `1.0+`, at least four checks support the same direction, and bullpen does not block it.
- `약`: direction exists but line gap is thin, scoring path is one-sided, or bullpen/late risk is mixed.
- `패스`: line gap is thin and the checks conflict, or a veto blocks the direction.

For overs, score `traffic creation` and `scoreboard conversion` separately before assigning the final grade. High traffic with weak conversion can still be an over lean, but it should normally be `조건부` or lower priority rather than `강`.

Ranking rules:

- A `강` U/O can rank in the top three even when a side or handicap from the same game is also playable.
- A `중` U/O should rank above side/handicap picks graded only `근소` or `약`.
- If side and total both grade `중`, prefer the market with cleaner failure conditions. For example, a stable two-starter 8.5 under can outrank a moneyline that depends on late bullpen conversion.
- Do not upgrade U/O just to increase total-market volume. The priority boost applies only after the U/O conviction checks pass.
- If market total is not 확보, do not rank a full-game U/O in the top five; use only directional notes until the line is known.

Output rule: write the U/O validation note in Korean, not shorthand. Include whether the total is `검증 통과`, `조건부`, or `패스`.

### Over Path Validation

Over requires more than starter risk.

Before ranking an over above side or handicap, confirm:

- At least one starter has early traffic, HR, BB, or short-hook risk.
- The opponent can convert that risk through top-six connectivity, extra-base damage, speed, or lower-order extension.
- The second offense has a realistic contribution floor, normally 3+ runs for totals of 8.5 or higher and 4+ runs for totals of 9.5 or higher.
- Bullpen exposure creates a late add-on path rather than shutting the game down.
- Park/weather does not suppress carry enough to erase the damage path.

Before using bullpen stress as the main over reason, confirm the starter-entry timing. If the stressed bullpen is unlikely to appear before the seventh because the starter has a 6-inning survival path, downgrade the over by at least one tier and compare 5-inning U/O or side first.

If the over is mostly "one bad starter plus one strong offense," keep it below playable side markets unless the total is low or the opposing bullpen creates a second path.

### High-Total Over Recheck

Do not reject a high total only because the 기준점 is 10.5 or higher.

Re-open the over path at 10.5+ when at least four are true:

- Both teams' batting-order 1-6 pitch or velocity response is strong, roughly `.290+`, or one side is `.300+` and the other is clearly above neutral.
- Both starters have WHIP 1.40+, hit-heavy traffic, HR allowance, short-hook risk, or limited command escape.
- Both lineups have multiple traffic converters: OBP/table-setters, extra-base bats, speed pressure, or lower-order extension.
- The game projects to reach middle relief by the sixth inning or earlier on at least one side.
- Bullpen or defense introduces late add-on risk for the trailing team.
- Park/weather does not clearly suppress scoring.

If active, do not cap the over at `약` merely because the number is high. Grade it through the normal U/O conviction score and allow it to rank above side/handicap if the over has cleaner evidence. Keep it below `중` if one offense lacks a realistic 4-run path or if one starter has a strong 7-inning survival profile.

Review trigger: if a 10.5+ total goes over because both top-six groups converted starter traffic, classify the miss as `high-total over underweighted`.

### Asymmetric High-Total Over Recheck

A 10.5+ over does not always need two equal offenses. It can still be playable when one starter has a realistic 7+ run collapse path and the other offense has enough floor to add 2-3 runs.

Activate this asymmetric recheck when at least three are true:

- One starter has WHIP 1.50+, HR allowance, hit-heavy traffic, BB traffic, or poor command escape.
- The opponent has at least three confirmed damage or conversion bats, including one lower-order extension path.
- The vulnerable starter projects to hand the game to middle relief by the sixth inning or earlier after heavy traffic.
- The second offense is not dead: it has at least a 2-3 run path through contact, HR, speed, opponent errors, or the other bullpen. For totals of 10.5, a 2-run floor is enough to keep the over as `조건부` when the leading offense has an 8+ run path.
- Park/weather does not clearly suppress carry or run conversion.

When active:

- Do not delete the over only because the total is 10.5. Keep it as `조건부` or `약` unless the second offense is clearly capped at 0-1 runs.
- Keep the over below top priority unless the second offense has a realistic 4+ run path or both bullpens add late scoring risk.
- For side/handicap, treat the vulnerable starter's team as at risk of losing margin before giving that team `+1.5`.

Review trigger: if a 10.5+ total goes over mostly through one starter allowing 8+ runs while the other offense contributes 2-3 runs, classify the miss as `asymmetric high-total over underweighted`.

### Under Path Validation

Under requires an explicit break-risk check.

Before ranking an under above side or handicap, confirm:

- Both starters have survival paths through at least five innings, or one strong starter plus a stable long-relief bridge explains the early innings.
- HR/SLG paths are limited on both sides or are mostly solo-shot paths without table-setters.
- The weaker offense is realistically capped, not merely "low AVG" on the response table.
- Bullpen usage and late-inning BB/HR risk do not create an easy 3+ run inning.
- Ballpark/weather and defense do not add hidden run volatility.

If an under depends on one team staying at 0-2 runs while the favorite projects 5+ runs, mark it `조건부` or `패스` unless the weaker lineup is suppressed across both top six and lower third.

Do not use a recent team-cycle decline as the main reason to rank an under when either starter has a live one-team 5+ run allowance path. A cold or cooling offense can still be part of an under, but the under must also pass starter damage, bullpen bridge, HR/SLG, and lower-order extension checks.

Do not use a high total such as 10.5 or 11.5 as the main reason to flip from over to under when one starter has a live contact-collapse path. First ask whether either offense can reach 7+ runs by itself through hit-heavy traffic, current-cycle surge, speed/defense pressure, lower-order extension, or weak middle relief. If that path is live, mark the under `패스` or `언더 약` even if the other offense is projected below four runs.

When an under wins but the projected scoring source was wrong, keep the market result separate from model quality. For example, if the model expected Team A scoring plus Team B suppression, but Team B scored most runs and Team A was suppressed, classify the result as a correct market with a wrong scoring-source read and recalibrate side/handicap transfer.

Downgrade or pass the under when at least two are true:

- The under case leans mainly on one offense's recent month/week OPS decline.
- The opposing starter has WHIP around `1.35+`, hit-heavy traffic, BB/HBP stress, HR risk, or repeated 90+ pitch strain before the sixth.
- The supposedly cold team still has two or more top-six damage or speed/OBP conversion paths.
- The other offense has a realistic 5-6 run path by itself through starter collapse, lower-order extension, or exposed middle relief.
- The full-game total is 7.5 or 8.5 and one crooked inning by either side can break the line.
- The under requires a strong or stable starter to suppress a team whose recent 1-week or 3-day scoring cycle has surged and whose best matchup hitters are connected in the batting order.

Review trigger: if an under misses because one starter allows 5+ runs while the opponent offense was correctly capped, classify it as `team-cycle under overtrusted`.

### Favorite One-Team Under Break Audit

A full-game under can fail even when the weaker offense is correctly suppressed. Before ranking an under, check whether the favored offense can break the total almost by itself.

Activate this audit when at least three are true:

- The favored lineup has a realistic 6+ run projection through confirmed top-six response, power insertion, or recent run conversion.
- The opposing starter has short-sample risk, WHIP/BB traffic, HR allowance, or a likely 90+ pitch stress path before the seventh inning.
- The opposing first bridge or middle relief is recently damaged, overused, walk-prone, or lacks clean role separation.
- The favored lineup has multiple extra-base or HR candidates, including catcher/lower-order damage that can extend scoring beyond the core bats.
- The full-game total is 9.5 or higher and the under case relies mostly on the underdog scoring 0-2 runs.

When active:

- Do not rank the under above the favored side unless the favored offense is also capped around 5 runs.
- Downgrade `언더 중` to `언더 약` or `패스` when a 7+ run favorite path is live.
- For 5-inning U/O, separate starter-only suppression from full-game bullpen exposure; a 5-inning under can be playable while the full-game under is blocked.
- In the review, explicitly state the favorite's one-team break path, such as starter HR risk, bullpen bridge risk, or lower-order HR extension.

Review trigger: if an under misses because the favored team scores 7+ while the opponent scores 0-2, classify the miss as `favorite one-team under break missed`.

### Non-Favorite One-Team Under Break Audit

The favorite-only audit does not cover games where the underdog or lower-projected team owns the live collapse path. Apply this as part of Under Path Validation, not as a separate scoring layer.

Activate this audit when at least three are true:

- The lower-projected team has a recent 1-week or 3-day OPS/R/G surge that is not purely one-game noise.
- The opposing starter has hit-heavy traffic, short-hook, command, HR, or times-through-order risk even if his season ERA/WHIP is strong.
- The lower-projected lineup has at least four contact/OBP bats in the top seven, a speed path, or lower-order extension.
- The opposing defense, catcher, or bullpen bridge can turn singles into a crooked inning through errors, steals, wild pitches, or low-trust middle relief.
- The under case depends on that team staying below 4 runs while the other offense is projected around 4-6 runs.

When active:

- Downgrade full-game under before downgrading the lower-projected offense.
- Keep moneyline and handicap separate: the underdog scoring path can kill the under without making the underdog moneyline a top pick unless its own pitching/bullpen path also passes.
- For 5-inning U/O, check whether the same contact-collapse path appears before the starter's expected exit; if not, prefer full-game pass or late-over risk rather than forcing a first-five over.

Review trigger: if a lower-projected team scores 7+ and breaks a high-total under while the favorite side also fails, classify the miss as `non-favorite one-team under break missed`.

### Low-Total Under Solo-Break Audit

For totals of 7.5 or lower, do not treat a weak or cold opponent offense as enough for a strong under. A single offense can break a low total by scoring 6-7 runs.

Before ranking a low-total under in the top five, confirm all of these:

- Both starters have credible 5+ inning survival paths, or the first bridge relievers are stable enough to prevent a solo scoring burst.
- Neither lineup has a clear 6+ run path from top-six connectivity, speed pressure, clustered contact, or lower-order extension.
- The vulnerable starter does not combine BB traffic with HR/hard-contact risk.
- The likely middle-relief path does not include low-trust Tier C/D arms before the seventh inning.
- The under does not depend on one offense being capped at 1 run while the other still has a 5-6 run path.

If any two fail, downgrade the low-total under by at least one tier and keep it out of the top five. Prefer side/handicap or pass unless the line gap remains very clear.

Review trigger: if a 7.5-or-lower under misses because one team scores 6+ while the other offense stays suppressed, classify it as `low-total under solo-break missed`.

### Multi-HR Starter Side Trap

Good ERA/WHIP does not fully protect a side or 5-inning pick when the starter has a live multi-home-run path.

Before making a strong side or 5-inning side pick on a stable starter, downgrade confidence when at least two are true:

- The starter has recent HR allowance, elevated HR/9, or a pitch shape that is vulnerable to pulled fly balls.
- The opponent confirmed lineup has at least three credible power bats or two power bats with strong table-setters ahead of them.
- The ballpark/weather does not suppress carry.
- The projected edge depends on the starter allowing 0-1 runs through five.
- The opponent's best power bats match the starter's primary pitch or velocity band.

If active, keep under/side analysis separate: the game can still stay under while the favorite side or 5-inning side fails because two swings created all of the damage. Downgrade strong side to `근소` or `패스` unless the favorite has enough lineup connectivity to answer the HR damage.

### Low-AVG HR Path Side Trap

Low measured pitch/velocity AVG does not erase a team's upset or cover path when its damage is concentrated in home-run bats.

Activate this trap when at least two are true:

- The team has low lineup-wide pitch/velocity AVG but at least two credible HR or high-SLG hitters in the confirmed lineup.
- The likely HR bats match one of the starter's primary pitches, velocity bands, or recent HR-allowed pattern.
- Table-setters in front of the HR bats have enough OBP, speed, or contact to make one swing worth multiple runs.
- The opponent side or `-1.5` depends on the low-AVG team being held to 0-2 runs.
- Ballpark/weather and bullpen bridge do not clearly suppress carry.

When active, keep the low-AVG team below the opponent in pure contact scoring, but downgrade the opponent moneyline by one confidence tier if the side is already close and remove opponent `-1.5` from top priority unless the favorite has a clear 5+ run path plus stable bullpen conversion. For U/O, separate HR volatility from sustained scoring: a low-AVG HR path can break a side or handicap without creating a strong over.

Review trigger: if a low-response team wins or covers through one or two home runs, classify the miss as `low-AVG HR path missed`.

### HR Risk Needs Run-Conversion Support

Do not convert pitcher HR risk into an over by itself.

Before upgrading an over because a starter allows home runs, confirm at least two of these:

- The opponent has multiple credible power bats in the confirmed lineup.
- The likely power bats are not isolated behind weak OBP hitters.
- The team has recent run-conversion support, not only empty hits.
- The opponent's bottom order or bench can extend innings after a solo HR.
- The opposing starter/bullpen also creates a second scoring path.

If the HR path is mostly one or two solo-shot candidates and the lineup has poor conversion traits, keep the side risk but downgrade U/O to `패스` or `약반영`.

### Early Exit and Alternative Bullpen

For unders, starter stability is not enough. If early exit risk is high and the replacement bullpen is weak, downgrade under confidence.

### Bridge-Bullpen Handicap Veto

A team can lose the `+1.5` cover after the starter technically survives if the starter hands off traffic, pitch-count stress, or a close deficit to a weak bridge.

Activate this veto when at least three are true:

- The starter projects for fewer than six innings, or has a likely 85-100 pitch stress path by the fifth.
- The starter has BB traffic, HBP risk, or repeated deep counts even if earned runs are temporarily limited.
- The first bridge or middle relief group has recent multi-run damage, high walk risk, or unclear leverage quality.
- The opponent lineup has enough depth or lower-order extension to punish the first bridge, not only the starter.
- The `+1.5` pick depends on the underdog staying within one run after the sixth inning.

When active:

- Remove that team's `+1.5` from top priority unless its offense has a clear 5+ run answer path.
- Upgrade the opponent `-1.5` only if the opponent lineup and late bullpen also pass their own gates; otherwise prefer the total or moneyline.
- Upgrade full-game over or late-over risk when the bridge weakness creates a second scoring wave after a quiet start.
- Keep 5-inning and full-game judgments separate: the starter may protect the first five while the full-game handicap fails.

Review trigger: if a team loses the cover because middle relief allows 3+ runs after the starter exits around the fifth or sixth, classify the miss as `bridge-bullpen handicap veto missed`.

### Managed Starter 5-Inning Exposure

For 5-inning picks, do not assume a strong starter will cover the full first five.

Treat the first five as starter plus bridge-bullpen exposure when any of these are present:

- Return from injury, recent long layoff, or early-season ramp-up.
- Recent pitch-count cap or repeated exits before 5 innings.
- Team has incentive to manage workload even if the starter is effective.
- Starter has premium stuff but uncertain stamina.

If managed exposure is active, reduce 5-inning win/loss confidence that depends only on the starter edge. For 5-inning U/O, include the first bridge reliever path before taking an under or rejecting an opponent scoring route.

### First-Five Starter Survival Check

A risky starter is not always an early loser. Before taking a 5-inning side against a starter with WHIP, hit, BB, or HR risk, check whether the starter can survive through five.

Survival indicators:

- Recent starts show 5+ inning workload even with traffic.
- K/command or ground-ball profile can escape jams.
- Opponent has weak run conversion, GDP risk, or weak lower-order support.
- Pitch mix is difficult the first two times through the order.
- The team has a quick hook or bridge plan that can protect the first five.

If survival indicators are present, downgrade the opposing 5-inning side to `근소`, `무/근소`, or `패스` even if the full-game side is strong through bullpen or late lineup depth.

### First-Five Strong-Starter Resistance Cap

A strong starter profile does not automatically create a strong 5-inning side when the opponent's confirmed top six has broad resistance.

Activate this cap before ranking a 5-inning side above `중` when at least two are true:

- The projected 5-inning side is backed mainly by a strong starter's ERA, WHIP, reputation, or season suppression.
- The opponent batting-order 1-6 pitch response is roughly `.310+`, velocity response is roughly `.285+`, or at least four top-six hitters have credible contact plus OBP, damage, or speed support.
- The opponent has two or more extra-base or HR candidates in the top six, even if the starter's season HR rate is low.
- The starter is facing a lineup with recent integrated-cycle improvement or specific key-hitter cycle support.
- The 5-inning pick needs the opponent to stay at 0-2 runs while the selected side's offense is not clearly projected for 4+ early runs.

When active:

- Cap the 5-inning side at `중` and keep it below a cleaner 5-inning U/O or full-game U/O unless the starter has both K/BB escape tools and opponent conversion weakness.
- Do not stack the 5-inning side with the full-game moneyline near the top of the priority list. Choose the cleaner market after checking bullpen and total paths.
- If the opponent's resistance is contact-heavy but the game also has both-starter traffic risk, prefer the 5-inning over or full-game over to the side.
- Keep the strong starter note in the review, but explicitly state the opponent top-six resistance that caps the side.

Review trigger: if a 5-inning side loses because a strong starter allows 4+ runs to a broadly matched top six, classify it as `first-five strong-starter resistance underweighted`.

### 5-Inning Over Strict Gate

Do not let full-game offensive quality or bullpen stress push a first-five over by itself. First-five U/O is mostly starter damage plus confirmed top-six conversion.

Separate the over source before ranking:

- Starter-driven over: can support both first-five and full-game when the vulnerable starter has early damage traits and the confirmed lineup has top-six conversion.
- Bullpen-driven over: supports full-game only unless the starter is likely to exit before the fifth or the first bridge is already part of the first-five script.
- Mixed over: can rank first-five only when starter damage is independently strong; otherwise rank full-game over or pass the first-five market.

Before transferring a first-five over read into side or handicap confidence, name the expected collapse starter. If either starter can plausibly be the collapse source, rank the total ahead of side/handicap and avoid stacking moneyline plus `-1.5` from the same game.

Before ranking a 5-inning over at 5.5 or higher, require at least two supports:

- One starter has a clear first-five collapse path through WHIP, BB, HR, hit-heavy traffic, or short role sample.
- The opposing top six has both contact fit and damage/run-conversion support, not only AVG.
- The second offense has a realistic 2-run first-five contribution, or the vulnerable starter's team has a live answer path against the other starter.
- Both starters lack strong survival indicators such as K/BB command, ground-ball/GDP escape, or recent 5+ inning suppression.
- The park/weather or defensive context supports early scoring rather than only late add-ons.

Downgrade or pass a 5-inning over when:

- One starter has a credible 5-inning survival path and the over needs both teams to score early.
- The over depends on a short-sample starter's bad ERA/WHIP but the pitcher has K/command or ground-ball escape signs.
- The line is 5.5+ and the projected first-five total is only 5-6 without a clear multi-run inning path.
- The strongest scoring path comes from middle relief or late bullpen exposure rather than starter-first damage.

Review trigger: if a 5-inning over misses because one supposedly vulnerable starter survives five innings with 0-2 runs, classify the miss as `5-inning over gate too loose`.

Review trigger: if a 5-inning over wins but the scoring comes from the opposite starter from the projected collapse source, classify it as `correct total / wrong collapse source`; preserve the total read but remove the side or handicap transfer for the next similar game.

### 5-Inning Under BB-HR Break Audit

Before ranking a 5-inning under, check whether either starter can create one early big inning through walks plus HR or hard contact.

Downgrade a 5-inning under when at least two are true:

- A starter has elevated BB/WHIP, HBP, or repeated pitch-count stress.
- The same starter has HR/hard-contact risk, or faces at least two top-six bats with credible HR/extra-base paths.
- The under requires that starter to allow 0-1 runs through five innings.
- The opposing lineup has speed or lower-order extension that can turn one walk cluster into a multi-run inning.
- The starter's first bridge can enter before the fifth and is not clearly stable.
- One starter has a realistic 4+ run first-five allowance path through hit-heavy traffic plus walks/HBP, even if the other starter can suppress the opponent enough to keep the full-game under alive.

When active, mark the 5-inning under as `조건부` or move it below cleaner sides/totals. Keep it playable only when the opposing lineup is weak across both traffic and damage.

If the starter has HR/hard-contact risk and faces three or more credible HR/SLG bats, activate the downgrade even without elevated walk risk. Do not let a low team response AVG override this, because HR clusters can break a first-five under without broad contact quality.

If a full-game under is supported mostly by one offense being suppressed, do not automatically transfer that read to first-five under. First-five under needs the weaker starter to avoid a single early crooked inning; full-game under can still survive when the other offense contributes only 0-3 runs.

Review trigger: if a 5-inning under misses through one BB/HR-driven inning, classify it as `5-inning under BB-HR break missed`.

Review trigger: if a 5-inning under misses because one starter allows 4+ runs early while the full-game under still survives through opponent suppression, classify it as `5-inning under one-starter break missed`.

### Pitch-Matchup Overconfidence Prevention

Pitch matchup is a starting point, not the final answer. If the opposing starter has strong real run suppression, good WHIP, and stable recent form, reduce the pitch-matchup edge. If pitch matchup is weak but pitcher WHIP/BB is dangerous, do not overtrust the lineup weakness.

### Starter Pitch-Mix Missing Strict Cap

If a starter's current pitch mix or velocity-band distribution is unavailable, the pitch/velocity response cannot be fully scored.

Primary source order:

1. Visual Baseball starter pitch mix and velocity-band data.
2. Naver preview starter pitch mix and average velocity, used for confirmation or fallback.
3. Other measured pitch-tracking sources, marked by name.

When Visual Baseball and Naver differ meaningfully, prefer Visual Baseball for calculation but mark the discrepancy as `소스 차이`. Treat a difference as meaningful when a primary pitch share differs by roughly `5%p+`, average velocity differs by roughly `2km/h+`, or one source lists a different top-three pitch. If only Naver is available, mark the response table as `선발 구종: 네이버 fallback`.

When active:

- Mark the affected team's pitch/velocity response as `미확보`, not as an inferred edge.
- Do not treat the missing mix as an automatic opponent scoring upgrade. Missing mix means the starter can hide either suppression or collapse; cap both strong under and strong over until independent evidence appears.
- Do not rank that game's full-game under in the top five unless both bullpens are stable, both lineups have weak damage paths, and the total is high enough to absorb unknown starter variance.
- Do not rank that game's full-game over in the top five only because one starter's mix is unknown. Require at least two independent scoring supports: short role sample with BB/WHIP damage, poor recent command, confirmed top-six damage, weak first bridge, or recent bullpen stress that is likely to enter early.
- Do not rank a side or `+1.5` handicap from that game in the top five unless the known side has a clear starter edge plus bullpen conversion edge.
- Do not create the unknown-starter opponent's scoring floor from the missing data alone. If backing the opponent side, plus handicap, or over, the opponent must show actual conversion support against available pitch/velocity, handedness, season/month/week cycle, or bullpen exposure.
- Treat the unknown starter as a variance source for totals. A missing mix can mean either hidden suppression or early collapse; do not default to the safer-looking side.
- If the unknown starter has a short role sample, combine this with the Short-Sample Starter Confidence Cap and downgrade confidence by another tier.

Review trigger: if a missing-mix starter allows 4+ runs or exits before five innings, classify the miss as `starter pitch-mix missing variance`, not as a normal pitch/velocity response miss.

Review trigger: if a missing-mix starter works 5+ innings with 0-1 runs allowed and breaks an opponent side, plus handicap, or over, classify the miss as `missing-mix starter suppression underweighted`.

### K/BB Command Suppression Override

Strong pitch/velocity response can be neutralized when the opposing starter has a real strikeout and command suppression path.

Before upgrading a team total, over, or plus handicap because of pitch-matchup scores, downgrade that edge when at least two are true:

- The starter has a K-rate, whiff profile, or recent start with 7+ strikeouts that can stop contact-based rallies.
- The starter has low walk risk or a recent no-walk/one-walk profile.
- The lineup's pitch-matchup edge is mostly contact average rather than extra-base damage.
- The lineup has limited lower-order support after the top six.
- The starter's primary pitch mix can change shape the second time through the order.
- The over or plus-handicap case needs that lineup to convert contact before the starter's third-time-through-order point, but the starter has a realistic 6-7 inning pitch-count path.

Activate a stricter version of this gate for dominant strikeout starters. If the starter has both a strong strikeout/whiff or putaway profile and a credible 5+ inning workload path, do not let pitch/velocity AVG or a hot team cycle create a top-five side, `-1.5`, 5-inning side, or over by itself. Require at least two connected run-conversion supports: distributed extra-base damage, OBP before damage bats, low GDP/runner-out drag, or a bullpen/bridge scoring path after the starter exits.

If active, keep the pitch-matchup edge as a side-pressure note, but reduce opponent scoring projection by 1-2 runs and downgrade 8.5+ overs unless the opponent has clear HR/extra-base or bullpen scoring support.

Review trigger: if a lineup with strong pitch/velocity AVG is held to 0-2 runs by a starter with 7+ strikeouts, 0-1 walks, or a 6+ inning escape profile, classify the miss as `command suppression underweighted`, not as a pitch/velocity data failure.

### Pitch/Velocity Contact-to-Damage Split

Pitch/velocity response AVG is not the same as run scoring.

Before upgrading side, handicap, or total from a strong pitch/velocity score, split the read into:

- Contact fit: batting average or hit probability against the starter's pitch mix and velocity bands.
- Damage fit: SLG, ISO, HR path, hard contact, or extra-base ability against those pitches.
- Conversion fit: OBP before the best bats, lower-order extension, speed, and RISP/recent run conversion.

Rules:

- If the edge is mostly contact AVG without damage or conversion support, keep it in the response table but cap team scoring projection by one tier.
- Do not convert a lineup-wide response above `.290` into a strong over unless damage fit or bullpen-collapse fit is also present.
- Do not convert a top-six response edge into favorite `-1.5` unless the 7-9 hitters or bench can extend innings.
- Do not convert a top-six response edge into side, `+1.5`, or over strength when the average is carried by one or two extreme hitters and three or more top-six hitters lack credible contact, damage, or OBP support.
- If the strongest response hitter has a tiny current-season or pitch/velocity sample, mark the hitter edge as `소표본 약반영` and do not let that hitter move the team side, `-1.5`, 5-inning side, or 8.5+ over into the top five without a second connected hitter or lower-order extension.
- If the opposing starter has K/BB suppression, recent command rebound, or a ground-ball/GDP path, downgrade contact-only edges.
- If a lower pitch/velocity score team has speed, BB, or lower-order pressure, keep upset and +1.5 paths alive instead of suppressing the offense completely.
- If a modest lineup-wide response, roughly `.240-.265`, is being used to suppress a team, check whether the starter is hit-heavy and whether the confirmed lineup has a connected contact chain across 1-2 table-setters, one or two middle-order converters, and a lower-order extension bat. When that chain exists, keep the response score modest but raise run-volatility and under-break risk by one tier.

In the output, describe whether the pitch/velocity edge is `contact-only`, `damage-supported`, or `conversion-supported`.

Output the response table with numeric values. At minimum, include lineup-wide response AVG or `미확보`, batting-order 1-6 response AVG or `미확보`, sample status, and key hitter numeric indicators. Add SLG/OPS/HR indicators when available. Do not replace missing numeric response with `상`, `중`, or `하`.

### Handedness and Pitch Edge Side-Conversion Cap

A handedness stack or pitch/velocity response edge is not enough by itself to upgrade a moneyline side.

Before moving a side from `근소` to `중` because of handedness, pitch type, or velocity fit, confirm at least two of these:

- The edge includes both contact and extra-base damage, not only platoon volume or batting average.
- The confirmed lineup has OBP in front of the best bats and lower-order extension behind them.
- Recent run conversion supports the matchup edge.
- The opposing starter has BB, HBP, HR, or early-exit risk that can turn the matchup into runs.
- The opposing bullpen/defense creates a second scoring path after the starter exits.

If the edge is mostly a same-side/opposite-side or pitch-name advantage without conversion support, keep it in the matchup table but cap moneyline confidence at `근소` and prefer `+1.5` or pass when the projected game is close.

### Pitch-Matchup Concentration

If a team pitch-matchup edge is concentrated in only 1-2 hitters, downgrade team scoring projection and overs. Prefer lineup-wide edges across the top six hitters. If the edge is concentrated in the top order but the bottom order is weak, keep win/loss support but reduce full-game over confidence.

Flag a concentration overread when at least two are true:

- The top-six average is lifted mainly by one extreme hitter or two hitters while the rest of the top six is contact-only or below average.
- Fewer than four top-six hitters have both pitch/velocity contact and either damage, OBP, speed, or recent conversion support.
- The lower third lacks extension, so traffic from the few strong bats must score immediately.
- The selected market needs that concentrated edge to create a full-game side, `+1.5`, or over path.

When active, keep the individual hitter note, but reduce the team response weight by one tier. Do not rank `+1.5`, favorite `-1.5`, or 8.5+ over from that edge above cleaner markets unless the opposing starter or bridge bullpen also has a confirmed collapse path.

### Key-Hitter Batting Cycle Override

Team batting cycle is a baseline, not a blanket override. After identifying the hitters with the best pitch/velocity response, check their individual season -> 30-day -> 14-day -> 7-day -> 3-day batting cycle.

- If the team cycle is cold but two or more key hitters have both strong pitch/velocity response and recent damage or on-base cycle, keep upset, side-resistance, and under-break paths alive.
- If the team cycle is hot but the key hitters carrying the matchup edge are cold or contact-only, downgrade side, `-1.5`, and over conversion before changing the traffic score.
- If one key hitter is hot on a tiny sample, mark `소표본 약반영`; require a second connected hitter or lower-order extension before moving a market into the top five.
- When team cycle and key-hitter cycle disagree, do not double count both. Use team cycle for lineup-wide floor and key-hitter cycle for damage/conversion concentration.

Review trigger: if a cold team wins or breaks an under because two or more key matchup hitters produce extra-base damage, classify the miss as `key-hitter cycle underweighted`, not as a generic team-cycle miss.

### Recent Team-Cycle Side Transfer Cap

A hot recent team cycle is a volatility signal before it is a side or handicap anchor. Do not let season -> 30-day -> 7-day -> 3-day improvement outrank confirmed damage density, starter damage subtype, and the opponent's separation path.

Activate this cap when a hot-cycle team is being moved into moneyline, `+1.5`, or `-1.5` priority and at least two are true:

- The hot cycle is mostly singles/AVG or one-game run volume rather than extra-base damage, HR, OBP adjacency, or low-GDP conversion.
- The team's best response hitters are separated in the order, contact-only, or followed by weak lower-third extension.
- The opposing starter has current HR suppression, K/BB escape, or a credible 5+ inning survival path.
- The opponent lineup has a compressed 2-4 hitter HR/extra-base path that can create a 2+ run margin even without high traffic.
- The selected side's own starter or bridge bullpen has an early 4+ run deficit risk.

When active:

- Keep the hot-cycle note in the scoring floor, but cap moneyline and `±1.5` confidence until run-conversion and separation pass independently.
- For U/O, use the hot cycle only as under-break or volatility support unless the conversion gate also clears.
- If the hot-cycle team's key hitters also have current damage cycles and the opposing starter has a live collapse path, score normally through the conversion gate; do not apply this cap mechanically.

Review trigger: if a hot-cycle side or handicap loses because the opponent's compact damage path or starter survival mattered more, classify the miss as `recent team-cycle side overtransferred`.

### Modest-Response Contact Chain Check

This check prevents low-to-neutral pitch/velocity AVG from becoming a blanket scoring cap.

Activate it when at least three are true:

- Lineup-wide pitch/velocity response is modest rather than dead, roughly `.240-.265`.
- The opposing starter is hit-heavy, contact-prone, or has recent starts with clustered singles/doubles even with few walks.
- The confirmed lineup has at least four contact/OBP bats across the top seven, or the top two hitters can repeatedly create traffic in front of the middle order.
- At least one lower-order hitter, bench bat, or platoon substitute can extend innings after the first scoring wave.
- The team has recent integrated-cycle support, speed pressure, or low GDP/runner-out drag.

When active:

- Do not upgrade the team only from this check. It is a cap remover, not a positive bonus.
- Remove hard suppression from side, handicap, and under reads; re-score through the normal run-conversion gate.
- Keep 8.5+ over priority capped unless damage, bullpen, or second-offense support also clears.

Review trigger: if a modest-response lineup scores 6+ through 12+ hits, doubles, or table-setter chains against a hit-heavy starter, classify the miss as `modest-response contact chain underweighted`.

### Opponent-Handedness Cycle Transfer Rule

Handedness batting cycle must be tied to the game segment where that handedness actually applies.

Before using a team cycle to move a side, handicap, or U/O:

- Record the batting cycle against the opposing starter's hand: season -> recent month -> recent week.
- Record the left/right integrated cycle over the same windows.
- Identify the expected starter length and whether the bullpen path is same-hand heavy, opposite-hand heavy, mixed, or unknown.
- For key hitters driving the pitch/velocity edge, check whether their recent cycle supports contact only or real run conversion.

Application rules:

- 5-inning side and 5-inning U/O can use the opponent-starter handedness cycle as a primary batting-cycle input.
- Full-game side, full-game handicap, and full-game U/O must switch to integrated cycle plus bullpen handedness once the starter is projected to exit or face a short-hook path.
- If a team is cold against the starter's hand but neutral or hot in integrated cycle, do not suppress its full-game scoring floor only from the starter-hand split when the opposing bullpen is mixed, fragile, or likely to enter before the seventh.
- If a team is hot against the starter's hand but cold in integrated cycle, do not upgrade full-game side or `-1.5` unless starter length risk and bullpen conversion also support late scoring.
- Do not double count handedness cycle and integrated cycle. Use handedness cycle for starter-segment fit and integrated cycle for full-game floor after bullpen entry.

Market rules:

- A handedness-cycle edge can move a 5-inning pick before it moves a full-game pick.
- A handedness-cycle edge can support a full-game total only when either the starter is likely to create early scoring or the bullpen path gives the same offense a second scoring wave.
- If the side depends on suppressing the opponent through a starter-hand cold split, but that opponent has integrated-cycle strength and late bullpen access, cap full-game side at `근소` and compare 5-inning side or U/O first.

Review trigger: if a team is correctly suppressed in the first five but scores late after the starter exits, classify the miss as `starter-hand cycle overextended to bullpen`, not as a team-cycle data failure.

### Lineup Connectivity Check

After confirmed lineups are available, re-check whether pitch-matchup advantages can actually connect into runs.

- If the edge is mostly in hitters 2-4 but hitters 5-9 are low-OPS, low-WAR, or sample-driven, downgrade team total and full-game over confidence.
- If a high pitch-matchup score comes from one low-sample bottom-order hitter, mark that part `약반영`.
- If the top six contains four or more credible bats, do not over-discount the lineup only because the bottom third is weak.
- For full-game U/O, require either broad lineup connectivity or a clear bullpen-collapse path before upgrading an over.

### GDP and Run-Conversion Suppression

High AVG/OBP does not automatically mean high scoring. Before taking an over, check GDP risk, recent scoring conversion, and whether the lineup depends on station-to-station traffic. If either team has repeated GDP risk or poor RISP conversion, downgrade overs, especially in large parks or against ground-ball starters.

### Hit-Volume to Run-Conversion Split

A team can win the hit column and still fail the side, handicap, or over projection.

Before converting high pitch/velocity AVG, team AVG, or projected hit volume into runs, check:

- Whether the hits are likely singles rather than extra-base hits.
- Whether the lineup has OBP directly in front of its best damage bats.
- Recent RISP conversion, GDP tendency, and strand-rate pattern.
- Bottom-third ability to extend innings after the top six creates traffic.
- Opponent starter or bullpen K/ground-ball tools that can escape multi-hit innings.

If hit volume is not supported by damage or conversion, cap team scoring by one tier and downgrade full-game over confidence first. For side/handicap, prefer `+1.5` or moneyline caution over aggressive `-1.5` when the projected edge is based on hits rather than run separation.

Review trigger: if a team records 10+ hits but scores 3 or fewer runs, classify the miss as `hit volume failed to convert`.

### Lower-Third Extension and Separation Gate

Before upgrading a favorite side, favorite `-1.5`, or full-game over from a strong top-six pitch/velocity response, check batting-order spots 7-9 and likely bench extension.

Use this gate as part of run conversion, not as a separate standalone module:

- Weak 7-9 contact, low OBP, GDP risk, runner outs, or no pinch-hit depth caps full-game over and favorite `-1.5` first. Moneyline can remain playable when starter/bullpen support is strong.
- Contact/speed lower-third hitters can preserve an underdog 3-run floor and `+1.5` path even when headline pitch/velocity AVG or SLG is modest.
- Lower-third extra-base, speed, or catcher-contact paths can also keep an asymmetric high-total over alive when the top six has already created a one-team 7+ run path. Do not use weak season averages alone to erase 7-9 extension if the confirmed matchup has speed, doubles/triples, or contact against the vulnerable starter.
- If the favorite top six creates traffic but the lower third cannot extend innings, rank moneyline over `-1.5` and avoid top-priority over unless the opponent offense or bullpen path adds a second scoring route.
- If the underdog lower third has speed, contact, or late bench paths, do not suppress its cover chance only because the top-six damage score is low.
- Runner-erasing events such as GDP, caught stealing, pickoff risk, or slow station-to-station middle order reduce separation more than they reduce pure traffic.

Review trigger: if a strong top-six traffic read becomes 0-3 team runs because 7-9 and runner outs erase innings, classify the miss as `lower-third extension overread`.

### Side and Handicap Run-Conversion Split

Do not use traffic creation alone to upgrade win/loss or handicap confidence.

Evaluate side and handicap markets through three separate reads:

- Traffic edge: pitch/velocity contact, OBP, walk path, starter WHIP, and likely pitch-count pressure.
- Run-conversion edge: extra-base density, HR/SLG distribution, lineup adjacency, GDP/runner drag, speed pressure, and bullpen/defense conversion.
- Separation/protection edge: whether the projected winner can turn scoring into a 2+ run margin, and whether its own bullpen can protect that margin.

Market-specific rules:

- Moneyline: prefer the team with the better combined traffic and conversion edge. If one team has traffic but weak conversion while the other has lower traffic but clear HR/SLG conversion, grade the side as `근소` or keep upset risk alive.
- Favorite `-1.5`: require traffic plus conversion plus late separation. Do not rank `-1.5` high when the favorite's edge is mostly singles/walks, when the underdog has a credible 3-4 run floor, or when the favorite bullpen can leak a backdoor cover.
- Underdog `+1.5`: require a credible scoring floor, usually 3+ runs or a strong late scoring path. Do not rank `+1.5` high only because the underdog can create baserunners if it lacks extra-base damage, lower-order extension, speed pressure, or bullpen support.
- Same-side moneyline and `-1.5` can both rank only when the side has clear conversion and separation support. Otherwise keep the moneyline or `+1.5`, not both.

If traffic and conversion disagree, keep the traffic note in the review but let conversion decide market strength:

- Traffic high / conversion high: side and handicap can both strengthen.
- Traffic high / conversion low: moneyline can remain playable, but `-1.5` is downgraded and opponent `+1.5` stays live.
- Traffic low / conversion high: upset and one-swing cover paths stay live, but avoid overconfident moneyline unless bullpen and starter paths also support it.
- Both low: prefer pass or `+1.5` only if starter/bullpen suppression supports a low-margin game.

Review triggers:

- If the chosen side creates traffic but loses because it cannot convert runs, classify the miss as `side traffic failed to convert`.
- If favorite moneyline wins but `-1.5` fails because traffic did not become separation, classify the miss as `favorite separation conversion missed`.

### Traffic vs Scoreboard Total Split

Do not score an over only as right or wrong from the final total. Split every full-game total into two reads:

- Traffic creation: projected baserunners through pitch/velocity contact, OBP, walks, starter WHIP, pitch count stress, and bullpen exposure.
- Scoreboard conversion: projected runs from extra-base hits, HR/SLG density, lineup adjacency, GDP and runner drag, speed pressure, starter damage subtype, and bullpen/defense conversion risk.

Pregame grading rules:

- Strong traffic plus strong conversion can support a top-priority over.
- Strong traffic plus medium conversion can keep the over playable, but rank it below cleaner totals or sides when the market line is 9.5 or higher.
- Strong traffic plus weak conversion should be written as traffic pressure, not erased. Keep the over direction alive as `조건부` or lower-priority unless bullpen collapse, park/weather, or late defense creates a second scoring path.
- Medium traffic plus strong conversion is a volatility over: playable only when the line is soft, HR paths are distributed, or both bullpens add late risk.
- Weak traffic plus weak conversion is normally an under or pass.

Do not treat home-run suppression as full run suppression. If a starter allows high hit volume, frequent doubles, hard contact, or repeated runners in scoring position, keep the traffic score active and downgrade under confidence even when HR allowance is low.

For totals of 9.5 or higher, traffic creation alone cannot carry a top-three over. Require at least medium conversion support or a clear bullpen-collapse path before ranking that over above side or handicap markets. This is a priority cap, not a hard veto: do not remove a high-traffic over automatically when the conversion risk is real but not severe.

For totals of 9.5 or higher, add a starter-survival veto before ranking the over. If both starters project for 6+ innings, or one starter has a clear 7-inning K/BB survival path while the other offense lacks a 4-run floor, cap the over at `조건부` or `패스` unless a forced bullpen-collapse path is also present. This belongs to scoreboard conversion, not a new traffic layer.

Postgame grading rules:

- If baserunners, hits, walks, or pitch-count pressure were high but the final total stayed under, classify it as `traffic read hit / scoreboard conversion miss`.
- In that case, do not lower the pitch/velocity or OBP traffic score. Adjust only the conversion components that failed, such as extra-base density, GDP, runner outs, lineup adjacency, or starter escape profile.
- If a downgraded over wins through traffic despite weak pregame conversion indicators, review whether the conversion cap was too strict before making future overs more conservative.
- If the full-game over wins but the side or handicap loses because the same bullpen volatility creates a late swing, preserve the U/O read and adjust only side protection, handicap separation, or priority-market selection.
- If a 9.5+ over misses because both starters suppress traffic into 0-2 runs over 6+ innings or one starter records a dominant 7+ inning K/BB escape start, classify it as `high-total starter survival overread`.
- If an under or downgraded over loses because a low-HR starter allows clustered singles/doubles and traffic converts without many home runs, classify it as `HR suppression mistaken for run suppression`.

### Plus-Handicap Run-Conversion Gate

Underdog `+1.5` is not automatically safer than the opponent moneyline. It needs a scoring floor and a bullpen path that can protect the cover.

Before ranking an underdog `+1.5`, confirm at least three:

- The underdog has a realistic 3-4 run path through top-six connectivity, OBP, speed, extra-base damage, or opponent bullpen risk.
- The underdog's pitch/velocity response is conversion-supported, not only contact AVG.
- The underdog's own starter can avoid a 4+ run early deficit or has a reliable bridge plan behind him.
- The underdog bullpen is not recently collapsed, overused, or forced into weak middle relief before the seventh inning.
- The favorite offense is capped enough that a 2-3 run margin is less likely than a one-run or close-game script.

Low-total exception:

- When the full-game total is 7.5 or lower, the underdog scoring floor can be 2-3 runs instead of 3-4 if the favorite offense is also capped by weak pitch/velocity response, weak conversion, or a strong underdog starter survival path.
- In low totals, a strong favorite starter does not automatically kill the underdog `+1.5` if the favorite lineup projects for only 2-4 runs.
- If the underdog starter can work 5+ innings and the underdog bullpen has at least one usable Tier A/B path, keep `+1.5` alive even when the underdog moneyline is only `근소` or lower.

Block or downgrade `+1.5` when at least two are true:

- The `+1.5` case is based mostly on pitch/velocity AVG while the opponent starter has K/BB suppression or a strong 6-inning survival path.
- The underdog can create hits but lacks SLG, lower-order extension, or recent RISP/run-conversion support.
- The underdog starter has BB traffic or short-hook risk that can expose a weak bridge bullpen.
- The underdog bullpen has recent multi-run damage from the exact roles likely to appear today.
- The projected favorite can reach 4-5 runs without needing full collapse from the underdog starter.
- The underdog starter has a realistic one-team 6+ run allowance path through hits plus BB/HBP, early pitch-count stress, or a weak first bridge.
- The opponent has a confirmed 6+ run path through connected top-six damage, recent 3-day/7-day batting-cycle lift, or multiple HR/extra-base bats against the selected underdog starter.
- The selected underdog has a hot recent cycle, but its own starter can create an early 4+ run deficit before the lineup's scoring floor can matter.
- The selected underdog's scoring path is HR-or-one-inning dependent while the lineup also carries GDP or runner-out drag that can erase normal traffic.
- The game projects as an under or low-scoring script, but the selected underdog's Tier A/B bullpen is depleted enough to turn a 1-run game into a 2+ run loss after the starter exits.
- The favorite has a compressed separation path: two or three connected top-six bats with HR/extra-base fit, speed-to-damage adjacency, or late add-on support that can create a 2+ run margin even if overall traffic is not high.

If blocked, keep the cover risk in the game review but do not rank the opposite-side `+1.5` above a cleaner moneyline, total, or same-side handicap.

Review trigger: if an underdog records traffic or 8+ hits but fails `+1.5` because it cannot convert runs or its bullpen collapses, classify the miss as `plus-handicap conversion gate missed`.

Review trigger: if a low-total underdog wins outright or covers with only 2-3 runs because the favorite offense was capped, classify the miss as `low-total plus-handicap underweighted`.

Review trigger: if a `+1.5` pick fails because the selected underdog starter allows 6+ runs or creates an early 4+ run deficit, classify it as `plus-handicap starter-collapse veto missed`.

Review trigger: if a `+1.5` pick fails because a hot underdog offense creates some traffic but scores mostly in one isolated inning while GDP, runner outs, or early deficit prevent cover pressure, classify it as `plus-handicap traffic-to-cover conversion overread`.

Review trigger: if a `+1.5` pick fails because the favorite did not need broad traffic and instead won by 2+ through compact HR/extra-base damage or late add-on scoring, classify it as `plus-handicap opponent separation missed`.

### Over Run-Conversion Gate

Before taking an over, confirm that baserunners can actually become runs.

Build a score conversion read from these supports:

- Multiple extra-base-hit or HR paths, not only singles and walks.
- Good recent RISP/run conversion or low stranded-run pattern.
- A top-six sequence where OBP bats are directly in front of damage bats.
- At least two or three lineup spots with credible 2B, HR, SLG, or ISO proxy support.
- Speed/steal pressure that can turn singles into scoring position.
- Lower-order hitters who can extend innings or clear traffic.
- Low GDP/runner-out drag, especially from the middle order.
- Starter damage subtype that turns traffic into runs: walk-heavy plus hits, HR/hard-contact, short-hook, or weak escape tools.
- Opposing bullpen/defense profile that can turn traffic into multi-run innings.

For totals of 8.5 or higher, require at least two conversion supports before ranking an over strongly. For totals of 9.5 or higher, require at least two conversion supports plus either both teams having realistic scoring floors or one clear bullpen-collapse path.

If a team can get on base but lacks extra-base damage, lower-order support, or recent conversion, cap the over at `패스 또는 오버 약` or downgrade to `패스`, especially when the total is 8.5 or higher. If traffic creation is very strong, keep the over as `조건부` instead of deleting it, but do not push it into top priority without conversion support.

When reviewing an over miss, split the result into `traffic creation`, `scoreboard conversion`, and `line gap`. If both offenses generated enough hits, walks, or pressure for the traffic read to be valid, preserve the traffic score and adjust only the conversion subcheck, especially GDP, isolated HR scoring, weak extra-base density, or stranded-run drag.

When the same game has a strong favorite separation path or one-team 7+ run path, do not pair that read with a full-game under unless the opponent is strongly capped and the favorite's path is only 4-5 runs. If favorite moneyline, favorite `-1.5`, or a blowout script is live because the opponent starter can collapse, compare over or favorite team-total before ranking the under.

### Contact/OBP Over Downgrade

A strong AVG, OBP, or walk path is not enough for a full-game over.

Downgrade or pass the over when at least two are true:

- The over case is driven mostly by singles, walks, or pitch/velocity AVG.
- Extra-base, HR, or SLG support is weak or concentrated in only one hitter.
- The lineup has GDP risk or poor recent runners-in-scoring-position conversion.
- The opponent starter has K/BB suppression, ground-ball escape ability, or recent command rebound.
- The total is 8.5 or higher and the weaker offense projects below three runs.

Keep the side or `+1.5` pressure alive if the contact/OBP edge is real, but separate it from the total. A team can create stress and still fail to push the game over.

### Low-Total Over Conversion Gate

A low total such as 7.5 does not automatically make an over attractive. Low totals still need evidence that hits can become runs.

Before taking a full-game over at 7.5 or lower, require at least two conversion supports:

- Both teams have realistic 3+ run paths, or one team has a realistic 6+ run path with bullpen exposure.
- At least one lineup has multiple extra-base or HR paths, not only singles.
- The weaker offense has OBP, speed, lower-order contact, or bullpen-BB support to reach at least 2-3 runs.
- The matchup includes defensive error, catcher control, or baserunning pressure that can create non-power runs.
- The starter/bullpen mix makes middle relief likely before the seventh inning.

Downgrade low-total over to `패스` when both offenses are likely to rely on singles, the lower-scoring team has weak conversion, or the projected winner is capped around 4-5 runs without late add-on support.

For full-game totals of 7.5, separate first-five burst from full-game add-on:

- If the over case is mostly one offense scoring 5-7 runs early while the second offense projects for 0-2, rank 5-inning over above full-game over when the first-five line is available and supported.
- Full-game over at 7.5 still needs either a second-offense scoring floor, a late add-on path from the leading offense, or a bullpen/defense route that can produce one more run after the first scoring wave.
- If the leading offense's scoring path is likely to stop after the opponent replaces the starter with stable bridge arms, cap the full-game over at `조건부` even when the first-five over is strong.

Review trigger: if a 7.5 full-game over misses by one run after one team scores 6-7 early and both offenses go quiet late, classify it as `low-total full-game over add-on missed`.

### Speed and Defense Run-Conversion Pressure

Singles and walks become more dangerous when the offense can add bases without extra-base hits.

Raise run-conversion pressure when at least two are true:

- The lineup has multiple steal threats or recent multi-steal games.
- The opponent catcher, battery, or infield defense has weak control, throwing, or recent error signals.
- The bottom third has speed/contact players who can reach base even with weak power.
- The opposing pitcher is slow to the plate, walk-prone, or vulnerable after runners reach.
- The offense can bunt, steal, or pressure mistakes instead of needing HR/SLG.

When active:

- Upgrade underdog scoring and +1.5 paths even if pitch/velocity AVG is modest.
- Do not suppress a lower-order offense only because its SLG or pitch-response score is low.
- Downgrade favorite `-1.5` and full-game under confidence when the opponent can manufacture late runs.
- For reviews, separate this from pure batting response: a team can beat the model through speed/defense pressure without winning the pitch-response table.

### One-Team Over Exception

Normally, overs need scoring contribution from both teams. Exception: if one starter has early-exit risk and the opponent's alternative bullpen is collapse-prone, one-team over paths can be accepted.

### One-Team Over Limit

The one-team over exception must not be applied loosely. If the other team's offense is likely to be suppressed by a strong starter, weak lineup depth, or poor pitch-matchup distribution, require a low total line or clear bullpen-collapse path before taking the over. For totals of 7.5 or higher, a one-team path needs either strong projected 6+ run upside or at least modest scoring support from the opponent.

For totals of 8.5 or higher, do not label an over as even `약` unless one of these is true:

- Both teams have credible scoring paths through lineup connectivity, starter risk, or bullpen risk.
- One team has a realistic 6+ run projection and the opponent has at least modest support.
- The weaker offense can reasonably score late through bullpen BB/availability risk.

If the favorite-side offense is strong but the opponent is likely suppressed, keep the side pick but downgrade full-game over to `패스`.

### One-Team Over Contribution Floor

For totals of 8.5 or higher, a one-team over path needs the opponent to have a realistic 3+ run path unless the leading offense projects for 7+ runs through starter collapse plus bullpen exposure.

Do not upgrade a full-game over only because the favorite can score 5-6 runs. Before taking the over, confirm one of these:

- The opponent has enough top-six quality or pitch/velocity fit to reach 3+ runs.
- The favorite bullpen has BB/HR or availability risk that can create late opponent scoring.
- The weak offense has a speed/OBP path that can convert limited hits into runs.
- The game script forces both teams into middle relief by the sixth inning or earlier.

If the favorite projects for 5-6 runs but the opponent projects below 3, downgrade an 8.5+ over to `패스` or `언더 약`, even when the favorite side and handicap are attractive.

For totals of 9.5 or higher, require stronger confirmation: the weaker offense must project for 4+ runs, or the leading offense must project for 8+ runs with a clear bullpen-collapse path. If the second offense is likely capped at 1-2 runs by starter command, lineup depth, or poor conversion, mark the over as `패스` even when the favorite can score 6.

Do not count projected hit volume as the weaker offense's scoring floor unless it has conversion support. A lineup projected for singles or contact only, with weak BB, weak SLG, GDP/runner-out risk, or a dominant opposing starter, should be treated as a 0-2 run floor even if it can produce 7-9 hits. This prevents one-starter-collapse overs from being ranked when the second offense can create traffic but not runs.

### Confirmed-Lineup Delta

When the confirmed lineup differs from the expected lineup, re-check the bottom third and defensive substitutions. If weak bats replace expected bats, downgrade team scoring, 5-inning over, and full-game over before adjusting win/loss.

### Missing-Lineup Confidence Cap

If a team's confirmed lineup is missing, cap confidence before making side, handicap, or U/O picks.

When one lineup is `미확보` or only a previous-day proxy:

- Do not grade that team's moneyline stronger than `근소`.
- Do not make that game a top-five priority unless the opposing starter has extreme WHIP 2.0+ forced risk or confirmed bullpen collapse.
- Mark pitch/velocity response as `약반영` and reduce its weight by at least one tier.
- Avoid favorite -1.5 or opponent -1.5 recommendations unless the confirmed side has a clear starter plus bullpen edge.
- For 8.5+ totals, require both the confirmed lineup and the missing/proxy lineup to have credible scoring paths; otherwise downgrade to `패스`.

If the missing lineup later appears and materially changes the top six, rerun the game from the pitch/velocity matchup module onward.

### Confirmed Power-Insertion Total Path

When a confirmed lineup adds a major power bat or upgrades the 1-5 run-production chain, do not treat the change only as a moneyline modifier.

Re-check total and handicap paths when:

- A top-three or middle-order power bat enters after being absent from the expected lineup.
- The new hitter improves protection for the best bat or prevents pitching around a table-setter.
- The added bat creates multiple HR/extra-base-hit paths against the starter or the first bullpen bridge.
- The lineup change raises late comeback risk even if the projected winner remains unchanged.

If active, raise full-game total volatility and reduce confidence in close-game +1.5 handicaps against the upgraded lineup. The side may remain the same, but the better market can shift from handicap to over or team total.

### Bullpen Win/Loss Conversion

Separate bullpen availability from bullpen stability. A pitcher being available does not mean they are reliable.

For every game, identify:

- Starter length expectation: normal, short-hook, managed, or unknown.
- First bridge/long-relief quality if the starter exits before five.
- Middle-relief BB/HR risk and inherited-run prevention.
- Late-inning conversion risk for the projected winner.
- Blowout/add-on risk that can change handicap and U/O after the 5-inning read.

If the projected side depends on a fragile bullpen bridge, cap the moneyline at `근소` and avoid ranking its `-1.5`. If the under case depends on two starters but either bullpen path is fragile, prefer 5-inning under or downgrade full-game under.

If the projected side's own bullpen is the main reason the same game total is playable to the over, do not rank that side as a priority market. Keep the total, opponent side, or 5-inning market ahead unless the side's offense has a separate conversion edge and at least one usable Tier A/B protection path remains.

If a team has a credible long reliever who can cover 3+ innings with command, reduce opponent late scoring and full-game over confidence even when the starter exits early.

### Bullpen Role-Tier Split

Do not treat every bullpen appearance as the same evidence. Classify each reliever by expected role before applying fatigue, availability, or damage weight.

Role tiers:

- Tier A core high-leverage: closer, primary setup, fireman, or the arm normally used in the seventh through ninth inning of a tie, one-run lead, or one-run deficit.
- Tier B bridge: sixth or seventh inning bridge, matchup arm before the core, or the first trusted arm after a starter exits early in a winnable game.
- Tier C middle/long/low leverage: long relief, bulk, mop-up, low-trust middle relief, or arms usually used when trailing by multiple runs.
- Unknown role: infer from the last five to seven appearances, inning, score state, hold/save usage, and whether the pitcher was used after the starter in a close game. If still unclear, mark `역할 미확보` and cap the bullpen weight.

Usage weight:

- Tier A back-to-back use, 25+ pitches yesterday, or three appearances in four days is high weight for side, `-1.5`, and late under risk.
- Tier A 25+ pitches two days ago with yesterday off is medium-low weight: available, but performance volatility remains.
- Tier B heavy or back-to-back use is medium weight, and becomes high only when today's starter has a short-hook or traffic-heavy path.
- Tier C usage is low weight unless the team is already depleted, the starter is likely to exit before five innings, or the same Tier C arm is expected to cover meaningful innings again.
- Tier C damage in a blowout or low-leverage inning does not upgrade a full-game over by itself. It can support an over only when starter length, depleted Tier A/B arms, and opponent lineup conversion all point to early bullpen exposure.

Market rules:

- Side and handicap can be downgraded by Tier A/B unavailability even when Tier C arms are fresh.
- Full-game over needs both role exposure and conversion support; non-core bullpen usage alone is not enough.
- Full-game under is weakened most by Tier A/B fatigue in a close-game script, not by low-leverage innings that are unlikely to repeat.
- Full-game under is also weakened when the projected script has a realistic 4+ run margin by the seventh inning, because Tier C/D or low-trust arms can be exposed even with Tier A/B available. This is a full-game U/O risk, not a first-five penalty.
- A team with multiple limited Tier A/B arms cannot receive a full-game `+1.5` cover upgrade only because the game projects low-scoring. It needs starter length, a remaining bridge plan, and a credible late scoring floor; otherwise prefer 5-inning U/O or pass the handicap.
- In the review, write the role label next to each meaningful reliever, such as `Tier A`, `Tier B`, `Tier C`, or `역할 미확보`.

### Blowout-Script Late Bullpen Under Break

A full-game under can fail after the correct side and early scoring read if a large lead exposes low-trust relief late.

Activate this audit before ranking a full-game under above side or first-five markets when at least two are true:

- One side has a realistic 4+ run lead path by the sixth or seventh inning.
- The trailing or leading team used Tier A/B recently and may protect them in a multi-run script.
- The likely mop-up or Tier C/D relievers have BB, HR, or recent multi-run damage risk.
- The game total is 8.5 or higher and the under depends on clean low-leverage innings after the main starters exit.
- The projected under is mostly a first-five under extended into full-game without a late bullpen reason.

When active, prefer 5-inning under over full-game under, or downgrade the full-game under by one tier. Do not convert this into an over unless the opponent lineup also has conversion support.

Review trigger: if a full-game under misses after a correct first-five under because Tier C/D or low-trust relievers allow late runs in a multi-run script, classify it as `blowout-script bullpen under break missed`.

### Bullpen Stress Carryover

Previous-game bullpen damage must carry into the next analysis even when the next day's starter matchup looks clean.

Apply a bullpen stress penalty when at least one is true:

- The bullpen allowed 5+ runs the previous game or had a decisive late-inning collapse.
- Middle relief or long relief covered 4+ innings in the previous game.
- Two or more high-leverage relievers pitched on back-to-back days or threw elevated pitch counts.
- The team used emergency, mop-up, or low-trust relievers in meaningful innings.
- The previous game exposed poor inherited-run prevention, walk clusters, or HR allowance.

Before applying the penalty, map the damaged or overused pitchers to the Bullpen Role-Tier Split. Tier A/B stress can move side, handicap, and U/O. Tier C stress is normally `약반영` unless today's game script is likely to force those same arms into meaningful innings.

When active, cap that team's full-game moneyline at `중` unless the starter projects 7+ innings or the opponent's offense is clearly suppressed. Downgrade that team's `-1.5`, downgrade full-game unders that depend on its bullpen, and upgrade opponent +1.5 or late scoring only when the opponent has confirmed lineup support. Do not apply the penalty blindly to first-five picks unless the starter has an early-exit path.

If the moneyline case depends on protecting a lead through the sixth to eighth innings and the projected bridge has recent multi-run damage, high pitch stress, or unclear Tier A/B availability, cap the moneyline below cleaner totals and compare the opponent `+1.5` during a full baseball re-analysis. This is a baseball-layer comparison, not a market-odds switch.

Review trigger: if a side loses after a late bullpen collapse that followed recent bullpen stress, classify the miss as `bullpen stress carryover missed`.

### Bullpen Stress Quality Split

Previous-day bullpen stress is not automatically an over signal. Separate damage, usage, and today's usable roles before upgrading full-game U/O.

After identifying stress carryover, split it into:

- Damage stress: previous-day runs, HR, walk clusters, inherited-run failure.
- Usage stress: pitch counts, back-to-back appearances, long-relief exposure, unavailable high-leverage arms.
- Role-tier stress: whether the stressed arm is Tier A core, Tier B bridge, Tier C middle/long, or `역할 미확보`.
- Quality replacement: whether rested, higher-trust relievers or credible long relievers remain available today.
- Game-script fit: whether today's starters are likely to expose the stressed bullpen early enough for the total to matter.
- Starter-entry timing: whether today's starters project to hand the game to middle relief before the seventh inning.

Rules:

- If damage stress is high but quality replacement is available and today's starter can cover 5+ innings, do not upgrade over by more than one tier.
- If usage stress is high and replacement quality is poor, upgrade opponent late scoring and downgrade that team's side/`-1.5`.
- If the stress is mostly Tier C middle/long usage and Tier A/B arms remain available, keep side/handicap adjustment small and do not upgrade full-game over from that stress alone.
- If both bullpens are stressed but both starters have survival paths, prefer 5-inning U/O over full-game over.
- If both starters have credible 6+ inning paths or rested bridge arms can cover the stressed roles, treat bullpen stress as side/handicap protection risk before using it as full-game over support.
- If the over requires a specific stressed bullpen to enter before the seventh, state the starter hook path explicitly. Without that hook path, cap the full-game over below cleaner sides or 5-inning totals.
- If one bullpen was damaged in low-leverage innings by low-trust relievers who are unlikely to repeat, mark the stress as `약반영`.
- In the review, state whether bullpen stress is `실질 리스크`, `역할 분리`, or `약반영`.

Review trigger: if a projected bullpen-stress over fails because rested bridge arms suppress the game, classify the miss as `bullpen stress overweighted`.

### Bullpen and Defense Big-Inning Risk

For full-game sides and totals, explicitly check whether a close game can turn into a late blowout.

Raise late big-inning risk when at least two are true:

- Middle relief has recent multi-run outings or poor inherited-run prevention.
- The bullpen is walk-prone or recently overworked.
- The defense has recent errors, weak infield conversion, or catcher/backup substitutions.
- The opponent has late OBP pressure, speed, or pinch-hit power.
- The favored side has enough lineup depth to keep scoring after the starter exits.

When active, do not cap a winning side at low scoring only because the opposing starter is strong. Downgrade full-game unders, especially when the 5-inning read depends on one starter suppressing damage.

### Late Bullpen Risk for Full-Game Unders

Separate 5-inning under confidence from full-game under confidence. A game can be a good 5-inning under and a weak full-game under if the late bullpen path is fragile.

Before taking a full-game under, downgrade confidence when:

- The under case depends mainly on starter suppression.
- The trailing side has a recently used or unstable late bullpen.
- The favored lineup has strong BB/OBP traits that can extend innings late.
- The total is 8.5 or lower and one late multi-run inning can flip the result.

If these are present, prefer 5-inning under over full-game under, or mark the full-game under as `패스/약`.

### 5-Inning to Full-Game Conversion Split

Do not let a correct 5-inning read automatically drive the full-game side or total.

Before converting a 5-inning edge to full-game:

- Re-check bullpen quality, recent usage, and BB/HR risk.
- Re-check pinch-hit and bench power paths.
- Re-check whether the trailing team has late OBP or HR traits.
- Re-check whether the leading team has enough bullpen stability to convert.

If the 5-inning edge depends on one starter suppressing damage, but the full-game path includes fragile middle relief or late HR risk, mark full-game side as `근소` and full-game under as `패스/약`.

### Starter Edge to Full-Game Split

Analyze 5-inning side and full-game side independently.

For 5-inning side, do not rank a team above `중` only because the opposing starter has WHIP, BB, or short-sample risk. Confirm that the team's first-five lineup can convert that risk before the sixth inning through top-six adjacency, extra-base damage, speed pressure, or lower-order extension, and check GDP/runner-out risks that can turn early traffic into a tied game rather than a lead.

Before making the full-game pick, ask whether the projected 5-inning leader can still lose the game after the starter exits, and whether the projected 5-inning trailer can win through bullpen or defense collapse.

Upgrade the full-game side over the 5-inning side when:

- The opponent starter is strong but the bullpen bridge is weak.
- The team has deeper lineup depth and late scoring traits.
- The opponent defense or bullpen has recent late-inning failure patterns.

Downgrade the full-game side from the 5-inning side when:

- The side depends almost entirely on the starter edge.
- The team's bullpen is unstable, overused, or walk-heavy.
- The opponent has stronger late OBP/HR pressure.

Never describe a full-game side as strong only because its 5-inning starter matchup is strong.

### First-Five Lead Protection Gate

A correct 5-inning read is not automatically a full-game side or handicap edge. Before ranking a full-game moneyline or favorite `-1.5` from a projected first-five lead, verify the lead-protection path.

Activate this gate when at least two are true:

- The projected side's edge is mainly starter-driven or first-five driven.
- The starter is likely to exit before the seventh, has 90+ pitch stress, or faces times-through-order contact risk.
- The sixth-to-eighth bridge has recent multi-run damage, walk clusters, unclear role quality, or Tier A/B availability concerns.
- The opponent has late OBP, HR, speed, or lower-order pressure that remains live after the starter exits.
- The projected margin is only 1-2 runs before bullpen adjustment.
- The same game has a cleaner U/O path because both teams can create traffic after the starter segment.

When active:

- Cap the full-game moneyline at `근소` unless the bullpen path has at least one usable Tier A/B bridge and late-inning conversion support.
- Remove favorite `-1.5` from top priority unless the favorite also has a clear late add-on path and the opponent's late scoring floor is weak.
- Compare the 5-inning side, 5-inning handicap, or full-game total before ranking the full-game side.
- If the full-game side is still selected, state why the bullpen handoff protects the lead; otherwise keep the starter edge inside the 5-inning review.

Review trigger: if the 5-inning side leads but the full-game side loses or draws because the sixth-to-ninth bullpen allows 3+ runs, classify the miss as `first-five lead protection overtrusted`.

### Close-Game Handicap Priority

When the moneyline side is graded `근소` or `박빙`, evaluate +1.5 handicap before ranking the side.

Prioritize the underdog +1.5 above the favorite side when at least two are true:

- Both starters have credible run prevention or one starter has strong past matchup history.
- The favorite's edge depends on late bullpen or one fragile scoring path.
- The underdog has enough top-order or late-inning scoring pressure to stay within one run.
- The favorite bullpen/defense has recent late-inning failure risk.
- The projected total/pace supports a close game.

Do not rank a favorite moneyline above a strong +1.5 handicap just because the favorite is the projected winner. In mixed-market priority lists, close-game handicap can be the better play than a low-confidence side.

Do not activate close-game handicap priority when either team's starter has an unchecked one-team 6+ run allowance path. In that case, resolve the starter-collapse veto first, then compare favorite moneyline, same-side `-1.5`, or total before considering the underdog `+1.5`.

For the final integrated priority list, never pair opposite-direction side/handicap positions from the same game. If the favorite moneyline and underdog `+1.5` both grade well, rank only the market with the better risk profile and leave the other inside the game review. Same-direction side/handicap can both be ranked when both independently pass their gates, such as `A 승` plus `A -1.5`; do not force a choice between them just because they are from the same game. A total pick from the same game can still be ranked separately when it has independent support.

Same-side underdog safer handicap check:

- If the model likes a market-underdog moneyline but the game remains close because of opposing starter strength, early scoring variance, or market disagreement, evaluate that same team's `+1.5` before ranking the moneyline.
- Same-side `+1.5` can outrank its underdog moneyline when the team has a credible 3-run floor, bullpen stability, and the opponent lacks clear separation power.
- Do not omit an underdog same-side `+1.5` from the candidate list just because the underdog moneyline is also playable. If it is the cleaner market, rank it above the moneyline.
- Do not rank a market-favorite `+1.5`. If the selected side is the favorite, compare moneyline and `-1.5` only.
- This check does not allow opposite-side conflicts in the integrated list; it only prevents missing the safer version of the same side.

Review trigger: if an underdog moneyline was playable and its `+1.5` was the cleaner market but was omitted from the integrated priority list, classify it as `same-side underdog plus-handicap omitted`.

### Clustered-Contact Cover Risk

Favorite `-1.5` can fail through clustered singles and top-six contact even when the underdog has no obvious HR path.

Activate clustered-contact cover risk when at least two are true:

- The underdog batting-order 1-6 pitch or velocity response is near `.285+`, or has four credible contact bats in the top six.
- The underdog has speed, OBP, or contact pressure that can turn singles into multi-run innings.
- The favorite starter allows hits near or above 1.0 per inning, or has a times-through-order contact penalty.
- The favorite bullpen has inherited-run, BB, or late contact risk.
- The favorite `-1.5` case depends on the underdog being capped at 0-2 runs.

When active:

- Keep the favorite moneyline alive if starter, lineup, and bullpen still support the win.
- Downgrade favorite `-1.5` by at least one tier and remove it from top priority unless the favorite has a clear 6+ run path.
- Prefer underdog +1.5 over favorite -1.5 in low or medium totals when the underdog can manufacture 3-4 runs.
- Do not require an HR signal for this downgrade; clustered contact is a separate cover route.

Review trigger: if favorite wins by one after allowing 3+ underdog runs through clustered hits or one big contact inning, classify the miss as `clustered-contact cover missed`.

### Favorite -1.5 Strict Gate

Favorite `-1.5` is a separate market, not a stronger version of moneyline.

Before recommending favorite `-1.5`, require at least three supports:

- Projected run differential is 2+ after bullpen and late scoring adjustments, not only after the starter matchup.
- The favorite has a starter edge or early scoring path that can create a lead by the middle innings.
- The favorite bullpen has enough stability to protect a multi-run lead.
- The favorite has lineup depth beyond the top six or a clear late add-on scoring path.
- The underdog has limited late OBP, HR, speed, or bench paths.
- Defense/catcher/run-prevention risk does not create a live backdoor-cover route.

Automatic downgrades:

- If the moneyline side is only `근소` or `박빙`, favorite `-1.5` is normally `패스`.
- If the favorite edge depends on one volatile starter collapse, downgrade `-1.5` unless the opposing bullpen bridge is also weak.
- Do not apply the one-volatile-starter downgrade mechanically when the opposing starter has a mixed collapse profile: WHIP roughly `1.55+`, elevated hits plus BB/HBP or HR, weak escape tools, and a realistic exit before the fifth. In that case, the starter collapse itself can be separation support, but only if the favorite has at least two connected damage/conversion bats and a bullpen path that can protect the margin.
- If the favorite bullpen is unstable, recently overworked, or walk-heavy, downgrade `-1.5` even when the side remains playable.
- If clustered-contact cover risk is active, downgrade `-1.5` even when the favorite moneyline remains playable.
- If the underdog batting-order 1-6 pitch or velocity response is roughly `.290+` and includes at least four credible bats, favorite `-1.5` must stay below moneyline and first-five side unless the favorite projects for 7+ runs.
- If the underdog has speed/OBP pressure or late power, keep underdog +1.5 alive and remove favorite `-1.5` from top priority.

Do not place favorite `-1.5 약` in the integrated priority list unless the market is still clearly better than the adjacent moneyline, total, or first-five option.

### Early-Collapse Total Priority Over Handicap

Do not apply close-game handicap priority when one starter has a live early blowup path.

Suspend underdog +1.5 priority and evaluate over/team-total first when at least two are true:

- One starter is under WHIP 1.70+ collapse watch, WHIP 2.0+ forced risk, or has clear hit-heavy/BB combined collapse traits.
- The opposing confirmed lineup has connected top-six scoring rather than isolated one-batter damage.
- The vulnerable starter's bullpen bridge is weak, overworked, or likely to enter before the fifth inning.
- The underdog's own lineup has enough power or late scoring to keep adding runs after falling behind.
- The projected game script includes a 4+ run inning or both teams reaching middle relief early.
- The over case is driven mainly by that underdog's starter or bridge allowing margin. In that case, the same underdog `+1.5` must pass an independent starter-survival and 3-run-floor check before it can rank.
- Both teams have traffic paths and at least one staff has bridge or starter volatility, making the total cleaner than a fragile side read.
- The total edge points to one team's own staff collapse. In that case, that team's moneyline, `+1.5`, or close-game handicap must be capped below the total and usually below the opponent side unless its offense and remaining bullpen protection are independently positive.

If active, rank total/over or favorite team total above close-game handicap. A plus handicap is only preferred when starter survival indicators and run environment both support a one-run/two-run game. If the side read depends on a bullpen or starter that also creates the over path, avoid using the side as the primary market unless the run-prevention side has an independent protection edge.

### Previous-Game Slugfest Reset

Do not carry over a previous day's slugfest as a default over signal.

After a game with 15+ total runs or both bullpens heavily exposed, reset the next game through the new starters first. Only keep an elevated over environment when at least two are true:

- The next day's starters also have collapse, HR, or poor command risk.
- The previous slugfest caused measurable bullpen unavailability for both teams.
- Confirmed lineups keep or improve the same power bats and table-setters.
- Weather/park conditions still support carry.
- Both teams retain realistic 3+ run paths after accounting for starter K/BB suppression.

If the next day's starters have clear command/run-suppression paths, downgrade the previous-game slugfest effect to `약반영` and do not use it to justify 8.5+ or 9.5+ overs.

### Game-Tempo Contagion After Starter Collapse

When one starter collapses early, the opposite starter's run prevention is less independent than usual.

If the game tempo accelerates through long innings, early bullpen calls, defensive pressure, or repeated high-leverage at-bats, re-check whether the other starter can still hold the line. A fast scoring environment can pull both teams into higher run totals even if one starter looked stable pregame.

For U/O:

- Do not take an under when one starter has clear early-collapse risk and the other starter has any HR or hit-heavy warning.
- If one team is projected for early 4+ run upside, require stronger evidence before projecting the other team below 2-3 runs.
- High totals can still go over when both pitching staffs are forced into long bullpen exposure.

### Strong-Starter Under Opponent Resistance Check

Do not take an under only because one starter is strong, the park is large, or the total looks fair.

Before ranking a full-game under, check the weaker offense for resistance signals:

- Two or more confirmed hitters with recent hot form, opponent-specific success, or clear pitch/velocity fit.
- At least one HR or extra-base path against the starter or first bullpen bridge.
- Speed, OBP, or lower-order pressure that can extend innings without power.
- The favorite offense has a realistic 5+ run path, forcing the under to depend on the opponent scoring 2 or fewer.
- The strong starter has any recent pitch-count, HR, or late-times-through-order risk.

If at least two resistance signals are present, downgrade full-game under by one tier. If the under requires the weaker offense to stay at 0-2 runs while the favorite projects 5+, mark the under `패스` unless the weaker offense is clearly suppressed across the top six and bottom third.

### High-Total Under Veto

A high total is not automatically an under.

For totals of 10.5 or higher, do not take an under when:

- One starter is under WHIP 1.70+ collapse watch and the other starter has HR or hit-heavy risk.
- Both lineups have credible top-five scoring paths.
- Either bullpen has recent instability, BB risk, or weak middle relief.
- Weather/park conditions do not clearly suppress carry.

If these conditions are present, mark the full-game U/O as `패스`; upgrade to over only when both lineups have connected scoring paths or at least one bullpen-collapse path is clear.

### Outdoor Cancellation and Interruption Risk

For outdoor games, weather is not only a run-environment subcheck. Check cancellation, delay, and early-called-game risk before grading confidence.

- If meaningful interruption risk exists, mark win/loss and U/O confidence as `날씨 변수` or `패스` unless the market rules and game-status context are clear.
- If a game is already delayed, suspended, or likely shortened, do not include it in normal postgame model scoring.
- In review, separate model miss from weather/no-game exclusion.

### Weak Over Operational Filter

`오버 약` is not a default fallback. Use it only when the line is soft enough or the scoring paths are sufficiently connected.

Downgrade `오버 약` to `패스` when:

- The total is 8.5 or higher.
- The projection depends mostly on one offense.
- The opposing offense has weak pitch/velocity response and poor lineup depth.
- The over case needs a starter collapse, but the starter has recent command/rebound or clear escape tools.
- The over case is contact/OBP-driven without damage support and the weaker offense lacks a 3+ run path.

### Postgame Calibration Loop

After each review, record which module drove each miss before updating the next day's confidence.

Classify misses into one primary cause:

- Starter sample-cap failure.
- Short-sample starter side-stack overpromoted.
- Short-sample starter volatility missed.
- Starter pitch-mix missing variance.
- Missing-mix starter suppression underweighted.
- Starter stability overtrusted.
- Stable starter survival underweighted.
- Bad opponent-history fade overtrusted.
- No-walk hit-heavy collapse missed.
- Command suppression underweighted.
- High-total starter survival overread.
- Low-response starter collapse missed.
- Top-six cluster override missed.
- Key-hitter cycle underweighted.
- Starter-hand cycle overextended to bullpen.
- Pitch/velocity concentration overread.
- Tiny-sample response overpromoted.
- Pitch/velocity contact edge failed to convert into runs.
- Contact/OBP over failed to convert into extra-base damage.
- Modest-response contact chain underweighted.
- Hit volume failed to convert.
- Traffic read hit / scoreboard conversion miss.
- One-team over second-offense floor overread.
- Volatile starter separation underweighted.
- Score conversion gate overcorrected.
- HR suppression mistaken for run suppression.
- Favorite one-team under break missed.
- Non-favorite one-team under break missed.
- Under vs favorite separation conflict missed.
- Low-total under solo-break missed.
- Low-total full-game over add-on missed.
- Low-AVG HR path missed.
- Damage/HR path missed.
- High-total over underweighted.
- Asymmetric high-total over underweighted.
- Strong-starter under opponent resistance missed.
- Low-total over conversion failure.
- Team-cycle under overtrusted.
- Recent-cycle crash side underweighted.
- Recent-cycle surge under-break underweighted.
- Recent team-cycle side overtransferred.
- 5-inning over gate too loose.
- Correct total / wrong collapse source.
- First-five traffic-to-lead conversion overread.
- Handedness/pitch edge failed to convert into side.
- Side traffic failed to convert.
- Favorite separation conversion missed.
- Bullpen conversion failure.
- Bullpen stress carryover missed.
- Bullpen stress overweighted.
- Bullpen role-tier overweighted.
- Bullpen-bridge moneyline overtrusted.
- First-five lead protection overtrusted.
- First-five strong-starter resistance underweighted.
- Blowout-script bullpen under break missed.
- Bridge-bullpen handicap veto missed.
- Speed/defense run-conversion miss.
- Lower-third extension overread.
- Clustered-contact cover missed.
- Plus-handicap conversion gate missed.
- Plus-handicap starter-collapse veto missed.
- Plus-handicap traffic-to-cover conversion overread.
- Plus-handicap opponent separation missed.
- Over-script plus-handicap conflict missed.
- Scoring-environment wrong market selected.
- Low-total plus-handicap underweighted.
- Same-side underdog plus-handicap omitted.
- Favorite `-1.5` backdoor-cover miss.
- 5-inning under BB-HR break missed.
- 5-inning under HR concentration missed.
- 5-inning under one-starter break missed.
- Bullpen-driven first-five over overpromoted.
- Total line gate failure.
- Weather/no-game exclusion.

Calibration rules:

- If a `강` pick loses because the same primary cause appears twice in a three-day span, cap that cause's next-day confidence contribution by one tier.
- If favorite `-1.5` misses across multiple games in one slate, do not carry any favorite `-1.5` into the next slate's top priority without passing the strict gate.
- If pitch/velocity response correctly identifies hits but not runs, keep the response score but downgrade its side/total conversion weight the next day.
- If pitch/velocity or OBP correctly identifies traffic but not scoring, lower total confidence before lowering side/handicap confidence.
- If a side pick loses despite a traffic edge, classify it as `side traffic failed to convert`; keep the contact/OBP traffic read and downgrade only side conversion, lineup adjacency, GDP/runner drag, or late bullpen conversion.
- If favorite moneyline wins but `-1.5` fails because the favorite produced traffic without separation, classify it as `favorite separation conversion missed`; keep the side read but tighten `-1.5` separation requirements on the next slate.
- If an over miss still produced high baserunners, hits, walks, or pitch-count stress, classify it as `traffic read hit / scoreboard conversion miss`; preserve the traffic model and adjust extra-base density, GDP/runner drag, lineup adjacency, starter escape profile, or bullpen conversion only.
- If an over was downgraded by conversion risk but later goes over through sustained traffic, classify it as `score conversion gate overcorrected`; loosen only the priority cap for similar high-traffic profiles, not the whole U/O model.
- If a low pitch/velocity AVG team wins or covers through HR concentration, keep the AVG penalty but force the next slate to check low-AVG HR path before ranking the opponent `-1.5`.
- If a stable starter collapses against a confirmed damage path, reduce the next slate's starter-stability contribution unless pitch/velocity damage, HR risk, and bullpen conversion also support the pick.
- If a stable or low-walk starter collapses through hits rather than walks, classify it as `no-walk hit-heavy collapse missed`; next slate, do not use low BB totals to protect that starter's side or an under unless K/ground-ball escape and defense also support it.
- If a stable starter suppresses a decent opponent AVG fit for 6+ innings, apply stable starter survival suppression before upgrading that opponent total or side the next day.
- If a starter with poor opponent history survives 5+ innings because current K/BB, HR suppression, workload, and opponent conversion weakness were stronger than the old split, classify it as `bad opponent-history fade overtrusted`; next slate, use opponent history only as context unless current starter risk and confirmed-lineup conversion also support the fade.
- If a starter with K/BB suppression holds a strong pitch/velocity lineup to 0-2 runs, preserve the lineup traffic note but downgrade high-total over, team-total, and plus-handicap conversion unless damage or bullpen-collapse support is clearer.
- If a dominant strikeout starter holds a strong pitch/velocity or hot-cycle lineup scoreless while recording 7+ strikeouts, force the stricter K/BB command suppression gate before ranking the next side, `-1.5`, first-five side, or over from a contact-only edge.
- If a 9.5+ over misses because both starters survive six or more innings or one starter dominates with a 7+ strikeout escape profile, force the starter-survival veto before ranking the next 9.5+ over in the top five.
- If a stable starter collapses against a connected top-six cluster without a major HR event, apply top-six cluster override before using stable starter survival suppression the next day.
- If a low-response lineup scores 5+ early because the starter has WHIP, BB, HR, or short-sample collapse traits, preserve the low response score but force low-response starter collapse exception before ranking the next under or starter-backed side.
- If a modest-response lineup scores 6+ through table-setter traffic, clustered hits, doubles, or lower-order extension, classify it as `modest-response contact chain underweighted`; next slate, keep the pitch/velocity AVG modest but remove hard scoring suppression when the opposing starter is hit-heavy.
- If a short-sample starter game fails through early command or HR volatility, do not transfer a hot batting cycle directly into a top-five side or handicap on the next slate unless bullpen bridge weakness and command/damage risk also confirm it.
- If a short-sample starter fade loses because that starter survives five innings while the other starter collapses, classify it as `short-sample starter side-stack overpromoted`; preserve the short-sample volatility note for totals, but do not rank both moneyline and `-1.5` from the same fade in the next slate unless the other starter's survival path is clean.
- If a short-sample starter suppresses a weak-response lineup for 6+ innings and a projected full-game over fails because stressed bullpen roles are delayed or avoided, classify the same miss as `short-sample starter side-stack overpromoted` with a bullpen-timing note, not as a generic bullpen failure.
- If a missing-mix starter suppresses an opponent for 5+ innings and breaks the opponent side, plus handicap, or over, classify it as `missing-mix starter suppression underweighted`; next slate, treat missing mix as two-way variance and require independent scoring evidence before upgrading the opponent.
- If a team-level batting cycle suppresses a side, underdog, or over but two or more key matchup hitters with strong individual cycles create the scoring, classify it as `key-hitter cycle underweighted`; next slate, run the key-hitter cycle override before using team cycle as a side or under anchor.
- If a side or handicap loses because the selected team had both recent 1-week and 3-day integrated-cycle crash signals, classify it as `recent-cycle crash side underweighted`; next slate, cap that team's moneyline and handicap priority unless key-hitter damage cycles or opponent starter collapse independently clear the cap.
- If a starter-hand batting cycle correctly describes the first five but the opponent scores after the starter exits, classify it as `starter-hand cycle overextended to bullpen`; next slate, use handedness cycle for starter and 5-inning reads only, then switch to integrated cycle and bullpen handedness for full-game scoring floor.
- If a top-six response average was carried by one or two hitters and the team side, `+1.5`, or over failed because the rest of the lineup did not convert, classify it as `pitch/velocity concentration overread`; next slate, check response dispersion before moving a market into the top priority list.
- If a top-five side, handicap, or over is driven by one tiny-sample hitter with a very high pitch/velocity response and the lineup fails to score, classify it as `tiny-sample response overpromoted`; next slate, require a second connected hitter, damage support, or lower-order extension before upgrading the market.
- If a team wins the hit column but fails to score, downgrade hit-volume and AVG-based totals before changing the underlying contact response score.
- If an over misses because one vulnerable starter collapses but the second offense stays at 0-2 runs, classify it as `one-team over second-offense floor overread`; next slate, enforce the one-team over contribution floor before ranking the over.
- If a favorite `-1.5` was downgraded too far only because confirmed-lineup pitch/velocity AVG was modest, but the opposing starter's WHIP/BB/HR mixed collapse creates a blowout, classify it as `volatile starter separation underweighted`; next slate, apply the mixed-collapse exception inside the favorite `-1.5` strict gate.
- If top-six response is strong but side, `-1.5`, or over fails because the lower third cannot extend innings or runner outs erase traffic, classify it as `lower-third extension overread`; preserve the top-six traffic score but downgrade lower-third extension and separation gates.
- If an under misses because the favored team scores 7+ while the opponent stays suppressed, run favorite one-team under break audit before ranking the next 9.5+ under.
- If an under misses because the underdog or lower-projected team scores 7+ through contact, speed, errors, or lower-order extension, run the non-favorite one-team under break audit before ranking the next high-total under.
- If a recent-cycle surge team breaks a side, handicap, or under despite weaker season baseline, classify it as `recent-cycle surge under-break underweighted`; next slate, use the surge only as an under-break or volatility trigger unless starter risk and conversion support independently upgrade side confidence.
- If a hot recent team-cycle side or handicap loses because the opponent's compact HR/extra-base path, starter survival, or separation route mattered more, classify it as `recent team-cycle side overtransferred`; next slate, keep the hot cycle in scoring-floor and U/O volatility but cap side/handicap until damage density and separation pass.
- If an under was ranked while the same game had a live favorite `-1.5`, blowout, or one-team 7+ scoring path, classify it as `under vs favorite separation conflict missed`; next slate, compare under against favorite separation and team-total paths before ranking it.
- If a 7.5-or-lower under misses because one team scores 6+ while the other offense stays suppressed, run low-total under solo-break audit before ranking the next low-total under above side or handicap.
- If an under is ranked mostly because one team's recent cycle is falling, but the other starter allows 5+ runs or the other offense breaks the total by itself, classify it as `team-cycle under overtrusted`; next slate, run Under Path Validation before allowing recent cycle decline to carry the under.
- If a 7.5 full-game over misses by one run after the first-five over path hit through one team's early 6-7 run burst, classify it as `low-total full-game over add-on missed`; next slate, rank 5-inning over above full-game over unless a second-offense floor or late add-on path is explicit.
- If a 10.5+ total goes over with both top-six groups producing and both starters allowing traffic, stop using high 기준점 alone as a downgrade; run the high-total over recheck first.
- If a 10.5+ total goes over through one starter allowing 8+ runs while the opponent contributes only 2-3 runs, run asymmetric high-total over recheck before deleting the next high-total over.
- If a 10.5+ total goes over because one starter allows 7+ runs through hit volume, errors, speed, or lower-third extension rather than home runs, keep the high-total pass guard active next slate; do not require a pure HR path for the one-team break.
- If the run environment was correctly identified but the final recommendation chose a fragile side instead of the cleaner over/team-total, classify it as `scoring-environment wrong market selected`; next slate, run Early-Collapse Total Priority before ranking that side.
- If a total wins mainly because the selected side's own starter or bullpen collapses, keep the total read intact but block that team's next similar moneyline or handicap until Bullpen Win/Loss Conversion and Early-Collapse Total Priority both pass.
- If a missing starter pitch mix creates a major miss, do not place the next missing-mix game in the top-five priority list unless there is a confirmed bullpen-collapse path.
- If bullpen conversion, bridge failure, or stress carryover decides two or more games in one slate, make bullpen notes mandatory in the next slate's game review and cap any side that lacks bullpen support.
- If bullpen-stress over fails because rested bridge arms or role separation suppress late scoring, split bullpen damage from available bullpen quality before upgrading the next over.
- If bullpen-stress over fails because today's starters cover 6+ innings or the stressed roles are not forced into the game early enough, keep bullpen stress active for side/handicap risk but do not upgrade the next full-game over without an explicit starter hook path before the seventh.
- If a pick is downgraded or an over is upgraded because non-core Tier C relievers were used, and the game is later handled by available Tier A/B arms, classify it as `bullpen role-tier overweighted`; reduce only the Tier C usage weight, not the entire bullpen module.
- If a moneyline side loses after its starter creates or protects an early lead but the sixth-to-eighth bridge allows 3+ runs, classify it as `bullpen-bridge moneyline overtrusted`; keep the starter and early scoring read but cap the next similar moneyline unless bridge quality also supports it.
- If a 5-inning side is correct but the full-game side loses or draws because the sixth-to-ninth bullpen allows 3+ runs, classify it as `first-five lead protection overtrusted`; next slate, force the First-Five Lead Protection Gate and rank the 5-inning side or cleaner total above the full-game side unless bullpen protection clearly passes.
- If a 5-inning side behind a strong starter fails because the opponent top six produces 4+ early runs from broad pitch/velocity resistance, classify it as `first-five strong-starter resistance underweighted`; next slate, cap strong-starter 5-inning sides until the opponent top-six resistance and conversion checks pass.
- If a full-game under misses after the first-five read was correct because a multi-run script exposed Tier C/D or low-trust relievers late, run blowout-script late bullpen under break before extending the next first-five under into a full-game under.
- If a `+1.5` pick fails because the underdog created traffic but lacked run conversion or exposed a weak bridge bullpen, force plus-handicap conversion gate and bridge-bullpen handicap veto before ranking the next underdog handicap.
- If a `+1.5` pick fails because the selected underdog starter allows 6+ runs or creates an early 4+ run deficit, force the plus-handicap starter-collapse veto before applying close-game handicap priority on the next slate.
- If a `+1.5` pick fails because the underdog's traffic comes in one isolated inning and GDP, runner outs, or early deficit prevents cover pressure, classify it as `plus-handicap traffic-to-cover conversion overread`; next slate, require a 4-run floor instead of a 3-run floor before ranking that underdog handicap.
- If a `+1.5` pick fails because the favorite wins by 2+ through compact HR/extra-base damage or late add-on scoring without broad traffic, classify it as `plus-handicap opponent separation missed`; next slate, audit the favorite separation path before ranking the underdog cover.
- If a `+1.5` pick fails late in an otherwise low-scoring game because the selected team had limited Tier A/B relief, keep the under read separate and block that team's next full-game `+1.5` unless starter length or remaining bridge quality protects the cover.
- If an underdog `+1.5` fails while the same game's over wins because that underdog starter or bridge was the collapse source, classify it as `over-script plus-handicap conflict missed`; rank the over or favorite team-total first next time unless the underdog starter survival and scoring floor independently pass.
- If a low-total underdog wins or covers with 2-3 runs because the favorite offense is capped, apply the low-total plus-handicap exception before suppressing the next underdog `+1.5`.
- If a playable underdog moneyline side also has a cleaner same-side `+1.5`, do not omit the handicap from the integrated list; compare them and rank the cleaner market. Do not apply this to a market favorite.
- If favorite `-1.5` fails while favorite moneyline wins because the underdog clusters contact for 3-4 runs, force clustered-contact cover risk before ranking the next favorite handicap.
- If a 5-inning over misses because a risky starter survives five innings with 0-2 runs, force the 5-inning over strict gate before ranking the next 5.5+ first-five over.
- If a 5-inning over wins but the projected collapse starter was wrong, preserve the 5-inning total direction but block any side or handicap upgrade that depended on the wrong starter being the collapse source.
- If a 5-inning side misses or only ties because early traffic does not become a lead, classify it as `first-five traffic-to-lead conversion overread`; require top-six adjacency, damage, speed, or lower-third extension before ranking the next first-five side above `중`.
- If a 5-inning under misses because one starter combines BB traffic with HR/hard-contact damage, run the 5-inning under BB-HR break audit before ranking the next first-five under near the top.
- If a 5-inning under misses through multiple early solo HR or HR clusters despite weak lineup-wide response AVG, classify it as `5-inning under HR concentration missed`; preserve the AVG traffic read but force the HR/SLG concentration gate before the next top-three first-five under.
- If a 5-inning under misses because one vulnerable starter allows 4+ early runs while the full-game under still survives through opponent suppression, classify it as `5-inning under one-starter break missed`; keep the full-game under read separate and block automatic transfer to first-five under next time.
- If an under or downgraded over loses because a low-HR starter is beaten by clustered singles, doubles, BB, or HBP traffic, classify it as `HR suppression mistaken for run suppression`; keep the HR-suppression note but lower its under weight unless hit-volume and extra-base traffic are also suppressed.
- If a first-five over was ranked mostly because of full-game bullpen collapse risk and misses before those bullpens appear, classify it as `bullpen-driven first-five over overpromoted`; keep the full-game bullpen path but remove it from first-five over scoring unless early bridge exposure is likely.
- If an underdog wins through speed, errors, or lower-order pressure, force the next slate to explicitly check speed/defense pressure before suppressing that underdog's offense.
- If 5-inning side is correct but full-game side fails, strengthen the 5-inning/full-game split rather than treating the side model as entirely wrong.

The review output should state the primary miss cause and the adjustment that will carry into the next analysis.

## Approved Repeated-Error Enforcement

This overlay changes execution order only. It reuses the existing starter,
data-uncertainty, run-conversion, and segment-translation owners. No new scoring weight is created, and the same evidence cannot be scored again under this
overlay.

Apply the approved checks in this order before integrated priority ranking:

1. `PRESERVE_STARTER_COLLAPSE_TAIL`: Module 2 must retain the live early-collapse
   tail after stable season means and survival evidence are applied. The tail
   changes uncertainty and the score distribution; it is not a second starter
   penalty.
2. `NEUTRALIZE_LOW_CONFIDENCE_DIRECTION`: missing, tiny-sample, or low-confidence
   evidence returns to its owner prior and widens uncertainty only. It cannot
   create a favorable or unfavorable mean adjustment by itself.
3. `ENFORCE_RUN_CONVERSION_GATE`: Modules 3 and 5 must pass the same
   contact-to-damage-to-conversion result to full-game side, exact `+/-1.5`,
   first-five side/total, and full-game total. Contact or traffic uplift without
   damage and conversion support cannot promote a team exposure or an over.
4. `ENFORCE_F5_SIDE_TOTAL_CONSISTENCY`: after Module 9 produces first-five side
   and total distributions, compare them before Module 10 ranks products. If
   the selected first-five side retains a realistic 4+ run path through the
   opposing starter's collapse tail, block that game's first-five under from
   integrated priority while preserving both raw product probabilities.
5. `BLOCK_WEAK_UNDER_WITH_LOW_BULLPEN_CONFIDENCE`: preserve the full-game total
   projection, but block an under from integrated priority when its edge above
   50% is no more than 5 percentage points and either bullpen confidence is
   below 0.20. This is a priority gate, not another bullpen or total penalty.
6. `BLOCK_NEWCOMER_SAMPLE_DEPENDENCY`: when a starter has at most 45 recorded
   outs and at most 200 pitch-mix opportunities, block priorities that depend
   on that starter's team winning or covering and block first-five/full-game
   unders that depend on the starter surviving. Preserve the displayed product
   probabilities and widen no additional scoring component. When a V2 block
   is applied to the integrated V1 ranking, require the blocked direction,
   team, and exact market line to match the V1 selection. For handicap
   products, derive that identity from the final displayed cover selection
   after any probability-based team/line flip, not from the raw market team.
7. `MONITOR_V1_F5_UNDER_BIAS`: record every V1 first-five under and its official
   result in the audit summary only when the immutable audit evidence carries
   a V1 source marker. Do not calibrate or suppress the product until at least
   30 eligible results exist; at 30, mark the sample `review_ready` for a
   separately approved adjustment.
8. `BLOCK_INTEGRATED_SIDE_FAMILY_CONFLICT`: if V1 and V2 agree on the full-game
   moneyline team but prefer opposite teams at exact +/-1.5, remove both
   full-game side-family products from integrated priority. Keep each model's
   raw selections visible and leave first-five products unchanged.
