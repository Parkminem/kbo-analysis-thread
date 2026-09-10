# V2 Repeated-Error Calibration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 반복 감사에서 확인된 5이닝 득점 과대예측, 선발에서 불펜으로 넘어가는 구간의 군집 실점 과소평가, 구종·구속 대응의 득점 전환 과신을 기존 V2 책임 경계 안에서 교정하고, 동결 재생 검증 전에는 관련 상품을 우선순위에서 안전하게 격리한다.

**Architecture:** 현재 offense, starter, bullpen bridge, joint simulation, market translator를 유지한 채 세 개의 독립 fitted artifact를 추가한다. 학습 전용 데이터 컴파일러와 시간 순방향 적합기가 각 artifact를 만들고, 라이브 컴파일러는 체크섬·시각·lifecycle manifest를 검증한 뒤에만 적용한다. 5이닝 보정은 중립 5이닝 공격 기준값만, handoff residual은 기존 bridge의 잔차와 꼬리만, run-conversion support는 우선순위 적격성만 소유한다. 기존 V1 생산 권한과 V2 승격 정책은 변경하지 않는다.

**Tech Stack:** Python 3.14, 기존 Pydantic·PyYAML·NumPy·Pandas·PyArrow·scikit-learn·statsmodels 스택, 표준 JSON/JSONL/Parquet, `unittest`, 기존 V2 replay와 immutable artifact 도구

## Global Constraints

- 승인된 설계는 [2026-09-08-v2-repeated-error-calibration-design.md](/Users/minhyeok/workspaces/analytical_app/docs/superpowers/specs/2026-09-08-v2-repeated-error-calibration-design.md)를 단일 명세로 사용한다.
- 적합 구간은 `2024-03-01`부터 `2025-12-31`까지다. `2026-03-01`부터 `2026-06-18`까지는 손대지 않는 초기 검증 구간이다.
- 그 이후 동결 프리게임 스냅샷은 재생 검증에만 사용한다. 최근 감사 결과로 계수, 임계값, 경계값을 선택하지 않는다.
- 시장 배당은 특성으로 사용하지 않는다. 시장 기준점은 평가할 사건의 정의에만 사용한다.
- V1은 계속 생산 권한을 가진다. V2는 기존 승격 정책을 통과하기 전까지 진단 권한만 가진다.
- `full_game_score = first_five_score + late_score`를 항상 보존한다.
- 5이닝 보정 표준오차는 진단값이며 시뮬레이션 분산에 더하지 않는다.
- handoff residual은 기존 bullpen bridge를 확장한다. 별도 불펜 평균 레이어를 만들지 않는다.
- run-conversion support는 점수와 확률을 변경하지 않고 우선순위 적격성만 변경한다.
- 새로운 third-party dependency나 데이터 공급자가 필요해지면 설치 또는 계정 접근 전에 사용자 승인을 받는다.
- 기존 starter-survival, late bullpen tail, 3일 타격 하락 억제 규칙을 변경하지 않는다.
- 현재 작업 트리에서 사용자가 수정 중인 `analysis_tools/pregame_operations/report.py`와 `tests/pregame_operations/test_report.py`의 diff와 blob hash를 구현 전에 기록한다. 새 작업은 격리 worktree에서 수행하고, 통합 시 기존 사용자 변경을 보존한 채 calibration 관련 hunk만 합친다.
- 모든 JSON 계약은 unknown key, nonfinite number, naive timestamp, future-dated evidence를 거부한다.
- 각 작업은 red-green-refactor, focused test, 독립 커밋 순서로 끝낸다.
- `.venv/bin/python -m unittest`를 테스트 실행기로 사용한다.

---

## File Map

Create:

- `analysis_tools/model_v2/calibration_data.py`: 세 교정기의 학습·검증 행, 시점 경계, 커버리지 보고서.
- `analysis_tools/model_v2/first_five_monitor.py`: strict monitor row builder, immutable joins, direction-aware aggregation input.
- `analysis_tools/model_v2/first_five_calibration.py`: 5이닝 비중 artifact 적합, 검증, 런타임 projection.
- `analysis_tools/model_v2/handoff_residual.py`: handoff 후보군, residual artifact 적합, 런타임 projection.
- `analysis_tools/model_v2/run_conversion_support.py`: 득점 전환 support artifact와 v2 gate 생성.
- `analysis_tools/model_v2/calibration_acceptance.py`: paired cohort, bootstrap, lifecycle manifest 평가.
- `tests/model_v2/test_calibration_data.py`
- `tests/model_v2/test_first_five_monitor.py`
- `tests/model_v2/test_first_five_calibration.py`
- `tests/model_v2/test_handoff_residual.py`
- `tests/model_v2/test_run_conversion_support.py`
- `tests/model_v2/test_calibration_acceptance.py`

Modify:

- `analysis_tools/model_v2/config.py`
- `config/model_v2.yaml`
- `analysis_tools/model_v2/evaluate.py`
- `analysis_tools/model_v2/report.py`
- `analysis_tools/model_v2/guardrail_labels.py`
- `analysis_tools/model_v2/comparison.py`
- `analysis_tools/model_v2/market.py`
- `analysis_tools/model_v2/training_data.py`
- `analysis_tools/model_v2/starter.py`
- `analysis_tools/model_v2/bullpen.py`
- `analysis_tools/model_v2/live_input.py`
- `analysis_tools/model_v2/simulation.py`
- `analysis_tools/model_v2/live_pipeline.py`
- `analysis_tools/model_v2/live_report.py`
- `analysis_tools/model_v2/cli.py`
- `tools/model_v2.py`
- `analysis_tools/pregame_operations/report.py`
- `tests/model_v2/test_config.py`
- `tests/model_v2/test_evaluate.py`
- `tests/model_v2/test_report.py`
- `tests/model_v2/test_comparison.py`
- `tests/model_v2/test_market.py`
- `tests/model_v2/test_training_data.py`
- `tests/model_v2/test_starter.py`
- `tests/model_v2/test_bullpen.py`
- `tests/model_v2/test_live_input.py`
- `tests/model_v2/test_simulation.py`
- `tests/model_v2/test_live_pipeline.py`
- `tests/model_v2/test_live_pipeline_cli.py`
- `tests/model_v2/test_end_to_end.py`
- `tests/pregame_operations/test_report.py`
- `docs/model-v2.md`

Generate only after all acceptance prerequisites are met:

- `data/fitted/first-five-calibration-v1.json`
- `data/fitted/bullpen-handoff-residual-v1.json`
- `data/fitted/run-conversion-support-v1.json`
- `data/model-v2-calibration/repeated-error-calibration-acceptance-v1.json`

If a coverage or acceptance floor is not met, do not fabricate or commit that fitted artifact. Persist a machine-readable `deferred` evaluation report under a temporary replay output root and keep the corresponding runtime state fail-closed.

---

### Task 1: Replace the Direction-Specific Monitor and Quarantine 5-Inning Totals

