# V2 Live Input Calibration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Restore source-backed bullpen confidence and calibrate V2 live scoring and park context to frozen training evidence.

**Architecture:** Pure parsing and aggregation helpers will be added to the daily bundle builder and a focused park-factor builder. Core live offense will consume a fitted run-conversion prior, while context retains neutral fallbacks for unavailable defense and catcher evidence.

**Tech Stack:** Python 3.14, unittest, PyArrow, Pydantic, immutable JSON V2 source bundles.

## Global Constraints

- Never use odds or market totals as baseball-model features.
- Read only evidence captured before the target game's first pitch.
- Do not fabricate pitcher appearances, weather, defense, or catcher estimates.
- Keep the original 2026-07-22 pregame snapshot immutable and publish reruns to new output roots.

---

### Task 1: Bullpen History Adapter

**Files:**
- Modify: `tools/build_daily_v2_bundle.py`
- Test: `tests/model_v2/test_daily_replay_bundle.py`

**Interfaces:**
- Produces: `index_naver_pitcher_history(paths, target_date) -> dict[str, dict]`
- Consumes: cached Naver record envelopes and today's Naver bullpen roster.

- [ ] Add a failing test with two prior appearances and assert latest `gameCount`, saves, and correctly dated recent pitch counts.
- [ ] Run `python -m unittest tests.model_v2.test_daily_replay_bundle -v` and confirm the helper is missing.
- [ ] Implement strict pre-date filtering, duplicate-game suppression, and pitcher-history merging.
- [ ] Update `_bullpen` to emit season role/sample fields for rostered relievers while retaining frozen role tiers.
- [ ] Rerun the focused test and confirm it passes.

### Task 2: Fitted Run-Conversion Baseline

**Files:**
- Modify: `analysis_tools/model_v2/offense.py`
- Modify: `analysis_tools/model_v2/live_input.py`
- Test: `tests/model_v2/test_offense.py`
- Test: `tests/model_v2/test_live_input.py`

**Interfaces:**
- Produces: `_team_run_conversion_prior(priors) -> float`
- Consumes: fitted `team-game-segment` label means `runs` and `traffic`.

- [ ] Add a failing test proving league-average input uses an explicit run-conversion baseline.
- [ ] Add a failing live-input test proving fitted runs divided by traffic is passed to offense projection.
- [ ] Replace the `0.21` intercept with `league["run_conversion"]`, validate it as a rate, and inject the fitted prior.
- [ ] Run offense and live-input tests and confirm they pass.

### Task 3: Frozen Park Context

**Files:**
- Create: `tools/build_park_factors.py`
- Create: `tests/model_v2/test_park_factor_builder.py`
- Modify: `tools/build_daily_v2_bundle.py`
- Modify: `analysis_tools/model_v2/context.py`
- Modify: `tests/model_v2/test_context.py`
- Generate: `data/fitted/park-factors-2024-2025.json`

**Interfaces:**
- Produces: `build_park_factors(rows, seasons=(2024, 2025), prior_team_games=60) -> dict`
- Produces: daily `game-context.json` bundle referenced by the strict manifest.

- [ ] Add failing tests for season filtering, shrinkage, and closed-roof weather handling.
- [ ] Implement venue grouping and shrink traffic, extra-base-hit, and home-run ratios toward `1.0`.
- [ ] Generate the frozen artifact from the current training generation.
- [ ] Add `game_context` references and payload generation to the daily bundle.
- [ ] Run park, context, and live-input tests and confirm they pass.

### Task 4: Replay and Verification

**Files:**
- Generate: `data/pregame/2026-07-22/v2-input-calibrated/`
- Generate: `data/model-v2-replay/2026-07-22-calibrated/`
- Generate: `reports/model_v2/2026-07-22-calibrated/`
- Create: `data/pregame/2026-07-22/v2-calibration-comparison.md`

**Interfaces:**
- Consumes: Tasks 1-3 outputs.
- Produces: before/after confidence and expected-score comparison.

- [ ] Build a new strict input root and verify every `SHA256SUMS` entry.
- [ ] Run the slate in `replay` mode because first pitch has passed.
- [ ] Assert four projected games, zero blocked games, nonzero bullpen confidence, and source-backed classification.
- [ ] Compare expected totals and product directions against the frozen pre-change V2 slate.
- [ ] Run all model V2 tests and report exact pass/fail counts.
