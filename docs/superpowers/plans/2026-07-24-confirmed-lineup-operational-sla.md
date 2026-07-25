# KBO Confirmed-Lineup Operational SLA Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Connect source readiness, delta compilation, one-shot V1 input, report rendering, resumable publication, and wall-clock telemetry so a confirmed KBO lineup run normally finishes within five minutes and never exceeds ten minutes while sources respond.

**Architecture:** Add a focused `analysis_tools.pregame_operations` layer above the existing validated `analysis_tools.pregame_pipeline`. The new layer owns operational state, raw Visual readiness, date-independent source compilation, V1 slate splitting, report rendering, and checkpointed orchestration; it calls existing `prepare_day`, `finalize_day`, and `publish_day` without changing V1 baseball rules or V2 model calculations.

**Tech Stack:** Python 3.14 standard library, existing `analysis_tools.pregame_pipeline`, existing `analysis_tools.model_v2`, `unittest`, immutable JSON and Markdown artifacts

## Global Constraints

- Normal prepared run target: five minutes or less.
- Targeted external-refresh run target: eight minutes or less.
- Absolute limit while required sources respond: ten minutes.
- Warm local fixture target: 15 seconds or less.
- Preserve pitch and velocity parity tolerance `1e-9`.
- Preserve V1 production authority and V2 diagnostic authority.
- Preserve sample exclusions, run-conversion gates, bullpen tiers, fitted V2 artifact, and market policies.
- Betman supplies full-game and first-five totals.
- OddsPortal identifies moneyline favorite and exact full-game `+/-1.5`; prices never enter model direction or probability features.
- Never make past raw Visual profiles appear current and never treat weighted-only evidence as raw parity evidence.
- Do not bypass login, access controls, or source blocking.
- Do not add dependencies without prior user approval.
- Do not modify dirty `tools/build_daily_v2_bundle.py` or `tests/model_v2/test_daily_replay_bundle.py`.
- Use `.venv/bin/python -m unittest`; the repository does not require `pytest`.
- Every task ends with focused tests and an independent commit.

---

## File Structure

Create:

- `analysis_tools/pregame_operations/__init__.py`: supported public API.
- `analysis_tools/pregame_operations/contracts.py`: immutable operation state, checkpoints, budgets, work items.
- `analysis_tools/pregame_operations/state.py`: atomic state persistence and elapsed-time summaries.
- `analysis_tools/pregame_operations/visual.py`: raw Visual profile contract, manifest, readiness, delta work queue.
- `analysis_tools/pregame_operations/compiler.py`: date-independent source compiler and raw-response evidence.
- `analysis_tools/pregame_operations/v1_slate.py`: one-shot V1 slate validation and per-game capture generation.
- `analysis_tools/pregame_operations/report.py`: Korean product, response, cycle, bullpen, review, and priority rendering.
- `analysis_tools/pregame_operations/runner.py`: prepare/final/resume/status orchestration and stage reuse.
- `analysis_tools/pregame_operations/cli.py`: compact JSON CLI.
- `tools/pregame_day.py`: thin executable entry point.
- `tests/pregame_operations/`: unit, integration, performance tests and July 24 fixture manifest.

Modify:

- `analysis_tools/pregame_pipeline/publisher.py`: accept an optional validated report renderer before checksums.
- `docs/pregame-pipeline.md`: daily `pregame_day` workflow and SLA diagnostics.

Do not copy source-discovery, lineup normalization, response math, parity, V2 projection, or immutable publication logic into the new package.

---

### Task 1: Operation State, Checkpoints, and Wall-Clock Accounting

**Files:**
- Create: `analysis_tools/pregame_operations/__init__.py`
- Create: `analysis_tools/pregame_operations/contracts.py`
- Create: `analysis_tools/pregame_operations/state.py`
- Create: `tests/pregame_operations/__init__.py`
- Create: `tests/pregame_operations/test_state.py`

**Interfaces:**
- Consumes: repository root, game date, timezone-aware wall clock, monotonic clock.
- Produces: `OperationStore`, `OperationState`, `StageCheckpoint`, `TimeBudget`, `timing_summary(state, now)`.

- [ ] **Step 1: Write failing state and timing tests**