**Files:**
- Create: `analysis_tools/model_v2/first_five_monitor.py`
- Create: `tests/model_v2/test_first_five_monitor.py`
- Modify: `analysis_tools/model_v2/evaluate.py`
- Modify: `analysis_tools/model_v2/report.py`
- Modify: `analysis_tools/model_v2/live_report.py`
- Modify: `analysis_tools/model_v2/guardrail_labels.py`
- Modify: `analysis_tools/model_v2/comparison.py`
- Modify: `analysis_tools/model_v2/market.py`
- Modify: `analysis_tools/pregame_operations/report.py`
- Modify: `tests/model_v2/test_evaluate.py`
- Modify: `tests/model_v2/test_report.py`
- Modify: `tests/model_v2/test_comparison.py`
- Modify: `tests/model_v2/test_market.py`
- Modify: `tests/pregame_operations/test_report.py`

**Interfaces:**
- Builds exact `first-five-monitor-row.v1` rows from immutable final pregame artifacts and official result manifests.
- Produces authoritative `first_five_total_monitor.v1` groups for V1/V2 and over/under.
- Produces priority reason `first_five_total_calibration_pending` without changing score, direction, or displayed product.

- [ ] **Step 1: Write failing strict monitor-row tests**

Require exactly `schema_version`, `game_id`, `game_date`, `model`, `pregame_artifact_sha256`, nullable market line and three probabilities, nullable selected direction, predicted and actual F5/full totals, and `official_result_sha256`. Validate both source hashes, team order, game ID, date, scheduled-first-pitch agreement, probability bounds and public-tolerance sum, and pre-first-pitch artifact time. Reject missing official innings, identity mismatch, nonfinite values, and post-first-pitch artifacts with explicit reason counts.

- [ ] **Step 2: Write failing denominator and direction tests**

Cover V1 over, V1 under, V2 over, V2 under, all selected directions, pushes, missing line, missing innings, tied probability, and zero full-game-total denominator. Assert every metric has independent `eligible_n`, `excluded_n`, and reason counts. An exact over/under probability tie produces `selected_direction: null` and is excluded only from directional metrics.

- [ ] **Step 3: Write a failing priority-isolation test**

Before lifecycle-aware v2 writers exist, assert every displayed first-five total keeps its public probability and diagnostic rank but is absent from integrated priority with `first_five_total_calibration_pending`. The missing, stale, or malformed artifact writer contract is tested and implemented once in Task 8, where `v2-live-game.v2` and lifecycle validation are introduced; do not duplicate or weaken that contract here.

- [ ] **Step 4: Run the focused tests and observe the legacy under-only behavior**

Run: `.venv/bin/python -m unittest tests.model_v2.test_first_five_monitor tests.model_v2.test_evaluate tests.model_v2.test_market tests.model_v2.test_comparison tests.model_v2.test_report tests.pregame_operations.test_report -v`

Expected: FAIL on the missing row builder, direction-aware monitor, and quarantine reason.

- [ ] **Step 5: Implement the row builder and authoritative monitor**

Read only the immutable artifact named by `data/pregame/YYYY-MM-DD/final/` and the strict normalized official `PostgameArtifact` under `data/postgame/YYYY-MM-DD/`. Join through the final snapshot schedule row by game ID and verify date, ordered teams, and first pitch. Build V2 rows from exact machine-readable projection fields. Build V1 rows only when the frozen capture contains every required numeric projection and probability field; older categorical-only V1 captures are counted with explicit exclusion reasons and are never reconstructed from prose. Add `first_five_total_monitor(rows)` and retain `v1_first_five_under_monitor` only as a deprecated read-only compatibility projection. Brier uses the selected event probability, pushes are excluded, and scoring share is computed only when official full-game total is positive.

- [ ] **Step 6: Add quarantine reasons to both report paths**

Render `5이닝 득점 교정 검증 중이라 통합 우선순위 제외` in standalone V2 and confirmed-lineup reports. Keep first-five product rows visible when a valid but unapproved artifact exists. Do not add a YAML switch capable of clearing the block.

Before modifying the two pregame report files, record their current diff and blob hashes. Implement this task in an isolated worktree from the committed branch, then reconcile the user's existing non-core consecutive-reliever changes during integration. The final diff must retain those user changes and the new calibration labels; do not stage unrelated hunks as this task's work.

- [ ] **Step 7: Run regression tests and commit**

Run: `.venv/bin/python -m unittest tests.model_v2.test_first_five_monitor tests.model_v2.test_evaluate tests.model_v2.test_market tests.model_v2.test_comparison tests.model_v2.test_report tests.pregame_operations.test_report -v`

Expected: PASS. Existing starter-survival, late-tail, newcomer, cold, and consecutive non-core reliever behavior remains unchanged.

Commit:

```bash
git add analysis_tools/model_v2/first_five_monitor.py \
  analysis_tools/model_v2/evaluate.py \
  analysis_tools/model_v2/report.py \
  analysis_tools/model_v2/live_report.py \
  analysis_tools/model_v2/guardrail_labels.py \
  analysis_tools/model_v2/comparison.py \
  analysis_tools/model_v2/market.py \
  analysis_tools/pregame_operations/report.py \
  tests/model_v2/test_first_five_monitor.py \
  tests/model_v2/test_evaluate.py \
  tests/model_v2/test_report.py \
  tests/model_v2/test_comparison.py \
  tests/model_v2/test_market.py \
  tests/pregame_operations/test_report.py
git commit -m "fix: quarantine uncalibrated first-five totals"
```

---

### Task 2: Publish Calibration Training Generation and Coverage Preflight

**Files:**
- Create: `analysis_tools/model_v2/calibration_data.py`
- Create: `tests/model_v2/test_calibration_data.py`
- Modify: `analysis_tools/model_v2/training_data.py`
- Modify: `tests/model_v2/test_training_data.py`
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Modify: `tests/model_v2/test_live_pipeline_cli.py`

**Interfaces:**
- Consumes: the lowercase `data/training/current` pointer, its immutable v3 generation, the verified source cache named by the source-hash ledger, frozen pregame artifacts, official inning and relay records.
- Produces: a temporary immutable calibration training root with its own lowercase `current` pointer, `FirstFiveTrainingRow`, `HandoffTrainingRow`, `ConversionSupportTrainingRow`, plus `CalibrationCohort` and `CalibrationCoverage`. The repository's canonical pointer remains unchanged.

- [ ] **Step 1: Write failing cutoff and coverage tests**

```python
class CalibrationCohortTest(unittest.TestCase):
    def test_training_rows_never_cross_initial_training_end(self):
        cohort = build_calibration_cohort(
            generation=self.generation,
            training_window=(date(2024, 3, 1), date(2025, 12, 31)),
            initial_validation=(date(2026, 3, 1), date(2026, 6, 18)),
        )
        self.assertTrue(all(row.game_date <= date(2025, 12, 31)
                            for row in cohort.training_rows))

    def test_missing_historical_lineup_is_counted_not_imputed(self):
        coverage = inspect_calibration_coverage(self.fixture_without_lineup)
        self.assertEqual(coverage.exclusions["missing_historical_lineup"], 1)
        self.assertEqual(coverage.conversion_rows, 0)
```

- [ ] **Step 2: Run the focused tests and confirm the module is missing**

Run: `.venv/bin/python -m unittest tests.model_v2.test_calibration_data tests.model_v2.test_training_data -v`

Expected: FAIL because `calibration_data` and new row contracts do not exist.

