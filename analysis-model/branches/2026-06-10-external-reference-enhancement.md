# Branch: External Reference Enhancement

Created: 2026-06-10
Status: testing

## Hypothesis

The current model can improve if public external baseball references are used as structured cross-checks, not as replacement predictions.

The enhancement keeps the approved 10-module model intact and adds three reference paths:

1. STATIZ baseline strength and discrepancy audit.
2. Visual Baseball pitch/shape and hitter-type expansion.
3. PreviewN external consensus and market-context audit.

These references must not override the model by themselves. They should either strengthen an already-supported internal read, expose a missing subcheck, or trigger re-analysis when the model and a credible external baseline strongly disagree.

## Source Review

### STATIZ

Useful information found:

- WAR leaderboard and component WAR: starting, relief, batting, running, fielding, replacement, and RAA.
- Batter leaderboards: AVG, OBP, SLG, RBI, runs, HR, steals.
- Pitcher leaderboards: ERA, WHIP, FIP, strikeouts, wins, saves.
- Team standings with games, wins/losses, win rate, runs scored, and runs allowed.
- STATIZ win-probability page explaining that its prediction uses regular-season record, head-to-head, recent win rate, and starting-pitcher performance, and that prediction is updated twice: after starters are announced and after lineups are registered.
- Starter comparison fields: innings, win/loss, ERA, WHIP, opponent batting average, strikeouts, walks, WAR, head-to-head record, opponent ERA, opponent OPS allowed, and opponent WHIP.
- Team preview fields: team AVG, OPS, ERA, WHIP, recent head-to-head.
- Team strength comparison fields: team runs, runs allowed, oWAR, dWAR, starter WAR, and bullpen WAR.
- Matchup hitter information such as opponent-specific OPS.

Model use:

- Use STATIZ as a baseline-strength audit for Modules 2, 4, 5, 6, and 10.
- Use FIP vs ERA gaps to identify regression risk, sequencing luck, HR damage, or defense dependence.
- Use oWAR/dWAR/starter WAR/bullpen WAR to prevent over-weighting only one component of team strength.
- Use STATIZ prediction probability only after the internal pick is complete. It can trigger a re-check, but it cannot directly change the pick.
- Treat head-to-head and opponent-specific OPS as `약반영` unless the sample is large enough and the current starter/lineup context matches.

### Visual Baseball

Useful information found:

- League hitter and pitcher distribution views with percentile-style comparison.
- Recent form change: recent 5 games vs season average, with sample filters for recent and season participation.
- Pitch style map: one point per pitcher-pitch, point size by usage rate, filters by season, pitcher hand, and pitch-count threshold.
- Pitch detail fields: pitch type, velocity, horizontal/vertical movement, release height, and drop angle.
- ERA top pitcher pitch data by pitch type.
- WHIP vs ERA efficiency view, including the note that low WHIP with high ERA can indicate home-run damage.
- OBP vs SLG decomposition to separate on-base hitters from power hitters.
- Innings vs BAA view to separate durable contact suppressors from short-sample or relief profiles.

Model use:

- Expand Module 3 from pitch/velocity response into pitch-shape response: velocity band, movement family, release height, and drop-angle fit.
- Split hitter response into contact fit, damage fit, and conversion fit, matching current main-model language.
- Add pitcher-shape deception checks when a hitter's aggregate pitch AVG looks strong but the pitch shape differs from the usual category average.
- Use recent form change to flag short-term hot/cold movement, but keep sample-size caps when recent plate appearances are thin.
- Use OBP vs SLG decomposition to decide whether a lineup can create traffic, damage, or both.
- Use WHIP vs ERA and innings vs BAA views to classify starters into stable ace, traffic survivor, HR-risk low-WHIP type, hit-heavy risk, short-sample suppressor, or inefficient starter.

### PreviewN

Useful information found:

- Korea baseball page exposes current KBO matchup context, but public text extraction is limited because the main content appears dynamic.
- PreviewN navigation exposes Today, Community, VIP Club, member analysis, PreviewN expected picks, and purchase/odds analysis.
- The purchase/odds page is explicitly market-oriented and may include league filters, matchup/result columns, and odds-related information when populated.

Model use:

