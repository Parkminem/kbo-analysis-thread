# V2 Repeated Error Shadow Guardrails Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add the approved starter-survival, late-bullpen-tail, and isolated three-day-cold corrections to V2 SHADOW without changing V1 authority.

**Architecture:** Extend the existing V2 feature, live-input, simulation, market, and report contracts. Reuse current starter and bullpen projections; the only new bullpen variance signal is low-leverage exposure, so existing quality, availability, and uncertainty are not counted twice. All changes remain replayable through frozen `priority_context` evidence.

**Tech Stack:** Python 3.14 virtual environment, Pydantic, PyYAML, unittest, deterministic Monte Carlo simulation.

---

## File Map

- `analysis_tools/model_v2/config.py`: typed SHADOW thresholds.
- `config/model_v2.yaml`: approved initial SHADOW values.
- `analysis_tools/model_v2/features.py`: isolated three-day cold suppression.
- `analysis_tools/model_v2/live_input.py`: late-tail simulation fields and frozen market evidence.
- `analysis_tools/model_v2/simulation.py`: mean-preserving late-only variance.
- `analysis_tools/model_v2/market.py`: starter-survival and weak-under priority blocks.
- `analysis_tools/pregame_operations/report.py`: confirmed-report contract and Korean labels.
- `analysis_tools/model_v2/live_report.py`: standalone V2 Korean reason rendering.
- Corresponding files under `tests/model_v2/` and `tests/pregame_operations/`: behavior and contract tests.

### Task 1: Configuration Contract

**Files:**
- Modify: `analysis_tools/model_v2/config.py`
- Modify: `config/model_v2.yaml`
- Modify: `analysis_tools/model_v2/market.py`
- Modify: `analysis_tools/pregame_operations/report.py`
- Test: `tests/model_v2/test_config.py`
- Test: `tests/model_v2/test_market.py`
- Test: `tests/pregame_operations/test_report.py`

- [ ] **Step 1: Write failing configuration tests**

Assert the repository config contains:

```python
{
    "starter_survival_minimum_edge": 0.08,
    "starter_uncertainty_threshold": 0.35,
    "full_game_bullpen_tail_advantage": 0.10,
    "late_bullpen_tail_risk_threshold": 0.35,
}
```

and `live.bullpen_late_tail_variance_weight == 0.45`. Add rejection cases for values outside the documented ranges, including a starter uncertainty threshold above `4.0`.

- [ ] **Step 2: Run the tests and verify RED**

Run:

```bash
.venv/bin/python -m unittest \
  tests.model_v2.test_config \
  tests.model_v2.test_market \
  tests.pregame_operations.test_report -v
```

Expected: failures for undeclared configuration fields.

- [ ] **Step 3: Add the strict fields, YAML values, and exact-set consumers atomically**

Use `Field(ge=0.0, le=1.0)` for probability/risk thresholds and `Field(ge=0.0, le=4.0)` for raw starter uncertainty.
Update `_priority_guardrail_context()` and `_PRIORITY_GUARDRAIL_FIELDS` in the
same change so no intermediate commit rejects the expanded policy. Parse and
return the new fields without activating their behavior yet. Do not add either
new SHADOW reason to `_INTEGRATED_GUARDRAIL_REASONS`.

- [ ] **Step 4: Run the tests and verify GREEN**

Run:

```bash
.venv/bin/python -m unittest \
  tests.model_v2.test_config \
  tests.model_v2.test_market \
  tests.pregame_operations.test_report -v
```

- [ ] **Step 5: Commit**

```bash
git add analysis_tools/model_v2/config.py config/model_v2.yaml analysis_tools/model_v2/market.py analysis_tools/pregame_operations/report.py tests/model_v2/test_config.py tests/model_v2/test_market.py tests/pregame_operations/test_report.py
git commit -m "feat: configure V2 shadow error guardrails"
```

### Task 2: Isolated Three-Day Cold Suppression

**Files:**
- Modify: `analysis_tools/model_v2/features.py`
- Test: `tests/model_v2/test_features.py`
- Test: `tests/model_v2/test_live_input.py`

- [ ] **Step 1: Write failing feature tests**

Add one case where a PA-eligible three-day rate is below season while longer windows are at or above season. Assert:

```python
result["three_day_sample_eligible"] is True
result["three_day_model_eligible"] is False
result["three_day_cold_suppressed"] is True
```

and the residual equals a calculation with the three-day row omitted. Add a second case where longer windows are also below season and assert the three-day cold remains modeled. Cover no eligible longer window and exact season equality.

- [ ] **Step 2: Run focused tests and verify RED**

Run: `.venv/bin/python -m unittest tests.model_v2.test_features -v`

Expected: missing keys or an incorrectly modeled isolated cold window.

- [ ] **Step 3: Implement confirmation in `build_recency_features`**

Calculate the non-three-day weighted rate using the existing opportunity and decay weights. Suppress only a sample-eligible negative three-day residual lacking longer-window confirmation. Keep positive and season-equal behavior unchanged.