- [ ] **Step 3: Add strict calibration row contracts and temporal partitioning**

Implement frozen dataclasses with explicit `game_id`, `game_date`, `scheduled_first_pitch`, `source_sha256`, `feature_as_of`, `label_as_of`, and exclusion reason fields. Reject a feature timestamp at or after first pitch. Partition by the configured initial training and validation dates; never infer a row's role from the current date.

- [ ] **Step 4: Rebuild a successor generation from verified source records**

Resolve `data/training/current` as a JSON pointer, verify its `generation_id` and `manifest_hash`, and locate the exact v3 source hashes in the supplied source cache. Never claim the published v3 Parquet files contain raw relay intervals or historical lineup order. Re-run the existing normalization from verified source records into a new immutable generation; if any source hash is unavailable, report it and mark the affected calibration family deferred.

- [ ] **Step 5: Extend training normalization with exact handoff labels**

Reuse the relay scoring-time logic already used by `_bullpens_from_cache`. Add a handoff row only when the starter records fewer than 15 outs. Start at the first relief pitch, include inherited runners scoring during the interval, and stop at the earlier of the third relief out or team out 15. Store both official bridge runs and the current base bridge expectation for the same exposure.

- [ ] **Step 6: Build conversion coverage from historical official lineups**

Join only source-backed lineup order and as-of batter evidence. Record explicit missingness for top-six XBH, adjacency, ground-ball/double-play, runner advancement, Visual coverage, and effective plate appearances. Do not substitute current lineups, final box scores, or favorable zeroes.

- [ ] **Step 7: Publish strict schemas, tables, and manifest hashes in an isolated root**

Write versioned first-five, handoff, and conversion-support tables beside the re-emitted existing tables. Increment the logical training schema, include table row counts, schemas, file hashes, source hashes, date boundaries, exclusions, and builder revision in the generation manifest. Publish by immutable generation ID under the command's output root and update only that root's lowercase `current` pointer after deep validation. A failed or partial build never changes either pointer, and this task never mutates `data/training/current`.

- [ ] **Step 8: Emit a deterministic preflight report and CLI**

`inspect_calibration_coverage(...)` must report eligible and excluded counts by date block, team, component, and reason, plus source and logical schema hashes. Add `calibration-preflight` to `analysis_tools/model_v2/cli.py` and `tools/model_v2.py`; it accepts the training pointer, verified source cache, frozen pregame root, official postgame root, output generation root, and report path. The report decides whether Tasks 3, 6, and 7 may fit artifacts; it does not alter config or runtime behavior.

- [ ] **Step 9: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.model_v2.test_calibration_data tests.model_v2.test_training_data tests.model_v2.test_live_pipeline_cli -v`

Expected: PASS, including scoring-time and no-leakage fixtures.

Commit:

```bash
git add analysis_tools/model_v2/calibration_data.py \
  analysis_tools/model_v2/training_data.py \
  analysis_tools/model_v2/cli.py tools/model_v2.py \
  tests/model_v2/test_calibration_data.py \
  tests/model_v2/test_training_data.py \
  tests/model_v2/test_live_pipeline_cli.py
git commit -m "feat: add calibration data preflight"
```

---

### Task 3: Fit and Validate the First-Five Calibration Artifact

**Files:**
- Create: `analysis_tools/model_v2/first_five_calibration.py`
- Create: `tests/model_v2/test_first_five_calibration.py`
- Modify: `analysis_tools/model_v2/config.py`
- Modify: `config/model_v2.yaml`
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Modify: `tests/model_v2/test_config.py`
- Modify: `tests/model_v2/test_live_pipeline_cli.py`

**Interfaces:**
- `fit_first_five_calibration(rows, *, revision, seed) -> dict`
- `load_first_five_calibration(snapshot, *, scheduled_first_pitch, max_age_days) -> FirstFiveCalibration`
- CLI: `fit-first-five-calibration`.

- [ ] **Step 1: Write failing exact-schema and checksum tests**

Assert the artifact has exactly the fields declared in the design, including sorted nonempty `source_sha256`, bootstrap standard error, confidence, adjustment maps, share bounds, implementation revision, and self checksum. Reject unknown keys, a bad checksum, a future timestamp, stale age, and confidence below its fitted minimum.

- [ ] **Step 2: Write failing temporal-fit tests**

Use synthetic dated rows to prove all structure, split retention, shrinkage, and bounds are selected only in forward folds inside initial training. Change validation labels and assert fitted bytes do not change.

- [ ] **Step 3: Run tests and confirm the fitter is absent**

Run: `.venv/bin/python -m unittest tests.model_v2.test_first_five_calibration tests.model_v2.test_config tests.model_v2.test_live_pipeline_cli -v`

Expected: FAIL on missing artifact model and config keys.

- [ ] **Step 4: Implement a small candidate family**

Fit the global first-five share first. Consider only the predeclared park and starter-entry-band adjustment maps. Retain an optional split only when forward-fold sample, gain, and sign-stability floors pass. Bootstrap 2,000 game-level samples with a fixed seed. Clamp only to training-fitted `share_min` and `share_max`.

- [ ] **Step 5: Add strict live config paths and safety validation**

Add the following required `LiveConfig` fields without a quarantine boolean:

```python
first_five_calibration_artifact: str
bullpen_handoff_residual_artifact: str
run_conversion_support_artifact: str
calibration_artifact_max_age_days: int = Field(ge=0)
handoff_residual_mean_min: float
handoff_residual_mean_max: float
handoff_residual_sigma_max: float = Field(ge=0)
handoff_upper_tail_probability_max: float = Field(ge=0, le=1)
handoff_cluster_increment_runs_max: float = Field(ge=0)
```

Validate finite values and minimum not exceeding maximum. Configure the three versioned paths under `data/fitted/`.

- [ ] **Step 6: Add CLI fitting without automatic activation**

The command writes to an explicit output path through atomic replacement and prints canonical JSON containing artifact hash, row counts, exclusions, and output path. It must not edit YAML or create an approval manifest.

- [ ] **Step 7: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.model_v2.test_first_five_calibration tests.model_v2.test_config tests.model_v2.test_live_pipeline_cli -v`

Expected: PASS with deterministic artifact bytes for the same rows, revision, and seed.

Commit:

```bash
git add analysis_tools/model_v2/first_five_calibration.py \
  analysis_tools/model_v2/config.py config/model_v2.yaml \
  analysis_tools/model_v2/cli.py tools/model_v2.py \
  tests/model_v2/test_first_five_calibration.py \
  tests/model_v2/test_config.py tests/model_v2/test_live_pipeline_cli.py
git commit -m "feat: fit first-five calibration artifact"
```

---

### Task 4: Apply the Calibrated 5-Inning Mean and Isolate Random Streams

**Files:**
- Modify: `analysis_tools/model_v2/starter.py`
- Modify: `analysis_tools/model_v2/live_input.py`
- Modify: `analysis_tools/model_v2/simulation.py`
- Modify: `tests/model_v2/test_starter.py`
- Modify: `tests/model_v2/test_live_input.py`
- Modify: `tests/model_v2/test_simulation.py`