- Use PreviewN only as an external-consensus and slate-context audit.
- Do not use PreviewN odds, purchase rate, or market direction to alter win/loss prediction.
- If PreviewN expected pick or public consensus strongly disagrees with the model, rerun internal Modules 1-10 and identify the exact source of disagreement.
- If the disagreement is explained only by odds, popularity, or market movement, keep the model pick unchanged and note `외부 컨센서스 불일치: 배당/구매율성, 예측 근거 제외`.
- If the disagreement reveals missed lineup, starter, injury, weather, or bullpen information, update only the relevant internal module and rerank.

## Trigger Condition

Activate this branch when at least one is true:

- STATIZ team strength or starter comparison sharply disagrees with the current model read.
- A starter has an ERA/FIP/WHIP/BAA profile that suggests hidden regression, HR damage, or defense dependence.
- Visual Baseball shows a pitcher-pitch shape that differs materially from the generic pitch category used in the pitch/velocity table.
- Visual Baseball recent form or OBP/SLG split changes whether a lineup is traffic-based, damage-based, or conversion-supported.
- The model has a strong side, handicap, or U/O pick, but an external consensus source points the other way.
- A high-priority pick depends on one module only, especially pitch response, starter WHIP, or recent team OPS.

## Proposed Subchecks

### STATIZ Baseline Strength Audit

Run after Modules 2, 4, 5, and 6, before Module 10 ranking.

Check:

- Team run differential: runs scored minus runs allowed.
- oWAR vs dWAR split.
- Starter WAR vs bullpen WAR split.
- Team AVG/OPS vs team ERA/WHIP.
- Starter ERA, WHIP, FIP, BAA, K, BB, WAR.

Rules:

- If a team looks strong only by win rate but has weak run differential or weak component WAR, cap full-game moneyline at `중`.
- If a favorite has strong starter WAR but weak bullpen WAR, prefer 5-inning side over full-game side unless bullpen availability is clean.
- If bullpen WAR and recent bullpen stability disagree, trust recent role/usage context for today's pick and keep WAR as a baseline note.
- If a team has strong oWAR but poor dWAR or defense, downgrade favorite `-1.5` and full-game under.

### FIP/ERA Regression Split

Add inside Module 2.

Classify:

| Profile | Read |
|---|---|
| Low ERA + high FIP | Regression or HR/BB risk; avoid strong under/side unless command and contact suppression support it |
| High ERA + low FIP | Possible rebound; avoid overreacting to recent runs allowed |
| Low WHIP + high ERA | HR/slugging damage path; run HR under veto and multi-HR starter side trap |
| High WHIP + low ERA | Traffic survivor; run WHIP 1.40 cascade and GDP/run-conversion suppression |
| High BAA + normal BB | Hit-heavy collapse watch, not BB-only segmentation |

### Pitch-Shape Response Split

Add inside Module 3.

Before using a pitch/velocity AVG edge, check:

- Is the pitcher pitch shape ordinary for that pitch type, or unusual by movement/release/drop?
- Does the hitter's success come against that exact velocity and movement family, or only against the generic pitch name?
- Is the pitch usage high enough to matter?
- Is the pitch a setup pitch or a putaway pitch?
- Does the starter have an alternate pitch that attacks the lineup's weak zone?

Rules:

- If the model only has generic pitch AVG and not shape-specific data, mark `shape 미확보` and cap the pitch edge at one tier below normal.
- If the starter's main pitch has unusual movement or release that Visual Baseball flags as distinct, reduce hitter historical pitch AVG unless shape-matched evidence exists.
- If the lineup has damage-supported response to the exact pitch shape and velocity band, upgrade total volatility and HR path before side confidence.

### OBP/SLG Role Segmentation

Add inside Modules 4 and 5.

Classify top-six hitters:

| Type | Model effect |
|---|---|
| High OBP + high SLG | Full scoring engine; supports side, handicap, and over |
| High OBP + low SLG | Traffic engine; needs conversion, speed, or lower-order support |
| Low OBP + high SLG | Two-swing risk; supports HR traps more than broad over |
| Low OBP + low SLG | Suppression path; downgrades lineup connectivity |

Rules:

- Do not treat OPS as one thing. Split whether the value comes from OBP or SLG.
- For over picks, require at least one traffic path and one damage path, or a clear bullpen-collapse path.
- For underdog +1.5, OBP/speed pressure can matter even when SLG is weak.
- For favorite `-1.5`, high SLG without OBP depth is not enough unless bullpen/defense also supports add-on runs.