```python
# tests/pregame_operations/test_state.py
class OperationStateTest(unittest.TestCase):
    def test_checkpoint_is_atomic_and_reused_only_for_same_input_hash(self):
        store = OperationStore(self.root, date(2026, 7, 24), clock=self.clock)
        state = store.start(request_received_at=self.clock())
        store.complete("prepare", input_hash="sha256:" + "1" * 64,
                       output_hash="sha256:" + "2" * 64)
        self.assertTrue(store.can_reuse("prepare", "sha256:" + "1" * 64))
        self.assertFalse(store.can_reuse("prepare", "sha256:" + "3" * 64))

    def test_summary_separates_user_wait_external_operator_and_compute(self):
        checkpoint = StageCheckpoint(
            stage="analysis",
            status="complete",
            started_at="2026-07-24T17:48:00+09:00",
            ended_at="2026-07-24T17:50:52+09:00",
            input_hash="sha256:" + "1" * 64,
            output_hash="sha256:" + "2" * 64,
            elapsed_seconds=172.0,
            external_wait_seconds=40.0,
            operator_wait_seconds=120.0,
        )
        state = OperationState(
            schema_version="pregame-operation.v1",
            game_date="2026-07-24",
            request_received_at="2026-07-24T17:48:00+09:00",
            lineup_captured_at=None,
            prepare_ready_at=None,
            analysis_ready_at=None,
            v1_received_at=None,
            published_at="2026-07-24T17:53:00+09:00",
            resume_count=0,
            source_retry_count=0,
            checkpoints=(checkpoint,),
        )
        self.assertEqual(timing_summary(state)["user_wait_seconds"], 300.0)
        self.assertEqual(timing_summary(state)["compute_seconds"], 12.0)
```

- [ ] **Step 2: Run the tests and verify the package is absent**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_state -v`

Expected: FAIL with `ModuleNotFoundError: No module named 'analysis_tools.pregame_operations'`.

- [ ] **Step 3: Implement immutable contracts**

```python
# analysis_tools/pregame_operations/contracts.py
@dataclass(frozen=True)
class TimeBudget:
    normal_seconds: float = 300.0
    targeted_seconds: float = 480.0
    absolute_seconds: float = 600.0
    source_retry_limit: int = 1

@dataclass(frozen=True)
class StageCheckpoint:
    stage: str
    status: str
    started_at: str
    ended_at: str | None
    input_hash: str
    output_hash: str | None
    elapsed_seconds: float
    external_wait_seconds: float = 0.0
    operator_wait_seconds: float = 0.0

@dataclass(frozen=True)
class OperationState:
    schema_version: str
    game_date: str
    request_received_at: str
    lineup_captured_at: str | None
    prepare_ready_at: str | None
    analysis_ready_at: str | None
    v1_received_at: str | None
    published_at: str | None
    resume_count: int
    source_retry_count: int
    checkpoints: tuple[StageCheckpoint, ...]
```

- [ ] **Step 4: Implement atomic persistence and reuse**

```python
# analysis_tools/pregame_operations/state.py
class OperationStore:
    def __init__(self, repository_root, game_date, *, clock):
        self.path = (Path(repository_root) / "cache" / "pregame"
                     / game_date.isoformat() / "operations" / "state.json")
        self.clock = clock

    def can_reuse(self, stage, input_hash):
        row = next((item for item in self.load().checkpoints
                    if item.stage == stage), None)
        return bool(row and row.status == "complete"
                    and row.input_hash == input_hash and row.output_hash)

    def write(self, state):
        atomic_replace(self.path, canonical_json_bytes(asdict(state)))
```

`complete`, `fail`, `resume`, and `timing_summary` must preserve prior completed checkpoints, increment only the documented counters, and reject naive timestamps.

- [ ] **Step 5: Run focused tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_state -v`

Expected: all tests pass.

Commit:

```bash
git add analysis_tools/pregame_operations/__init__.py \
  analysis_tools/pregame_operations/contracts.py \
  analysis_tools/pregame_operations/state.py \
  tests/pregame_operations/__init__.py \
  tests/pregame_operations/test_state.py
git commit -m "feat: add pregame operation checkpoints"
```

---

### Task 2: Raw Visual Readiness and Targeted Work Queue

**Files:**
- Create: `analysis_tools/pregame_operations/visual.py`
- Create: `tests/pregame_operations/test_visual.py`