**Interfaces:**
- Starter output adds pitcher-only traffic and damage ratios.
- Live simulation input adds `first_five_calibration` runtime evidence.
- Simulation derives starter-duration, first-five, handoff, and late component streams from allowlisted material.

- [ ] **Step 1: Write failing pitcher-only invariance tests**

Change only opponent offense, batting-cycle, and Visual response inputs. Assert pitcher-only traffic and damage ratios do not change while collapse diagnostics may change. Test training-fitted lower and upper ratio bounds.

- [ ] **Step 2: Write failing first-five ownership tests**

Assert the mean path is exactly full-lineup runs times calibrated share, followed once by context, starter-duration pressure, and pitcher-only ratios. Changing response evidence may alter full-lineup runs but cannot be multiplied a second time.

- [ ] **Step 3: Write failing random-stream tests**

Under a fixed seed, add or change a first-five-calibration or handoff field and assert every starter-duration and late draw is byte-equivalent. Change a late-only field and assert starter-duration and first-five base random bytes are unchanged. Change an opponent collapse-only field and assert it cannot perturb the pitcher-only mean material. Assert full-game draws always equal first-five plus late.

- [ ] **Step 4: Run tests and capture the current coupling failure**

Run: `.venv/bin/python -m unittest tests.model_v2.test_starter tests.model_v2.test_live_input tests.model_v2.test_simulation -v`

Expected: FAIL because the current `5 / 9` fallback and whole-input RNG hash couple component streams.

- [ ] **Step 5: Implement pitcher-only posterior ratios**

Calculate ratios from the starter's shrunk season-to-date posterior and league starter priors before opponent features are applied. Expose them in `StarterProjection.to_dict()`. Keep opponent-conditioned collapse mean-preserving and distribution-only.

- [ ] **Step 6: Compile calibrated and legacy runtime contracts**

Valid artifact: use its bounded effective share and expose hash, confidence, and diagnostic standard error. Missing, stale, malformed, or low-confidence artifact: retain internal `5 / 9` diagnostic draws, publish no first-five probability, and record `first_five_calibration_artifact_unavailable`.

- [ ] **Step 7: Split deterministic RNG material by component**

Keep the public baseball-input hash complete. Derive child seeds from stable canonical allowlists: starter-duration excludes every bullpen late-only, first-five-calibration, and handoff field; first-five includes calibration, base bridge, and handoff fields but excludes late-only fields; the dedicated handoff child stream derives from the complete first-five material under a separate stable namespace; late includes late bullpen fields and excludes calibration and handoff fields. Do not use Python's process-randomized `hash()`.

- [ ] **Step 8: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.model_v2.test_starter tests.model_v2.test_live_input tests.model_v2.test_simulation -v`

Expected: PASS, including byte-level late-draw invariance and joint score identity.

Commit:

```bash
git add analysis_tools/model_v2/starter.py \
  analysis_tools/model_v2/live_input.py \
  analysis_tools/model_v2/simulation.py \
  tests/model_v2/test_starter.py \
  tests/model_v2/test_live_input.py \
  tests/model_v2/test_simulation.py
git commit -m "feat: apply calibrated first-five scoring"
```

---

### Task 5: Compile Source-Backed Handoff Evidence

**Files:**
- Create: `analysis_tools/model_v2/handoff_residual.py`
- Create: `tests/model_v2/test_handoff_residual.py`
- Modify: `analysis_tools/model_v2/bullpen.py`
- Modify: `analysis_tools/model_v2/live_input.py`
- Modify: `tests/model_v2/test_bullpen.py`
- Modify: `tests/model_v2/test_live_input.py`

**Interfaces:**
- `compile_handoff_evidence(starter, bullpen_source, priors) -> dict`
- Output nested under the existing bridge-owned `handoff_cluster` key.

- [ ] **Step 1: Write failing source-schema and missingness tests**

Require the exact `bullpen-handoff-source.v1` reliever fields. Prove missing inherited-runner fields remain null with `inherited_runner_fields_observed: false`. Thirty-day inherited-runner form shrinks toward the season-to-date prior; only when season-to-date evidence is also unavailable may it use the frozen training league prior. It never becomes zero merely because a field is missing.

- [ ] **Step 2: Write failing as-of window tests**

Season role, tier, and component quality stop at the previous completed game. Workload includes exactly the previous three KST calendar days. Recent inherited-runner form includes exactly the previous 30 KST calendar days and uses only appearances completed before scheduled first pitch. Boundary and future-record fixtures must prove no same-day post-first-pitch or future evidence enters.

- [ ] **Step 3: Write failing handoff-inning boundary tests**

Test expected outs `14.5`, `15`, and `18`. Verify completed innings, projected handoff inning, and expected outs remaining use the exact discrete formula. Earlier entries use the inning-five mixture plus `early_entry: true`.

- [ ] **Step 4: Write failing deterministic candidate-ranking tests**

Rank by tier appearance probability, entry-inning distance, availability times quality, then stable player ID. Require availability greater than zero. Fill fewer than two candidates with prior-only evidence and lower confidence.

- [ ] **Step 5: Run focused tests**

Run: `.venv/bin/python -m unittest tests.model_v2.test_handoff_residual tests.model_v2.test_bullpen tests.model_v2.test_live_input -v`

Expected: FAIL because `handoff_cluster` and normalized inherited-runner evidence are absent.

- [ ] **Step 6: Extend the existing bridge compiler**

Add evidence only under the existing bridge simulation object. Compute each temporal window before candidate ranking and preserve its as-of timestamp in evidence. Do not change `late_runs`, `late_tail_risk`, `late_tail_sigma`, bullpen tier definitions, or season role confidence. Reused base-bridge fields may enter only through a documented interaction with a handoff-specific field.

- [ ] **Step 7: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.model_v2.test_handoff_residual tests.model_v2.test_bullpen tests.model_v2.test_live_input -v`

Expected: PASS with prior-only compatibility for historical bullpen inputs.

Commit:

```bash
git add analysis_tools/model_v2/handoff_residual.py \
  analysis_tools/model_v2/bullpen.py \
  analysis_tools/model_v2/live_input.py \
  tests/model_v2/test_handoff_residual.py \
  tests/model_v2/test_bullpen.py \
  tests/model_v2/test_live_input.py
git commit -m "feat: compile bullpen handoff evidence"
```

---

### Task 6: Fit and Simulate Mean-Preserving Handoff Residual Risk

**Files:**
- Modify: `analysis_tools/model_v2/handoff_residual.py`
- Modify: `analysis_tools/model_v2/simulation.py`
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Modify: `tests/model_v2/test_handoff_residual.py`
- Modify: `tests/model_v2/test_simulation.py`
- Modify: `tests/model_v2/test_live_pipeline_cli.py`

**Interfaces:**
- `fit_handoff_residual(rows, *, revision, seed) -> dict`
- `load_handoff_residual(...) -> HandoffResidualArtifact`
- CLI: `fit-handoff-residual`.

- [ ] **Step 1: Write failing residual-target and feature-ownership tests**

Assert target equals official bridge runs minus current bridge mean for the same exposure. Reject feature sets that repeat a base bridge main effect. Alter validation labels and assert fitted artifact bytes remain unchanged.

- [ ] **Step 2: Write failing centering and activation tests**