### External Consensus Discrepancy Audit

Run after the model produces an initial integrated priority list.

Check:

- STATIZ win probability vs model side.
- STATIZ preview narrative vs model's primary module cause.
- PreviewN expected pick or public/member analysis if visible.
- PreviewN purchase/odds analysis only as a market-noise flag, not prediction evidence.

Rules:

- If internal model and external baseline disagree by a large margin, rerun Modules 1-10 once and write the disagreement cause.
- If the cause is missed data, update the relevant internal module.
- If the cause is different weighting but no missed data, keep the original model pick and downgrade confidence by at most one tier.
- If the cause is market direction, odds, or purchase rate only, do not change the pick.
- Never rank an external-consensus pick above an internally supported pick unless the re-analysis finds internal evidence.

## Expected Effect

Win/loss:

- Reduce overconfidence in teams whose surface record is stronger than component strength.
- Catch rebound starters when ERA is worse than FIP and command indicators remain stable.
- Catch fragile favorites with starter edge but bullpen/defense weakness.

Full-game handicap:

- Improve favorite `-1.5` filtering by requiring component strength beyond moneyline edge.
- Raise underdog `+1.5` when OBP, speed, defense pressure, or bullpen split supports a close-game path.

Full-game U/O:

- Improve HR and damage-path detection from low-WHIP/high-ERA or shape-specific pitch risk.
- Avoid overs based only on OPS when the lineup is OBP-only or SLG-only without conversion support.
- Separate broad scoring environments from one-team or two-swing volatility.

5-inning markets:

- Improve starter regression and survival classification through FIP/ERA/BAA and pitch-shape checks.
- Prevent generic pitch AVG from overrating a lineup against unusual movement/release profiles.

Priority list:

- Add one required note for top-five picks: `외부 기준선 점검: 일치 / 불일치-재검토완료 / 미확보`.
- If top-five pick conflicts with STATIZ or PreviewN consensus, include a one-line reason why the internal model keeps, downgrades, or passes.

## Required Output Additions

For each game, add a compact reference audit after the pitch/velocity response table:

| Game | STATIZ baseline | Visual Baseball shape/form | PreviewN/consensus | Model action |
|---|---|---|---|---|
| Team A @ Team B | component edge, starter/bullpen split | contact/damage/shape note | agree/disagree/미확보 | keep/downgrade/rerun/pass |

For each top-five priority pick, add:

- Primary internal module.
- External reference status.
- If disagreement exists, the exact reason the model did or did not change.

## Guardrails

- Odds never influence win/loss prediction.
- PreviewN purchase rate, odds, or market direction cannot create, flip, or upgrade a pick.
- STATIZ win probability cannot create, flip, or upgrade a pick by itself.
- External references cannot be counted as duplicate weight for the same evidence already scored in the internal module.
- If external data is unavailable, dynamic-only, outdated, or not lineup-specific, mark it `미확보` or `약반영`.
- Do not merge this branch into `main.md` until at least three slates show that discrepancy audits reduce misses without causing external-consensus overfitting.

## Test Games

- 2026-06-10: Apply to full KBO slate when lineup, starter, and 기준점 data are available.
- Next three completed slates: Compare original model priority list vs enhanced branch priority list.

## Review

Pending. Review should classify whether this branch improved any miss through:

- STATIZ component-strength correction.
- FIP/ERA regression split.
- Visual Baseball pitch-shape correction.
- OBP/SLG role segmentation.
- External consensus discrepancy rerun.

Also record false positives where external-reference checks caused unnecessary downgrades.

## Merge Decision

- `keep testing`

## Source Notes

- STATIZ home and record pages showed WAR components, team standings, batter leaderboards, pitcher leaderboards, FIP, WHIP, and recent results.
- STATIZ prediction page showed win-probability methodology, starter comparison, team preview metrics, team strength comparison, and matchup hitter information.
- Visual Baseball showed recent form, pitch-style maps, pitch movement/release/drop-angle descriptions, WHIP vs ERA, OBP vs SLG, and innings vs BAA views.
- PreviewN Korea baseball and odds pages showed dynamic KBO slate context and market/consensus-oriented sections, but public extraction was limited.