- [ ] **Step 4: Update empty/live detail contracts**

Add neutral defaults for both new booleans in `_empty_recency()` and verify traffic/damage plus overall/opposing-hand compilation remains independent.

- [ ] **Step 5: Run focused tests and verify GREEN**

Run: `.venv/bin/python -m unittest tests.model_v2.test_features tests.model_v2.test_live_input -v`

- [ ] **Step 6: Commit**

```bash
git add analysis_tools/model_v2/features.py analysis_tools/model_v2/live_input.py tests/model_v2/test_features.py tests/model_v2/test_live_input.py
git commit -m "feat: suppress isolated three-day batting cold"
```

### Task 3: Late Bullpen Tail Simulation

**Files:**
- Modify: `analysis_tools/model_v2/live_input.py`
- Modify: `analysis_tools/model_v2/simulation.py`
- Modify: `tests/fixtures/model_v2/simulation_input.json`
- Test: `tests/model_v2/test_live_input.py`
- Test: `tests/model_v2/test_simulation.py`

- [ ] **Step 1: Write failing live-input tests**

Assert compiled bullpen simulation exposes:

```python
late_tail_risk == projection.low_leverage_exposure
late_tail_sigma == config_weight * late_tail_risk
```

and that priority context preserves per-side `risk`, `variance_weight`, and `effective_sigma`.

- [ ] **Step 2: Write failing simulation isolation tests**

Change only `late_tail_sigma`; assert exact equality of `first_five` draws, a
changed full-game distribution, full-game mean delta at most `0.20`, and a
wider `p90 - p50` upper tail. Patch `_mean_preserving_lognormal` in a direct
unit test and capture the sigma passed by `_late_score()` to prove
`effective_sigma` is actually consumed. Keep `late_tail_risk` constant in the
sigma-only acceptance test so a changed seed cannot create a false positive.

- [ ] **Step 3: Run focused tests and verify RED**

Run: `.venv/bin/python -m unittest tests.model_v2.test_live_input tests.model_v2.test_simulation -v`

- [ ] **Step 4: Compile the incremental tail fields**

Set risk from low-leverage exposure only. Do not include late quality, availability penalty, or uncertainty in the new risk formula.

- [ ] **Step 5: Apply mean-preserving late-only variance**

Add effective sigma to `_late_score()` and exclude both new late-only keys in `_without_late_bullpen()` so first-five seed material is unchanged.

- [ ] **Step 6: Run focused tests and verify GREEN**

Run: `.venv/bin/python -m unittest tests.model_v2.test_live_input tests.model_v2.test_simulation -v`

- [ ] **Step 7: Commit**

```bash
git add analysis_tools/model_v2/live_input.py analysis_tools/model_v2/simulation.py tests/fixtures/model_v2/simulation_input.json tests/model_v2/test_live_input.py tests/model_v2/test_simulation.py
git commit -m "feat: model incremental late bullpen tail risk"
```

### Task 4: Starter Survival and Weak-Under Market Gates

**Files:**
- Modify: `analysis_tools/model_v2/live_input.py`
- Modify: `analysis_tools/model_v2/market.py`
- Test: `tests/model_v2/test_live_input.py`
- Test: `tests/model_v2/test_market.py`

- [ ] **Step 1: Write failing starter evidence tests**

Assert `priority_context.starter_survival` contains exact home/away mappings with expected outs, exit-before-five, and raw uncertainty. Include a raw uncertainty above `1.0` and assert it remains unclamped.

- [ ] **Step 2: Write failing market gate tests**

Cover fragile first-five selection, robust survival edge, preserved full-game side with bullpen tail advantage, blocked full-game side without the advantage, displayed handicap probability flip, and divergent product selections.

- [ ] **Step 3: Write failing weak-under tail tests**

Assert a marginal under at the inclusive edge is blocked by high tail risk, a stronger under remains eligible, and low confidence wins when both existing and new conditions hold.

- [ ] **Step 4: Run focused tests and verify RED**

Run: `.venv/bin/python -m unittest tests.model_v2.test_live_input tests.model_v2.test_market -v`

- [ ] **Step 5: Implement strict evidence parsers and blocks**

Reuse product-specific selected-side helpers. Evaluate first-five, full-game side, and displayed handicap independently. Emit only:

```text
starter_survival_uncertainty_gate
weak_under_late_bullpen_tail_risk
```

- [ ] **Step 6: Run focused tests and verify GREEN**

Run: `.venv/bin/python -m unittest tests.model_v2.test_live_input tests.model_v2.test_market -v`

- [ ] **Step 7: Commit**

```bash
git add analysis_tools/model_v2/live_input.py analysis_tools/model_v2/market.py tests/model_v2/test_live_input.py tests/model_v2/test_market.py
git commit -m "feat: gate fragile starter and late-tail priorities"
```