For simulated starter outs below 15, test exactly:

```python
e = clamp((15 - starter_outs) / 6, 0, 1.5)
bridge_mean = max(0, (existing_bridge_runs + delta) * e)
sigma = existing_sigma + sigma_delta * e
p = tail_probability * min(1, e)
c = cluster_increment * e
noncluster_mean = bridge_mean - p * c
```

Reject a contract with negative `noncluster_mean`; do not silently clamp it. At 15 or more outs every residual contribution is zero.

- [ ] **Step 3: Write failing late-stream invariance test**

Changing neutral or nonneutral handoff evidence must change only handoff and resulting first-five/full-game outcomes. Every late-only draw must remain byte-equivalent.

- [ ] **Step 4: Run focused tests**

Run: `.venv/bin/python -m unittest tests.model_v2.test_handoff_residual tests.model_v2.test_simulation tests.model_v2.test_live_pipeline_cli -v`

Expected: FAIL on missing fitter and centered cluster draw.

- [ ] **Step 5: Fit bounded residual mean, sigma, tail probability, and increment**

Use forward temporal folds in training only. Center and shrink all terms against the unchanged bridge offset. Store fitted quantile bounds and source hashes in `bullpen-handoff-residual.v1`; apply the narrower intersection of artifact and YAML bounds.

- [ ] **Step 6: Simulate lognormal noncluster and Bernoulli cluster components**

Use the bridge stream for the mean-preserving noncluster value and the dedicated handoff stream for the cluster increment. Add the result exactly once to the first-five Poisson rate. Never consume it in late scoring.

- [ ] **Step 7: Add deterministic CLI output and commit**

Run: `.venv/bin/python -m unittest tests.model_v2.test_handoff_residual tests.model_v2.test_simulation tests.model_v2.test_live_pipeline_cli -v`

Expected: PASS, including expected-mean tolerance and late byte invariance.

Commit:

```bash
git add analysis_tools/model_v2/handoff_residual.py \
  analysis_tools/model_v2/simulation.py \
  analysis_tools/model_v2/cli.py tools/model_v2.py \
  tests/model_v2/test_handoff_residual.py \
  tests/model_v2/test_simulation.py \
  tests/model_v2/test_live_pipeline_cli.py
git commit -m "feat: model bullpen handoff residual risk"
```

---

### Task 7: Build the Run-Conversion Support Artifact and Exact V2 Gate

**Files:**
- Create: `analysis_tools/model_v2/run_conversion_support.py`
- Create: `tests/model_v2/test_run_conversion_support.py`
- Modify: `analysis_tools/model_v2/live_input.py`
- Modify: `analysis_tools/model_v2/market.py`
- Modify: `analysis_tools/model_v2/guardrail_labels.py`
- Modify: `analysis_tools/pregame_operations/report.py`
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Modify: `tests/model_v2/test_live_input.py`
- Modify: `tests/model_v2/test_market.py`
- Modify: `tests/model_v2/test_live_pipeline_cli.py`
- Modify: `tests/pregame_operations/test_report.py`

**Interfaces:**
- `fit_run_conversion_support(rows, *, revision, seed) -> dict`
- `build_run_conversion_gate(home, away, artifact) -> dict`
- CLI: `fit-run-conversion-support`.

- [ ] **Step 1: Write failing exact-contract tests**

Require outer `run-conversion-gate.v2`, exact status/reason/home/away/aggregation keys, exact side components, and explicit coverage. Test `available` and `artifact_unavailable`. Reject missing and unknown fields.
The exact available side also carries the fitted `minimum_confidence`; the
artifact-unavailable side carries it as null.

- [ ] **Step 2: Write failing missingness and activation tests**

Each component exposes value or null, opportunities, prior, observed, and eligible. Missing evidence lowers confidence. For a missing artifact, use only the legacy observable activation rule, set support false and confidence zero, and block active claims with `run_conversion_support_artifact_unavailable`.

For an available artifact, `response_active` is true only when existing minimum Visual hitter coverage passes and at least one eligible Visual traffic, damage, or conversion lift meets the fitted activation threshold. Prove that top-six XBH, adjacency, ground-ball/double-play, runner advancement, confidence, and the aggregate support score cannot activate a response by themselves.
Require `supported` to satisfy response activation, support score threshold,
and the side's copied fitted minimum-confidence threshold.

- [ ] **Step 3: Write failing product mapping tests**

Cover `full_game_side`, `full_game_handicap`, `first_five_handicap`, full-game over, first-five over, and both unders. Use selected team for side, displayed selected team for handicap, and all active teams for over. An under is never blocked by a positive-response gate. There is no separate `first_five_side` product.

- [ ] **Step 4: Write failing probability immutability tests**

Apply supported and unsupported gates to identical draws. Assert score arrays, public probabilities, and per-product Brier inputs are byte-equivalent; only priority eligibility and reason arrays differ.

- [ ] **Step 5: Run focused tests**

Run: `.venv/bin/python -m unittest tests.model_v2.test_run_conversion_support tests.model_v2.test_live_input tests.model_v2.test_market tests.model_v2.test_live_pipeline_cli -v`

Expected: FAIL because the current gate is an unversioned boolean side shape.

- [ ] **Step 6: Fit support score and thresholds using training folds only**

Fit traffic, damage, conversion, top-six XBH density, adjacency/breaks, ground-ball/double-play, runner advancement, coverage, and confidence. The artifact is sole authority for activation, support, and minimum confidence thresholds. If Task 2 coverage is insufficient, emit a `deferred` fit report and keep runtime artifact unavailable.
Use the same declared minimum Visual hitter coverage for training eligibility
and runtime activation.

- [ ] **Step 7: Add compatibility reader and v2-only writer**

Read the historical `{home: bool, away: bool}` shape as v1 without changing frozen artifacts. New compilation always writes v2, including the complete unavailable contract when the fitted artifact cannot be verified.

- [ ] **Step 8: Add Korean failure label to standalone and confirmed reports, then commit**

Render `득점 전환 교정 근거가 없어 우선순위 제외` in both report paths. Reuse the Task 1 worktree reconciliation rule so the user's consecutive non-core reliever changes remain intact.

Run: `.venv/bin/python -m unittest tests.model_v2.test_run_conversion_support tests.model_v2.test_live_input tests.model_v2.test_market tests.model_v2.test_live_pipeline_cli tests.pregame_operations.test_report -v`

Expected: PASS with score/probability immutability.

Commit:

```bash
git add analysis_tools/model_v2/run_conversion_support.py \
  analysis_tools/model_v2/live_input.py \
  analysis_tools/model_v2/market.py \
  analysis_tools/model_v2/guardrail_labels.py \
  analysis_tools/pregame_operations/report.py \
  analysis_tools/model_v2/cli.py tools/model_v2.py \
  tests/model_v2/test_run_conversion_support.py \
  tests/model_v2/test_live_input.py \
  tests/model_v2/test_market.py \
  tests/model_v2/test_live_pipeline_cli.py \
  tests/pregame_operations/test_report.py
git commit -m "feat: calibrate run conversion support gate"
```

---

### Task 8: Add Versioned Live Artifacts and Lifecycle Enforcement

