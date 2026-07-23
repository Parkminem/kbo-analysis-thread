# Final Re-review Fix Report

## Status

Implemented all five Important findings and the adjacent failed-V1 snapshot
cleanup from `final-rereview-fix-brief.md`. No model scoring semantics,
dependencies, browser behavior, network data, or main-tree files changed.

## RED Evidence

The affected modules were green before adding regressions:

```text
.venv/bin/python -m unittest tests.pregame_pipeline.test_v1_adapter tests.pregame_pipeline.test_publisher tests.pregame_pipeline.test_orchestrator tests.pregame_pipeline.test_bullpen tests.model_v2.test_sources tests.test_market_lines -v
Ran 190 tests in 26.109s
OK
```

The first focused regression wave covered canonical V1 bindings, recovered
publication metadata, early snapshot cleanup, bullpen semantic isolation and
retry, default source timeout forwarding, Naver coverage, all deadline
checkpoints, and the market total deadline:

```text
.venv/bin/python -m unittest tests.pregame_pipeline.test_publisher.PublisherTest.test_publish_day_rejects_every_canonical_v1_binding_before_commit tests.pregame_pipeline.test_publisher.PublisherTest.test_recovered_build_is_restamped_with_commit_time_and_stable_path tests.pregame_pipeline.test_publisher.PublisherTest.test_publish_day_rejects_tampered_staging_bundle_checksum tests.pregame_pipeline.test_bullpen.BullpenLedgerTest.test_semantic_record_failures_are_retryable_and_game_isolated tests.pregame_pipeline.test_bullpen.BullpenLedgerTest.test_semantically_invalid_record_is_accepted_after_correction tests.pregame_pipeline.test_orchestrator.OrchestratorContractTest.test_default_network_adapters_receive_the_remaining_timeout tests.pregame_pipeline.test_orchestrator.OrchestratorContractTest.test_naver_statistical_coverage_uses_declared_dates_not_observation tests.pregame_pipeline.test_orchestrator.OrchestratorTest.test_market_refresh_deadline_stops_before_downstream_work tests.pregame_pipeline.test_orchestrator.OrchestratorTest.test_bundle_construction_crossing_deadline_skips_v2 tests.pregame_pipeline.test_orchestrator.OrchestratorTest.test_v2_projection_crossing_deadline_returns_partial tests.pregame_pipeline.test_orchestrator.OrchestratorTest.test_parity_crossing_deadline_returns_partial tests.model_v2.test_sources.NaverHttpClientTest.test_adapter_forwards_one_runtime_timeout_to_naver_http tests.test_market_lines.MarketLinesTest.test_market_snapshot_uses_one_total_deadline_across_sources -v
Ran 13 tests in 1.765s
FAILED (failures=16, errors=3)
```

The failures showed publication reaching V2 before schedule/team validation,
recovery retaining `17:20` metadata, leaked `.publish-*tmp` snapshots,
malformed bullpen records being marked processed or escaping, unforwarded
timeouts, observation dates being used as Naver coverage, and deadline
crossings continuing to downstream work or returning non-partial outcomes.

Self-review added two further RED checks:

```text
test_publish_day_binds_v1_and_renders_the_final_review
ERROR: FileExistsError: immutable FINAL output differs

test_semantic_record_failures_are_retryable_and_game_isolated
test_betman_requests_share_one_total_deadline
FAILED (failures=1, errors=1)
```

These exposed later-clock idempotent publication conflicts, empty pitcher
objects being accepted, and Betman's HTTP calls each receiving a fresh full
timeout.

## Implementation

- Added public `validate_v1_binding` and made finalize and publish use it for
  schema, game, frozen hash, scheduled time, away team, and home team checks.
- Validated frozen snapshot game identities before materialization and removed
  early copied V1 snapshots with guarded cleanup.
- Restamped recovered builds immediately before rename, rechecked first pitch,
  recorded the stable immutable destination, and regenerated nested and
  top-level checksums. Existing identical immutable builds are detected by
  stable build identity before restamping.
- Propagated remaining budgets to Naver and market adapters. Naver retries,
  sleeps, cache work, and HTTP requests share one deadline; Betman requests and
  OddsPortal share one market deadline.
- Added orchestrator deadline exits after each refresh, frozen bundle, V2,
  parity, and before a complete return. Deadline exits persist per-game
  limitations and partial run state, and cannot advance parity.
- Parsed each bullpen game into temporary state, converted expected semantic
  failures to game-local issues, delayed processed IDs until merge success,
  and cleared stale issues after corrected retry.
- Derived Naver `statistics_through` from recognized declared statistical dates
  using the conservative minimum while keeping `observed_at` independent.

## Changed Files

```text
analysis_tools/market_lines.py
analysis_tools/model_v2/sources.py
analysis_tools/pregame_pipeline/bullpen.py
analysis_tools/pregame_pipeline/orchestrator.py
analysis_tools/pregame_pipeline/publisher.py
analysis_tools/pregame_pipeline/v1_adapter.py
tests/model_v2/test_sources.py
tests/pregame_pipeline/test_bullpen.py
tests/pregame_pipeline/test_orchestrator.py
tests/pregame_pipeline/test_publisher.py
tests/test_market_lines.py
.superpowers/sdd/final-rereview-fix-report.md
```

## Recovery Provenance

The recovery regression materializes at
`2026-07-23T17:20:00+09:00`, interrupts before commit, then recovers without
rerunning V2 at `2026-07-23T17:35:00+09:00`. The immutable
`pipeline-run.json` and `FINALIZED` marker both report the later time,
`staging_root` names the existing immutable `final` directory, the publication
build marker hashes the restamped pipeline, and `verify_checksums` passes.

## Deadline Evidence

Injected-clock regressions prove that:

- default Naver and market adapters receive the remaining timeout;
- a refresh finishing after the deadline stops before response calculation;
- Betman and OddsPortal share a total market deadline;
- bundle construction crossing the deadline skips V2;
- V2 and parity crossings return persisted partial outcomes;
- parity success is invalidated when parity finishes after the deadline.

## Verification

```text
The exact 13-test command shown under RED Evidence was rerun unchanged.
Ran 13 tests in 0.910s
OK

.venv/bin/python -m unittest tests.pregame_pipeline.test_v1_adapter tests.pregame_pipeline.test_publisher tests.pregame_pipeline.test_orchestrator tests.pregame_pipeline.test_bullpen tests.model_v2.test_sources tests.test_market_lines -v
Ran 203 tests in 29.632s
OK

.venv/bin/python -m unittest discover -s tests/pregame_pipeline -p 'test_*.py' -v
Ran 153 tests in 48.505s
OK

git diff --check
clean
```

## Concerns

No known correctness concerns remain in the requested scope. The full
repository suite was intentionally not run because the brief reserves it for
the controller.