**Interfaces:**
- Consumes: canonical expected/final slates, raw Visual player documents, approved exclusions.
- Produces: `build_visual_manifest(...) -> dict`, `assess_visual_readiness(...) -> Readiness`, `build_visual_work_queue(...) -> tuple[SourceWorkItem, ...]`.

- [ ] **Step 1: Write failing raw-readiness tests**

```python
class VisualReadinessTest(unittest.TestCase):
    def test_weighted_only_player_is_not_raw_ready(self):
        manifest = build_visual_manifest(
            players={"P1": {"pitch_avg": .300, "velocity_avg": .280}},
            observed_at="2026-07-24T16:00:00+09:00",
        )
        self.assertEqual(manifest["players"]["P1"]["status"], "weighted_only")
        self.assertFalse(assess_visual_readiness(manifest, ("P1",)).ready)

    def test_only_added_uncached_player_enters_final_queue(self):
        queue = build_visual_work_queue(
            final_player_ids=("P1", "P2"),
            added_player_ids=("P2",),
            starter_changed=False,
            raw_ready_ids=("P1",),
        )
        self.assertEqual([row.player_id for row in queue], ["P2"])
```

- [ ] **Step 2: Run tests and verify they fail**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_visual -v`

Expected: FAIL because `visual.py` does not exist.

- [ ] **Step 3: Implement strict raw profile validation**

```python
REQUIRED_VELOCITY_BANDS = {"~120", "120~135", "135~150", "150+"}

def classify_profile(profile):
    stuff = profile.get("stuffStats")
    velocity = profile.get("velocityAvg")
    if isinstance(stuff, list) and stuff and isinstance(velocity, list) and velocity:
        return "raw_ready"
    if profile.get("pitch_avg") is not None and profile.get("velocity_avg") is not None:
        return "weighted_only"
    return "missing"
```

Validate finite AVG values, nonnegative integer opportunities, player identity, observed time before first pitch, full content hash, duplicate pitch labels, and duplicate velocity bands.

- [ ] **Step 4: Implement deterministic work queues**

```python
@dataclass(frozen=True)
class SourceWorkItem:
    source_kind: str
    player_id: str
    game_ids: tuple[str, ...]
    reason: str
    attempt: int = 0

def build_visual_work_queue(*, final_player_ids, added_player_ids,
                            starter_changed, raw_ready_ids):
    needed = set(final_player_ids) if starter_changed else set(added_player_ids)
    return tuple(SourceWorkItem("visual_batter", player_id, (),
                                "raw_profile_missing")
                 for player_id in sorted(needed - set(raw_ready_ids)))
```

The prepare queue must include expected-lineup and Naver candidate-roster IDs. It must deduplicate the same player across games.

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_visual -v`

Expected: all tests pass.

Commit:

```bash
git add analysis_tools/pregame_operations/visual.py \
  tests/pregame_operations/test_visual.py
git commit -m "feat: validate raw Visual readiness"
```

---

### Task 3: Date-Independent Source Compiler

**Files:**
- Create: `analysis_tools/pregame_operations/compiler.py`
- Create: `tests/pregame_operations/test_compiler.py`

**Interfaces:**
- Consumes: canonical slate, raw Visual manifest, starter profiles, source-backed baseball evidence, market, context.
- Produces: `compile_operation_sources(inputs: CompileInputs) -> CompiledSources`.

- [ ] **Step 1: Write failing compiler tests**

```python
class SourceCompilerTest(unittest.TestCase):
    def test_compiles_raw_response_without_date_specific_paths(self):
        inputs = self.inputs("2026-07-24")
        result = compile_operation_sources(inputs)
        raw = json.loads(result.raw_response_path.read_text())
        self.assertEqual(raw["schema_version"], "raw-response-evidence.v1")
        self.assertEqual(set(raw["batters"]), set(inputs.reliable_player_ids))
        self.assertEqual(len(raw["starters"]), 10)

    def test_rejects_weighted_only_player_before_pipeline_prepare(self):
        inputs = self.inputs("2026-07-24")
        inputs.visual_manifest["players"]["P1"]["status"] = "weighted_only"
        with self.assertRaisesRegex(ValueError, "raw Visual profile unavailable: P1"):
            compile_operation_sources(inputs)
```

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_compiler -v`

Expected: FAIL because compiler interfaces do not exist.

- [ ] **Step 3: Implement compiler contracts**

```python
@dataclass(frozen=True)
class CompileInputs:
    repository_root: Path
    game_date: date
    slate: CanonicalSlate
    reliable_player_ids: tuple[str, ...]
    visual_manifest: dict
    starter_profiles: dict
    baseball_evidence: dict
    market_thresholds: dict
    game_context: dict
    approved_exclusions: tuple[dict, ...]