**Files:**
- Create: `analysis_tools/model_v2/calibration_acceptance.py`
- Create: `tests/model_v2/test_calibration_acceptance.py`
- Modify: `analysis_tools/model_v2/live_pipeline.py`
- Modify: `analysis_tools/model_v2/live_report.py`
- Modify: `analysis_tools/model_v2/comparison.py`
- Modify: `analysis_tools/model_v2/market.py`
- Modify: `tests/model_v2/test_live_pipeline.py`
- Modify: `tests/model_v2/test_report.py`
- Modify: `tests/model_v2/test_comparison.py`
- Modify: `tests/model_v2/test_market.py`

**Interfaces:**
- New writers: `v2-live-game.v2`, `v2-live-slate.v2`.
- Readers: v1 and v2, preserving original schema version.
- Lifecycle: `legacy_uncalibrated`, `replay_accepted`, `shadow_monitoring`, `promotion_eligible`.

- [ ] **Step 1: Write failing v1 replay compatibility tests**

Load checked-in v1 fixtures and assert normalized projections, priorities, hashes, and rendered text remain unchanged. A v1 artifact is never silently upgraded.

- [ ] **Step 2: Write failing v2 strictness tests**

Reject missing calibration lineage, incomplete unavailable gate, invalid checksums, stale or future artifacts, post-first-pitch evidence, unknown keys, and nonfinite values. A missing, stale, malformed, or checksum-invalid handoff artifact rejects the V2 game compilation; there is no neutral or legacy handoff fallback. Require config hash and all source hashes in final pregame artifacts.

- [ ] **Step 3: Write failing lifecycle forgery tests**

Changing YAML alone cannot clear first-five quarantine. Reject manifests whose artifact, config, baseline, cohort, compiler commit, simulator commit, model revision, evaluator schema, or manifest checksum does not match current immutable inputs.

- [ ] **Step 4: Run compatibility tests**

Run: `.venv/bin/python -m unittest tests.model_v2.test_calibration_acceptance tests.model_v2.test_live_pipeline tests.model_v2.test_report tests.model_v2.test_comparison tests.model_v2.test_market -v`

Expected: FAIL because v2 live writers and lifecycle manifest verification are absent.

- [ ] **Step 5: Implement canonical v2 writers and dual-version readers**

Write every effective calibration and its evidence into the game artifact. The slate binds each game artifact by hash and schema. Readers normalize both versions but retain `source_schema_version` for audit and replay.

- [ ] **Step 6: Implement lifecycle manifest validation**

The manifest records independent decisions and hashes for first-five, handoff, run conversion, plus a separate combined replay result. Only a valid first-five replay decision may produce its `replay_accepted` state; unrelated deferred components cannot block it. Only a separate explicit user-approval manifest naming that acceptance hash may produce `shadow_monitoring`. Handoff and conversion artifacts are applied only when their own decisions pass. Promotion remains delegated to the existing 100-game policy.

- [ ] **Step 7: Keep failure local where allowed**

A missing conversion artifact writes the complete unavailable gate and blocks active claims. A missing first-five artifact uses the sole explicit diagnostic internal fallback and hides public F5 probability. Missing or invalid handoff evidence is game-fatal for a v2 writer, while v1 replay remains unchanged. Corrupt top-level lineage remains game-fatal according to current live-pipeline isolation rules.

- [ ] **Step 8: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.model_v2.test_calibration_acceptance tests.model_v2.test_live_pipeline tests.model_v2.test_report tests.model_v2.test_comparison tests.model_v2.test_market -v`

Expected: PASS for legacy replay and strict v2 validation.

Commit:

```bash
git add analysis_tools/model_v2/calibration_acceptance.py \
  analysis_tools/model_v2/live_pipeline.py \
  analysis_tools/model_v2/live_report.py \
  analysis_tools/model_v2/comparison.py \
  analysis_tools/model_v2/market.py \
  tests/model_v2/test_calibration_acceptance.py \
  tests/model_v2/test_live_pipeline.py \
  tests/model_v2/test_report.py \
  tests/model_v2/test_comparison.py \
  tests/model_v2/test_market.py
git commit -m "feat: enforce calibration artifact lifecycle"
```

---

### Task 9: Enforce the V1 Short-Window Reporting Rule

**Files:**
- Modify: `analysis_tools/model_v2/report.py`
- Modify: `analysis_tools/model_v2/live_report.py`
- Modify: `analysis_tools/pregame_operations/report.py`
- Modify: `tests/model_v2/test_report.py`
- Modify: `tests/model_v2/test_live_pipeline.py`
- Modify: `tests/pregame_operations/test_report.py`

**Interfaces:**
- Reporting-only `short_window_signal` with windows, samples, opponent-hand confirmation, and `suppressed` status.
- No new simulation input, fitted weight, or direction transform.

- [ ] **Step 1: Write failing suppression tests**

Create a three-day or seven-day cold signal that disagrees with 30-day or opponent-hand evidence and assert it cannot reverse a side or total. Then provide confirming windows above configured plate-appearance floors and assert the V1 authoring report may lower its narrative confidence while recording the evidence. V2 model confidence and every probability remain unchanged.

- [ ] **Step 2: Write a failing projection-byte test**

Render the same frozen baseball artifact with and without the reporting annotation. Assert baseball input, draw, score, and market probability hashes are unchanged.

- [ ] **Step 3: Run focused tests**

Run: `.venv/bin/python -m unittest tests.model_v2.test_report tests.model_v2.test_live_pipeline tests.pregame_operations.test_report -v`

Expected: FAIL because suppression evidence is not yet rendered.

- [ ] **Step 4: Implement the reporting-only rule**

Use existing cycle windows and handedness samples. Record each window's plate appearances and whether confirmation passed in both standalone and confirmed reports. Apply the Task 1 worktree reconciliation rule before touching the existing user-modified pregame report files.

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.model_v2.test_report tests.model_v2.test_live_pipeline tests.pregame_operations.test_report -v`

Expected: PASS and projection bytes unchanged.

Commit:

```bash
git add analysis_tools/model_v2/report.py \
  analysis_tools/model_v2/live_report.py \
  analysis_tools/pregame_operations/report.py \
  tests/model_v2/test_report.py \
  tests/model_v2/test_live_pipeline.py \
  tests/pregame_operations/test_report.py
git commit -m "docs: expose short-window signal suppression"
```

---

### Task 10: Fit Candidates and Run Independent Acceptance Evaluations

**Files:**
- Modify: `analysis_tools/model_v2/calibration_acceptance.py`
- Modify: `analysis_tools/model_v2/evaluate.py`
- Modify: `analysis_tools/model_v2/cli.py`
- Modify: `tools/model_v2.py`
- Modify: `tests/model_v2/test_calibration_acceptance.py`
- Modify: `tests/model_v2/test_evaluate.py`
- Modify: `tests/model_v2/test_live_pipeline_cli.py`
- Generate conditionally: the three fitted artifacts and one acceptance manifest listed in File Map.

**Interfaces:**
- CLI: `replay-repeated-error-calibration` and `evaluate-repeated-error-calibration`.
- Output: paired cohort manifest, initial-validation metrics, frozen-replay metrics, bootstrap intervals, per-component decision, overall lifecycle state.