### Task 5: Frozen Artifact and Korean Report Contracts

**Files:**
- Modify: `analysis_tools/pregame_operations/report.py`
- Modify: `analysis_tools/model_v2/live_report.py`
- Test: `tests/pregame_operations/test_report.py`
- Test: `tests/model_v2/test_live_pipeline.py`
- Test: `tests/model_v2/test_live_pipeline_cli.py`

- [ ] **Step 1: Write failing confirmed-report diagnostic tests**

Assert both new machine reasons render as:

```text
선발 생존 우위가 불확실해 우선순위 제외
후반 불펜 꼬리 위험과 근소한 언더가 겹쳐 우선순위 제외
```

Do not add either reason to `_INTEGRATED_GUARDRAIL_REASONS`. Assert V1
integrated priority rows are byte-for-byte equivalent before and after adding
the new V2 market blocks; only the V2 diagnostic limitation text may change.

- [ ] **Step 2: Write failing artifact/live-report tests**

Assert source-backed output retains full starter and bullpen tail evidence under
`priority_context`, including effective sigma. For each new reason, assert the
exact Korean label is present and the raw machine name is absent; absence alone
is not sufficient.

- [ ] **Step 3: Run focused tests and verify RED**

Run:

```bash
.venv/bin/python -m unittest \
  tests.pregame_operations.test_report \
  tests.model_v2.test_live_pipeline \
  tests.model_v2.test_live_pipeline_cli -v
```

- [ ] **Step 4: Update strict contracts and shared labels**

Preserve fail-closed behavior when required evidence is malformed. Translate both new reason names deterministically in confirmed and standalone reports.

- [ ] **Step 5: Run focused tests and verify GREEN**

Run:

```bash
.venv/bin/python -m unittest \
  tests.pregame_operations.test_report \
  tests.model_v2.test_live_pipeline \
  tests.model_v2.test_live_pipeline_cli -v
```

- [ ] **Step 6: Commit**

```bash
git add analysis_tools/pregame_operations/report.py analysis_tools/model_v2/live_report.py tests/pregame_operations/test_report.py tests/model_v2/test_live_pipeline.py tests/model_v2/test_live_pipeline_cli.py
git commit -m "feat: publish V2 shadow guardrail evidence"
```

### Task 6: Replay and Regression Verification

**Files:**
- Modify only if a test exposes an implementation defect.

- [ ] **Step 1: Run the concentrated model suite**

Run:

```bash
.venv/bin/python -m unittest \
  tests.model_v2.test_config \
  tests.model_v2.test_features \
  tests.model_v2.test_live_input \
  tests.model_v2.test_simulation \
  tests.model_v2.test_market \
  tests.model_v2.test_live_pipeline \
  tests.model_v2.test_live_pipeline_cli \
  tests.pregame_operations.test_report -v
```

- [ ] **Step 2: Run the full test suite**

Run: `.venv/bin/python -m unittest discover -s tests -v`

- [ ] **Step 3: Rebuild a frozen compatible replay sample**

Before execution, hash every file below
`cache/pregame/2026-08-18/v1-captures/` into
`/private/tmp/v1-before.sha256`. Replay the source-backed 2026-08-18 manifest
with the current repository config into fresh roots:

```bash
rm -rf /private/tmp/v2-shadow-guardrail-replay
mkdir -p /private/tmp/v2-shadow-guardrail-replay/predictions \
  /private/tmp/v2-shadow-guardrail-replay/reports
.venv/bin/python tools/model_v2.py project-slate \
  --manifest cache/pregame/2026-08-18/staging/02ecb434e4495be9aa13/v2-input/manifest.json \
  --fitted data/fitted/v2-initial.json \
  --config config/model_v2.yaml \
  --repository-root cache/pregame/2026-08-18/staging/02ecb434e4495be9aa13/v2-input \
  --v1-root cache/pregame/2026-08-18/v1-captures/f3437c2df1bf35345da6b1762c1172748cc7ad4eff6c71f32815f420d5b934c9 \
  --mode replay \
  --output-root /private/tmp/v2-shadow-guardrail-replay/predictions \
  --report-root /private/tmp/v2-shadow-guardrail-replay/reports
```

Hash the V1 root again into `/private/tmp/v1-after.sha256` and require exact
equality. Require five projected games, `starter_survival` and
`bullpen_tail_risk` evidence for every game, and report the exact set of new
priority-block reasons versus the frozen pre-change artifacts. Zero decision
deltas are allowed only when the evidence fields are present and the focused
integration tests have already demonstrated both new reasons on deterministic
inputs; never force a historical decision to change.

- [ ] **Step 4: Record verification evidence**

Report exact pass counts, replay date, changed V2 decisions, and any remaining environment-only failure. Do not promote thresholds or change V1.

- [ ] **Step 5: Commit any verification-only fixture updates**

```bash
git status --short
```

Commit only files caused by this plan. Do not add unrelated cache, pregame, postgame, or report artifacts.