@dataclass(frozen=True)
class CompiledSources:
    source_root: Path
    raw_response_path: Path
    baseball_evidence_path: Path
    market_path: Path
    context_path: Path
    content_hash: str
```

- [ ] **Step 4: Implement canonical source emission**

Use `canonical_json_bytes` and `atomic_replace`. Emit `source_kind` explicitly for every source. Translate Korean Visual pitch names with one shared map that includes 포심, 투심, 싱커, 슬라이더, 스위퍼, 커터, 체인지업, 포크, 커브. Never generate constant synthetic pitch arrays from weighted AVG.

```python
def compile_operation_sources(inputs):
    _require_raw_profiles(inputs)
    root = (inputs.repository_root / "data" / "pregame"
            / inputs.game_date.isoformat() / "sources")
    raw = _raw_response_document(inputs)
    paths = _write_documents(root, raw, inputs)
    return CompiledSources(root, *paths, canonical_json_hash(raw))
```

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_compiler -v`

Expected: all tests pass.

Commit:

```bash
git add analysis_tools/pregame_operations/compiler.py \
  tests/pregame_operations/test_compiler.py
git commit -m "feat: compile source-backed pregame inputs"
```

---

### Task 4: Checkpointed Prepare and Finalize Runner

**Files:**
- Create: `analysis_tools/pregame_operations/runner.py`
- Create: `tests/pregame_operations/test_runner.py`

**Interfaces:**
- Consumes: `OperationOptions`, provider callback for targeted raw profiles, existing pipeline APIs.
- Produces: `prepare_operation(options)`, `finalize_operation(options)`, `resume_operation(options)`, `operation_status(options)`.

- [ ] **Step 1: Write failing runner and resume tests**

```python
class OperationRunnerTest(unittest.TestCase):
    def test_v1_failure_resumes_without_v2_recompute(self):
        first = finalize_operation(self.options(v1_slate=None))
        self.assertEqual(first.status, "awaiting_v1")
        second = resume_operation(self.options(v1_slate=self.v1_path))
        self.assertEqual(second.metrics["v2_recomputes_after_resume"], 0)

    def test_same_visual_failure_retries_once(self):
        provider = CountingProvider(always_fail=True)
        result = finalize_operation(self.options(provider=provider))
        self.assertEqual(provider.calls["P2"], 2)
        self.assertEqual(result.state.source_retry_count, 1)
```

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_runner -v`

Expected: FAIL because runner does not exist.

- [ ] **Step 3: Implement options and provider protocol**

```python
class RawVisualProvider(Protocol):
    def fetch_many(self, player_ids: tuple[str, ...], *,
                   timeout_seconds: float) -> dict[str, dict]: ...

@dataclass(frozen=True)
class OperationOptions:
    repository_root: Path
    game_date: date
    expected_lineups: Path
    confirmed_lineups: Path | None
    v1_slate: Path | None
    visual_provider: RawVisualProvider
    budget: TimeBudget = TimeBudget()
    clock: Any = lambda: datetime.now(KST)
    monotonic_clock: Any = time.perf_counter
```

- [ ] **Step 4: Implement stage reuse and bounded retry**

The runner must:

1. hash stage inputs;
2. reuse valid checkpoints;
3. submit independent player IDs in one provider call, with the provider responsible for bounded concurrent requests;
4. retry failed IDs once;
5. compile sources;
6. call `prepare_day`;
7. call `finalize_day(verify_full_recompute=True)`;
8. stop at `awaiting_v1` without discarding staging;
9. resume at V1/publish;
10. stop at the absolute budget with explicit partial/blocked state.

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_runner -v`

Expected: all tests pass.

Commit:

```bash
git add analysis_tools/pregame_operations/runner.py \
  tests/pregame_operations/test_runner.py
git commit -m "feat: orchestrate resumable pregame operations"
```

---

### Task 5: One-Shot V1 Slate Adapter