- [ ] **Step 1: Write failing cohort and bootstrap tests**

Require paired baseline/candidate identities, at most 10 percent candidate-specific exclusion, exact chronological block floors, 2,000 game-level paired resamples, fixed seed, and two-sided 95 percent percentile intervals. Prove repeated-error tags are diagnostic slices only.

- [ ] **Step 2: Write failing first-five acceptance tests**

Test signed bias, block bias, scoring-share error, paired MAE delta, Brier delta, full-game total MAE delta, five-bin ECE, and minimum score/market row floors. Add an explicit feature-lineage gate that fails acceptance when any hindsight-only field appears in pregame lineage, even if all timestamps look valid. A missing sample floor yields `deferred`, not pass or fail; hindsight leakage yields `failed`.

- [ ] **Step 3: Write failing handoff acceptance tests**

Require the early-exit subset, at least 40 initial-validation games, five teams, bridge MAE point-estimate nonregression, upper 95 percent confidence bound of paired bridge-MAE delta at most positive 0.10 runs, 85 to 95 percent q90 coverage, improved q90 pinball point estimate, at least 20 frozen replay rows, and byte-identical late draws.

- [ ] **Step 4: Write failing conversion selective-risk tests**

Require at least 60 active initial-validation non-push products, at least 30 frozen replay products, at least 60 percent retention, byte-identical raw probabilities, retained Brier below the complete active baseline cohort with paired upper delta at most 0.01, and rejected Brier worse than retained.

- [ ] **Step 5: Run focused tests**

Run: `.venv/bin/python -m unittest tests.model_v2.test_calibration_acceptance tests.model_v2.test_evaluate tests.model_v2.test_live_pipeline_cli -v`

Expected: FAIL until the complete evaluator is implemented.

- [ ] **Step 6: Implement replay and evaluation commands plus immutable decision reports**

`replay-repeated-error-calibration` compiles evaluation-only `calibration-replay-row.v1` rows from frozen pregame snapshots. Its required `--variant` is `baseline`, `first-five`, `handoff`, `run-conversion`, or `combined`; each row and root manifest pin the active component set. The baseline invokes the unchanged legacy code path with the same config, seed, identities, and frozen snapshots. Per-component variants activate exactly one candidate implementation without pretending to be production `v2-live-game.v2`, so ablation remains possible under strict live contracts. `evaluate-repeated-error-calibration` joins each available candidate, the newly generated paired baseline, and official results. Write exact denominators and exclusion reasons for every metric. Pin artifact/config/baseline/cohort hashes, compiler and simulator commits, model revision, evaluator schema, seed, block boundaries, and metric results. Never advance lifecycle on a deferred component.

- [ ] **Step 7: Run the data preflight**

Run:

```bash
.venv/bin/python tools/model_v2.py calibration-preflight \
  --config config/model_v2.yaml \
  --training-pointer data/training/current \
  --source-cache cache/model-v2-sources \
  --frozen-pregame-root data/pregame \
  --official-postgame-root data/postgame \
  --output-generation-root /tmp/v2-repeated-error-calibration/training \
  --output /tmp/v2-repeated-error-preflight.json
```

Expected: the lowercase `data/training/current` JSON pointer resolves to a generation whose manifest hash matches, then a canonical report and successor generation are written with no post-cutoff leakage. If the verified source cache lacks a hash required to rebuild a row family, record that family as `deferred`, do not fetch or install a new source, and continue validating fail-closed runtime behavior.

- [ ] **Step 8: Fit each eligible artifact to a temporary directory**

Run:

```bash
.venv/bin/python tools/model_v2.py fit-first-five-calibration \
  --config config/model_v2.yaml \
  --training-pointer /tmp/v2-repeated-error-calibration/training/current \
  --implementation-revision "$(git rev-parse HEAD)" \
  --seed 20260714 \
  --output /tmp/v2-repeated-error-calibration/first-five-calibration-v1.json

.venv/bin/python tools/model_v2.py fit-handoff-residual \
  --config config/model_v2.yaml \
  --training-pointer /tmp/v2-repeated-error-calibration/training/current \
  --implementation-revision "$(git rev-parse HEAD)" \
  --seed 20260714 \
  --output /tmp/v2-repeated-error-calibration/bullpen-handoff-residual-v1.json

.venv/bin/python tools/model_v2.py fit-run-conversion-support \
  --config config/model_v2.yaml \
  --training-pointer /tmp/v2-repeated-error-calibration/training/current \
  --implementation-revision "$(git rev-parse HEAD)" \
  --seed 20260714 \
  --output /tmp/v2-repeated-error-calibration/run-conversion-support-v1.json
```

Expected: each eligible family writes a deterministic checksum-valid artifact. An ineligible family exits with the documented not-ready status and writes a deferred fit report instead. Do not overwrite tracked fitted files yet.

- [ ] **Step 9: Build candidate replay and run independent plus combined evaluations**

Run:

Always build a fresh paired baseline:

```bash
.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant baseline \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-baseline
```

Run each candidate command only when its artifact exists and passed loader validation:

```bash
.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant first-five \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --first-five-artifact /tmp/v2-repeated-error-calibration/first-five-calibration-v1.json \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-first-five

.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant handoff \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --handoff-artifact /tmp/v2-repeated-error-calibration/bullpen-handoff-residual-v1.json \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-handoff

.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant run-conversion \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --conversion-artifact /tmp/v2-repeated-error-calibration/run-conversion-support-v1.json \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-run-conversion
```

Run the combined command only when all three artifacts exist:

```bash
.venv/bin/python tools/model_v2.py replay-repeated-error-calibration \
  --variant combined \
  --config config/model_v2.yaml \
  --fitted data/fitted/v2-initial.json \
  --frozen-pregame-root data/pregame \
  --first-five-artifact /tmp/v2-repeated-error-calibration/first-five-calibration-v1.json \
  --handoff-artifact /tmp/v2-repeated-error-calibration/bullpen-handoff-residual-v1.json \
  --conversion-artifact /tmp/v2-repeated-error-calibration/run-conversion-support-v1.json \
  --seed 20260714 \
  --output-root /tmp/v2-repeated-error-calibration/replay-combined
```

Evaluate every available candidate root against the fresh baseline. Omit only roots whose component was already marked deferred:

```bash
.venv/bin/python tools/model_v2.py evaluate-repeated-error-calibration \
  --config config/model_v2.yaml \
  --baseline-root /tmp/v2-repeated-error-calibration/replay-baseline \
  --first-five-root /tmp/v2-repeated-error-calibration/replay-first-five \
  --handoff-root /tmp/v2-repeated-error-calibration/replay-handoff \
  --run-conversion-root /tmp/v2-repeated-error-calibration/replay-run-conversion \
  --combined-root /tmp/v2-repeated-error-calibration/replay-combined \
  --official-postgame-root data/postgame \
  --implementation-revision "$(git rev-parse HEAD)" \
  --bootstrap-seed 20260714 \
  --bootstrap-resamples 2000 \
  --output /tmp/v2-repeated-error-calibration/acceptance-v1.json
```

