# V2 Live Input Calibration Design

## Goal

Remove the false zero-confidence bullpen state, align live run conversion with the fitted training population, and provide versioned park context without using market lines as model features.

## Bullpen Evidence

The daily bundle builder will index cached Naver `record.json` files strictly before the target game date. For each pitcher it will retain the latest season `gameCount`, saves, ERA, and the last seven days of actual pitch counts. Today's Naver bullpen roster is the identity boundary. Frozen tier labels from the final snapshot and the latest trusted bullpen cache remain role evidence; Naver season appearances are sample-size evidence.

The emitted reliever contract will include `appearances`, `high_leverage_appearances`, `save_opportunities`, `holds`, `recent_appearances`, and `component_quality`. A missing season row will remain visible as missing evidence and will never be replaced with a fabricated appearance count.

## Run Conversion

Live offense conversion will use the fitted `team-game-segment` ratio `mean(runs) / mean(traffic)` as its neutral baseline. Pitch response, power, adjacency, and runner drag continue to modify that baseline. This replaces the unrelated hard-coded `0.21` conversion intercept while preserving the fitted artifact as the only calibration authority.

Market totals and odds are prohibited from this calculation. They remain evaluation thresholds only.

## Park Context

A frozen park-factor artifact will be built from 2024 and 2025 training rows only. Full-game traffic, extra-base hits, and home runs will be grouped by venue and shrunk toward league average. The daily builder will emit one `game_context` bundle with a version, effective timestamp, venue ID, roof state, and the three multipliers.

Weather is included only when a pregame source snapshot exists. Defense and catcher estimates remain missing until a stable source is available; the existing neutral fallback and visible uncertainty flags are retained. A closed roof will not be penalized for missing outdoor weather.

## Validation

Tests must prove that season appearances no longer default to zero when cached evidence exists, the neutral live damage baseline equals the fitted run-conversion prior, closed-roof context does not require weather, park factors use only 2024-2025 rows, and market thresholds cannot affect baseball hashes or expected runs.

The 2026-07-22 slate will be rerun in replay mode from its frozen pregame sources. The result must show positive bullpen confidence for covered teams, higher context confidence when a park factor exists, and a materially reduced all-game under bias without changing source timestamps.