**Files:**
- Create: `analysis_tools/pregame_operations/v1_slate.py`
- Create: `tests/pregame_operations/test_v1_slate.py`

**Interfaces:**
- Consumes: one `v1-pregame-slate.v1`, frozen snapshot, analysis packet, V1 freeze metadata.
- Produces: `materialize_v1_captures(...) -> Path`.

- [ ] **Step 1: Write failing identity and conflict tests**

```python
class V1SlateTest(unittest.TestCase):
    def test_materializes_all_games_with_canonical_binding(self):
        root = materialize_v1_captures(self.slate, self.binding, self.output)
        self.assertEqual(len(list(root.glob("*.json"))), 5)
        payload = json.loads((root / "20260724-NC-SSG.json").read_text())
        self.assertEqual(payload["away_team_id"], "NC")
        self.assertEqual(payload["home_team_id"], "SSG")

    def test_rejects_opposite_side_and_run_line(self):
        self.slate["games"][0]["side"] = "NC"
        self.slate["games"][0]["run_line"] = {"team_id": "SSG", "line": 1.5}
        with self.assertRaisesRegex(ValueError, "side and run-line direction conflict"):
            materialize_v1_captures(self.slate, self.binding, self.output)
```

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_v1_slate -v`

Expected: FAIL because `materialize_v1_captures` is unavailable.

- [ ] **Step 3: Implement strict slate validation**

Validate schema, exact game set, score 0 through 100, exact `+/-1.5`, finite JSON, no duplicate products, no opposite winning sides, first-pitch causality, and frozen input hash.

```python
def validate_v1_slate(payload, binding):
    if payload["schema_version"] != "v1-pregame-slate.v1":
        raise ValueError("unsupported V1 slate schema")
    if {row["game_id"] for row in payload["games"]} != set(binding):
        raise ValueError("V1 slate game set mismatch")
    return payload
```

- [ ] **Step 4: Implement per-game capture materialization**

Automatically inject ordered team IDs, scheduled first pitch, V1 freeze hash, threshold hash, artifact-store revision, and frozen input hash. Then call existing `validate_v1_binding` for every emitted capture.

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_v1_slate -v`

Expected: all tests pass.

Commit:

```bash
git add analysis_tools/pregame_operations/v1_slate.py \
  tests/pregame_operations/test_v1_slate.py
git commit -m "feat: accept one-shot V1 pregame slates"
```

---

### Task 6: Korean Final Report Renderer and Publisher Hook

**Files:**
- Create: `analysis_tools/pregame_operations/report.py`
- Modify: `analysis_tools/pregame_pipeline/publisher.py`
- Create: `tests/pregame_operations/test_report.py`
- Modify: `tests/pregame_pipeline/test_publisher.py`

**Interfaces:**
- Consumes: analysis packet, validated V1 captures, V2 artifacts.
- Produces: `render_confirmed_report(...) -> str`; optional `PublishOptions.report_renderer`.

- [ ] **Step 1: Write failing renderer tests**

```python
class ConfirmedReportTest(unittest.TestCase):
    def test_report_contains_required_sections_and_no_opposite_priority(self):
        text = render_confirmed_report(self.packet, self.v1, self.v2)
        for heading in ("상품별 통합표", "구종·구속 대응", "타격 사이클",
                        "불펜", "경기 리뷰", "통합 우선순위", "제한 사항"):
            self.assertIn(heading, text)
        priority = text.split("## 통합 우선순위", 1)[1].split("## 제한 사항", 1)[0]
        self.assertIn("NC 승", priority)
        self.assertNotIn("SSG +1.5", priority)

    def test_side_probability_is_labeled_tie_excluded(self):
        text = render_confirmed_report(self.packet, self.v1, self.v2)
        self.assertIn("무승부 제외", text)
```

- [ ] **Step 2: Write failing publisher-hook test**

Assert the renderer runs before `SHA256SUMS`, `final-review.md` is included in checksums, and renderer failure leaves no `final/`.

- [ ] **Step 3: Implement deterministic report rendering**

Use only structured fields. Sort games by scheduled first pitch and game ID, priorities by descending V1 score then stable product order, format AVG to three decimals and V2 probabilities to one decimal percent. Do not infer missing V1 picks from narrative text.

- [ ] **Step 4: Add the publisher hook**