Expected: every supplied root shares exact frozen snapshot identities, config, seed, and baseline manifest. Report first-five, handoff, and conversion decisions independently, then report a separate combined-replay decision when its root exists. Inspect candidate exclusions, block sizes, all confidence intervals, score-array invariants, and late-stream invariance.

- [ ] **Step 10: Promote only independently accepted fitted files into versioned paths**

Use atomic replacement and verify canonical checksums after the move. The acceptance manifest contains independent `first_five`, `handoff`, `run_conversion`, and optional `combined` decisions. An accepted component may be installed even when an unrelated component is deferred; only that component advances. First-five lifecycle advancement depends on the first-five decision and its pinned hashes, not another component's data floor. A deferred first-five component retains diagnostic fallback and quarantine; deferred conversion remains `artifact_unavailable` and fail-closed for active claims; deferred handoff has no fallback and therefore cannot be used by a strict v2 live writer. Do not create the separate `shadow_monitoring` approval manifest in this task; that requires a later explicit user approval after reviewing the acceptance report.

- [ ] **Step 11: Run tests and commit code plus accepted artifacts only**

Run: `.venv/bin/python -m unittest tests.model_v2.test_calibration_acceptance tests.model_v2.test_evaluate tests.model_v2.test_live_pipeline_cli -v`

Expected: PASS. Any data-limited component is visibly deferred and remains fail-closed.

Commit code and only artifacts that passed:

```bash
git add analysis_tools/model_v2/calibration_acceptance.py \
  analysis_tools/model_v2/evaluate.py \
  analysis_tools/model_v2/cli.py tools/model_v2.py \
  tests/model_v2/test_calibration_acceptance.py \
  tests/model_v2/test_evaluate.py \
  tests/model_v2/test_live_pipeline_cli.py
git add data/fitted/first-five-calibration-v1.json \
  data/fitted/bullpen-handoff-residual-v1.json \
  data/fitted/run-conversion-support-v1.json \
  data/model-v2-calibration/repeated-error-calibration-acceptance-v1.json
git commit -m "test: validate repeated-error calibrations"
```

If one or more generated paths do not exist because acceptance is deferred, omit those paths from `git add` and state that explicitly in the commit body.

---

### Task 11: End-to-End Compatibility, Documentation, and Final Verification

**Files:**
- Modify: `tests/model_v2/test_end_to_end.py`
- Modify: `tests/model_v2/test_live_pipeline.py`
- Modify: `docs/model-v2.md`

- [ ] **Step 1: Add a failing end-to-end legacy scenario**

Replay a v1 final pregame snapshot with no new artifacts. Assert byte-equivalent historical projections, F5 probabilities, priorities, hashes, normalized values, and rendered text. A compatibility reader may expose the original schema version but cannot apply new quarantine or conversion semantics to the v1 artifact.

- [ ] **Step 2: Add a failing end-to-end calibrated scenario**

Use v2 fixtures for both unavailable and accepted states. The unavailable fixture asserts diagnostic-only F5 behavior and fail-closed active conversion claims without changing full-game probabilities. The accepted fixture uses small deterministic artifacts and matching lifecycle manifest, then asserts calibrated F5 mean, early-exit-only handoff cluster, exact v2 gate, Korean reasons, component RNG isolation, and joint score identity.

- [ ] **Step 3: Run end-to-end tests**

Run: `.venv/bin/python -m unittest tests.model_v2.test_end_to_end tests.model_v2.test_live_pipeline -v`

Expected: FAIL before fixture and integration completion, then PASS.

- [ ] **Step 4: Document daily and lifecycle operations**

Document preflight, three fit commands, acceptance evaluation, deferred behavior, artifact validation, later approval-manifest creation, v1 replay compatibility, and the fact that YAML cannot clear quarantine. Include no credentials or authenticated source material.

- [ ] **Step 5: Run focused calibration suite**

Run:

```bash
.venv/bin/python -m unittest \
  tests.model_v2.test_calibration_data \
  tests.model_v2.test_first_five_calibration \
  tests.model_v2.test_handoff_residual \
  tests.model_v2.test_run_conversion_support \
  tests.model_v2.test_calibration_acceptance \
  tests.model_v2.test_starter \
  tests.model_v2.test_bullpen \
  tests.model_v2.test_live_input \
  tests.model_v2.test_simulation \
  tests.model_v2.test_market \
  tests.model_v2.test_live_pipeline \
  tests.model_v2.test_report \
  tests.model_v2.test_comparison \
  tests.model_v2.test_end_to_end -v
```

Expected: PASS.

- [ ] **Step 6: Run the complete repository suite**

Run: `.venv/bin/python -m unittest discover -s tests -v`

Expected: PASS with no time-dependent failures and no edits to unrelated user work.

- [ ] **Step 7: Verify repository hygiene**

Run:

```bash
git diff --check
git status --short
git diff -- analysis_tools/pregame_operations/report.py \
  tests/pregame_operations/test_report.py
```

Expected: no whitespace errors. Compare the recorded pre-implementation patch for the two user-modified report files against the final diff: every pre-existing hunk is still present, and only the expected calibration-label and short-window additions appear beside it. Generated caches, reports, credentials, cookies, sessions, and unreviewed live data remain untracked and uncommitted.

- [ ] **Step 8: Commit documentation and end-to-end coverage**

```bash
git add tests/model_v2/test_end_to_end.py \
  tests/model_v2/test_live_pipeline.py docs/model-v2.md
git commit -m "docs: explain repeated-error calibration lifecycle"
```

- [ ] **Step 9: Request independent code review before integration**

Use `superpowers:requesting-code-review` against the full implementation diff. Resolve Critical and Important findings with focused tests. Re-run the complete suite after every review fix.

---

## Completion Criteria

- Direction-aware 5이닝 monitor가 V1/V2와 over/under를 동일한 분모 규칙으로 감사한다.
- 검증 전 5이닝 total은 표에 남지만 통합 우선순위에서 격리된다.
- 유효한 fitted artifact가 있을 때만 중립 5이닝 비중이 `5 / 9`를 대체한다.
- 선발 pitcher-only 비율은 상대 공격 입력과 독립적이며 공격 근거가 이중 반영되지 않는다.
- handoff residual은 조기 강판 때만 기존 bridge에 한 번 적용되고 평균을 보존한다.
- handoff 또는 5이닝 전용 입력 변경이 late draw bytes를 바꾸지 않는다.
- run-conversion gate는 exact v2 계약으로 생성되고 score/probability를 변경하지 않는다.
- conversion artifact 부재 시 active response claim만 fail-closed 된다.
- v1 frozen artifact가 historical behavior로 재생되고 v2 writer가 완전한 lineage를 남긴다.
- YAML 단독 수정으로 lifecycle 또는 5이닝 quarantine을 해제할 수 없다.
- 초기 검증과 동결 재생 결과가 명세의 모든 분모, block, bootstrap, metric gate를 기록한다.
- 데이터가 부족하면 결과는 `deferred`이며 추정 artifact를 만들거나 우선순위를 개방하지 않는다.
- 기존 V1 생산 권한, V2 promotion gate, starter-survival, late-tail, cold suppression이 그대로 유지된다.
- focused suite와 전체 테스트가 통과하고, 기존 사용자 변경과 무관한 cache/report 파일은 커밋되지 않는다.
