# Final Whole-Branch Review: Third Fix Report

## Status

Implemented all five Important findings from
`final-review-third-fix-brief.md` with focused TDD regressions. The approved
`e5600f9` model changes and all V1/V2 scoring semantics remain unchanged. No
dependencies, browser or network access, main-worktree changes, merge, or push
were used.

## RED Evidence

After correcting the new tests so they isolated ordered identity rather than
an unrelated fixture-team mismatch, the focused command covered all five
findings:

```text
.venv/bin/python -m unittest \
  tests.model_v2.test_v1_shadow.V1CaptureTest.test_capture_preserves_ordered_team_identity \
  tests.pregame_pipeline.test_v1_adapter.V1AdapterTest.test_publication_binding_requires_ordered_team_identity \
  tests.pregame_pipeline.test_v1_adapter.V1AdapterTest.test_publication_binding_rejects_swapped_ordered_team_identity \
  tests.pregame_pipeline.test_v1_adapter.V1AdapterTest.test_standalone_comparison_accepts_missing_ordered_team_identity \
  tests.pregame_pipeline.test_publisher.PublisherTest.test_commit_cutoff_crossing_cleans_temporary_and_retry_succeeds \
  tests.pregame_pipeline.test_publisher.PublisherTest.test_publish_run_cleans_every_retryable_commit_failure \
  tests.pregame_pipeline.test_orchestrator.OrchestratorTest.test_v1_input_required_crossing_final_deadline_invalidates_parity \
  tests.pregame_pipeline.test_orchestrator.OrchestratorContractTest.test_naver_statistical_coverage_uses_declared_dates_not_observation -v
Ran 8 tests
FAILED (failures=11)
```

The failures proved:

- captured V1 artifacts omitted both ordered team IDs;
- publication accepted missing or swapped ordered IDs;
- the actual clock could cross first pitch before rename without rejection;
- checksum, fsync, callback, and rename failures left `.final.<run>.tmp`;
- `v1_input_required` bypassed the final deadline and retained parity success;
- schedule, game-info, and lineup `gday` values became statistical coverage.

The standalone comparison compatibility test passed during RED, confirming
that the regression did not require ordered IDs without canonical identities.

An adjacent existing shadow-enrollment test then exposed one stale V1 test
builder:

```text
.venv/bin/python -m unittest \
  tests.model_v2.test_live_pipeline.LivePipelineTest.test_prospective_shadow_enrollment_is_validated_and_idempotent -v
Ran 1 test
FAILED (failures=1: expected enrolled, got game_blocked)
```

The builder was updated to emit the same canonical ordered identity required
of newly captured V1 inputs.

## Implementation

- V1 capture now validates and preserves explicit `away_team_id` and
  `home_team_id` metadata without changing categorical, narrative, numeric, or
  scoring values.
- Publication binding requires both ordered IDs and compares the ordered pair
  exactly with the frozen canonical game identity. Standalone comparison
  remains backward compatible when canonical identities are absent.
- `publish_day` supplies an actual-clock cutoff callback that runs immediately
  before `os.rename`.
- `publish_run` removes temporary FINAL trees after retryable checksum, fsync,
  callback, cutoff, and rename failures while retaining the tree for a genuine
  differing immutable-output conflict.
- The final cold-deadline gate now applies to every returnable status,
  invalidates recorded parity success, and persists the existing partial
  limitation outcome.
- Naver `gday` is accepted only within `currentSeasonStats`; explicit coverage
  keys remain context independent and valid dates still use the conservative
  minimum.
- The operator documentation and V1 fixtures now describe and produce the
  ordered handoff metadata.

## Changed Files

```text
analysis_tools/model_v2/v1_shadow.py
analysis_tools/pregame_pipeline/orchestrator.py
analysis_tools/pregame_pipeline/publisher.py
analysis_tools/pregame_pipeline/v1_adapter.py
docs/pregame-pipeline.md
tests/fixtures/model_v2/v1_categorical_output.json
tests/model_v2/test_live_pipeline.py
tests/model_v2/test_v1_shadow.py
tests/pregame_pipeline/test_orchestrator.py
tests/pregame_pipeline/test_publisher.py
tests/pregame_pipeline/test_v1_adapter.py
.superpowers/sdd/final-review-third-fix-report.md
```

## GREEN Evidence

```text
Focused five-finding regression command shown under RED Evidence
Ran 8 tests
OK

.venv/bin/python -m unittest \
  tests.model_v2.test_v1_shadow \
  tests.pregame_pipeline.test_v1_adapter \
  tests.pregame_pipeline.test_publisher \
  tests.pregame_pipeline.test_orchestrator -v
Ran 119 tests
OK

.venv/bin/python -m unittest discover \
  -s tests/pregame_pipeline -p 'test_*.py' -v
Ran 159 tests
OK

.venv/bin/python -m unittest tests.model_v2.test_live_pipeline -v
Ran 45 tests
OK

git diff --check
clean
```

## Concerns

No known correctness concern remains in the requested scope. The complete
repository suite was not required or run; the specified suites and the
adjacent V1 live-pipeline suite all pass.