```python
@dataclass(frozen=True)
class PublishOptions:
    # existing fields unchanged
    report_renderer: Any | None = None

# inside _build_publication_staging, before checksums
review = (options.report_renderer(packet, v1_root, game_ids, v2_result)
          if options.report_renderer else _final_review(...))
atomic_replace(build_root / "final-review.md", review.encode("utf-8"))
```

The default path must remain byte-compatible for existing callers.

- [ ] **Step 5: Run tests and commit**

Run:

```bash
.venv/bin/python -m unittest \
  tests.pregame_operations.test_report \
  tests.pregame_pipeline.test_publisher -v
```

Expected: all tests pass.

Commit:

```bash
git add analysis_tools/pregame_operations/report.py \
  analysis_tools/pregame_pipeline/publisher.py \
  tests/pregame_operations/test_report.py \
  tests/pregame_pipeline/test_publisher.py
git commit -m "feat: render confirmed pregame reports"
```

---

### Task 7: Operational CLI, Status, and Resume

**Files:**
- Create: `analysis_tools/pregame_operations/cli.py`
- Create: `tools/pregame_day.py`
- Create: `tests/pregame_operations/test_cli.py`

**Interfaces:**
- Consumes: `prepare`, `final`, `status`, `resume` CLI arguments.
- Produces: one JSON result on stdout and stable exit codes.

- [ ] **Step 1: Write failing CLI tests**

```python
class PregameDayCliTest(unittest.TestCase):
    def test_status_reports_elapsed_budget_and_remaining_stage(self):
        result = run_cli("status", "--date", "2026-07-24", "--repo", self.root)
        self.assertEqual(result["status"], "awaiting_v1")
        self.assertEqual(result["remaining_stage"], "v1")
        self.assertLessEqual(result["budget"]["absolute_seconds"], 600)

    def test_resume_reuses_analysis_checkpoint(self):
        result = run_cli("resume", "--date", "2026-07-24",
                         "--v1-slate", self.v1_path)
        self.assertEqual(result["reused_stages"], ["prepare", "analysis"])
```

- [ ] **Step 2: Run tests and verify failure**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_cli -v`

Expected: FAIL because CLI files do not exist.

- [ ] **Step 3: Implement parser and exit contract**

Commands:

```text
pregame_day prepare --date DATE --expected-lineups PATH
pregame_day final --date DATE --expected-lineups PATH --lineups PATH
pregame_day status --date DATE
pregame_day resume --date DATE [--v1-slate PATH]
```

Exit codes: `0 complete/prepared`, `3 awaiting_v1`, `4 partial`, `5 blocked`, `2 invalid_contract`.

- [ ] **Step 4: Implement thin tool entry point**

```python
#!/usr/bin/env python3
from analysis_tools.pregame_operations.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
```

The JSON output must include elapsed time, cache readiness, targeted IDs, completed/partial/blocked games, remaining stage, estimated budget status, parity, V2 counts, and published root.

- [ ] **Step 5: Run tests and commit**

Run: `.venv/bin/python -m unittest tests.pregame_operations.test_cli -v`

Expected: all tests pass.

Commit:

```bash
git add analysis_tools/pregame_operations/cli.py \
  tools/pregame_day.py \
  tests/pregame_operations/test_cli.py
git commit -m "feat: add pregame operations CLI"
```

---

### Task 8: July 24 Regression, Performance Gates, and Operations Docs

**Files:**
- Create: `tests/pregame_operations/fixtures/2026-07-24/fixture-manifest.json`
- Create: `tests/pregame_operations/fixtures/2026-07-24/raw-visual-profiles.json`
- Create: `tests/pregame_operations/test_golden_20260724.py`
- Create: `tests/pregame_operations/test_performance.py`
- Modify: `docs/pregame-pipeline.md`

**Interfaces:**
- Consumes: sanitized July 24 source-backed fixture with five games and 90 hitters.
- Produces: end-to-end regression and documented daily workflow.

- [ ] **Step 1: Build a minimal sanitized fixture**

The 2026-07-25 approval supersedes the impossible exact-83-raw expectation.
The fixture manifest must list five game IDs, 90 lineup identities, 81
source-backed raw-ready Visual players, two `weighted_only` players, seven
approved exclusions, ten starters, five market rows, ten bullpen rows, ten
cycle rows, and expected frozen hashes. Do not copy mutable cache paths or
postgame results.

- [ ] **Step 2: Write the golden regression**

```python
class July24GoldenTest(unittest.TestCase):
    def test_confirmed_operation_stages_three_and_blocks_weighted_only_games(self):
        result = run_july24_fixture()
        self.assertEqual(result.counts, {"completed": 3, "partial": 0, "blocked": 2})
        self.assertEqual(result.v2_counts, {"projected": 3, "blocked": 0,
                                            "market_partial": 0})
        self.assertEqual(result.parity["status"], "passed")
        self.assertIsNone(result.published_root)
```

- [ ] **Step 3: Write performance and retry tests**

```python
def test_twenty_parallel_one_second_fetches_finish_under_thirty_seconds():
    provider = DelayedProvider(delay=1.0, count=20)
    started = time.perf_counter()
    result = run_targeted_refresh(provider)
    self.assertLess(time.perf_counter() - started, 30.0)
    self.assertEqual(result.completed, 20)

def test_warm_end_to_end_fixture_is_under_fifteen_seconds():
    started = time.perf_counter()
    result = run_july24_fixture(warm=True)
    self.assertLess(time.perf_counter() - started, 15.0)
    self.assertEqual(result.status, "complete")

def test_july24_delta_targets_only_seventeen_changed_players():
    result = run_july24_fixture(stage="delta")
    self.assertEqual(len(result.targeted_player_ids), 19)
    self.assertEqual(result.reordered_player_queries, 0)

def test_partial_rerun_is_under_five_seconds_without_external_or_v2_work():
    prepared = run_july24_fixture(stop_after="partial")
    started = time.perf_counter()
    rerun = run_july24_fixture(previous=prepared)
    self.assertLess(time.perf_counter() - started, 5.0)
    self.assertEqual(rerun.external_fetch_count, 0)
    self.assertEqual(rerun.v2_compute_count, 0)

def test_identical_rerun_reuses_sources_and_v2():
    first = run_july24_fixture(warm=True)
    second = run_july24_fixture(warm=True, previous=first)
    self.assertEqual(second.external_fetch_count, 0)
    self.assertEqual(second.v2_compute_count, 0)
```

- [ ] **Step 4: Update daily operations documentation**

Document:

```bash
.venv/bin/python tools/pregame_day.py prepare \
  --date 2026-07-24 \
  --expected-lineups cache/kbo_2026-07-24_expected_lineups.json

.venv/bin/python tools/pregame_day.py final \
  --date 2026-07-24 \
  --expected-lineups cache/kbo_2026-07-24_expected_lineups.json \
  --lineups data/pregame/2026-07-24/sources/confirmed-lineups.json

.venv/bin/python tools/pregame_day.py resume \
  --date 2026-07-24 \
  --v1-slate data/pregame/2026-07-24/v1-slate.json
```

Include raw readiness, `weighted_only`, status interpretation, ten-minute budget, first-pitch cutoff, and recovery steps.

- [ ] **Step 5: Run focused and full verification**

Run:

```bash
.venv/bin/python -m unittest discover \
  -s tests/pregame_operations -p 'test_*.py' -v
.venv/bin/python -m unittest discover \
  -s tests/pregame_pipeline -p 'test_*.py' -v
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```

Expected: all suites pass. Record exact test count and elapsed time; do not claim completion from focused tests alone.

- [ ] **Step 6: Commit**

```bash
git add tests/pregame_operations/fixtures/2026-07-24/fixture-manifest.json \
  tests/pregame_operations/test_golden_20260724.py \
  tests/pregame_operations/test_performance.py \
  docs/pregame-pipeline.md
git commit -m "test: prove confirmed lineup operations SLA"
```

---

## Final Verification

- [ ] Confirm `git diff --check` passes.
- [ ] Confirm unrelated dirty files remain unchanged.
- [ ] Confirm all focused and full tests pass.
- [ ] Confirm the July 24 warm fixture finishes under 15 seconds.
- [ ] Confirm V1 binding failure resumes without V2 recomputation.
- [ ] Confirm report generation occurs before checksums.
- [ ] Confirm no dependency file changed.
- [ ] Confirm no market price entered model features.
- [ ] Confirm raw Visual parity never uses weighted-only evidence.
- [ ] Confirm one immutable final tree contains snapshot, V1 captures, V2 output, Korean review, checksums, and FINALIZED marker.
