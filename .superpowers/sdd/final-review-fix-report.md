# Final Review Fix Report

## Status

All three Critical and seven Important findings in
`final-review-fix-brief.md` are implemented and verified.

Implementation commit:

`7646398bb522987d460f301e32a78465a8c7b419`

No V1 or V2 scoring semantics were changed. In particular,
`analysis_tools/model_v2/live_input.py` has no diff.

## TDD RED Evidence

The initial focused regression selection ran 18 tests and failed with
`12 failures, 8 errors`. A dedicated parity-reset regression then failed with
one additional error. The observed RED behaviors were:

1. Documented `data/pregame/YYYY-MM-DD/sources` ingress made first publication
   raise an immutable-output conflict.
2. Relocated publication replay still depended on staging/repository paths;
   staging checksum acceptance also did not reject a tampered declared bundle.
3. Bundle clock injection was unsupported, selected source provenance was
   absent (`KeyError: selected_sources`), publication had no clock contract,
   and derived timestamps were backdated to lineup capture time.
4. An identity-only confirmed hitter did not request Statiz refresh.
5. A normal four-pitch Naver starter left the game unprojected because the
   legacy mix was ambiguous.
6. Wrong-game, wrong-input-hash, and wrong-baseball-hash artifacts were all
   counted as cache hits; a corrupt index raised `JSONDecodeError`.
7. A malformed bullpen record was marked processed and ignored after repair.
8. Published `pipeline-run.json` still reported `v1_input_required`.
9. Nonconsecutive dates disabled verification, a date gap did not reset the
   streak, structural mismatch raised `AssertionError`, and the dedicated
   failure-reset test raised `AttributeError` because no result recorder
   existed.
10. Late refresh records were accepted, timeout propagation was unsupported,
    and no preassembly monotonic deadline API existed.

Additional focused RED checks found during self-review:

- `test_publish_day_rejects_tampered_staging_bundle_checksum` reached snapshot
  parsing instead of rejecting the checksum mismatch.
- The compatibility wrapper reported lineup capture time while its manifest
  contained the actual freeze time.
- Refreshed market provenance invented `statistics_through=game_date` instead
  of preserving the non-statistical `None` contract.
- A second finalize with a later truthful freeze time recomputed baseball
  (`v2_baseball_recomputes == 1`) even though only market thresholds changed.

Each of these checks was observed RED before its corresponding production
change and rerun GREEN afterward.

## Implemented Fixes

1. Publication now preserves mutable ingress and atomically commits immutable
   output to `data/pregame/YYYY-MM-DD/final`. Identical publication is
   idempotent; differing content is a hard conflict.
2. Manifest paths remain bundle-relative. Staging and publication project with
   their active `v2-input` root. Nested and top-level checksums are validated,
   and published replay succeeds after cache/staging removal.
3. Prepared `SourceRecord` values flow into component provenance with exact
   path, observation time, statistics-through value, content hash, and
   freshness status. Injected aware clocks record actual freeze/publication
   time and enforce strict pre-first-pitch cutoffs. Market/final
   statistics-through values remain `None`.
4. Lineup identities are stored separately from statistical profiles.
   Refresh planning and bundle eligibility delegate to the existing V2 hitter
   completeness predicate.
5. Public `normalize_starter_profile` emits `full_pitch_mix` and
   `top3_velocity_mix`, while retaining the legacy `pitch_mix` field needed by
   downstream V2 input. Naver refresh, response input, bundle assembly,
   compatibility tooling, and packet serialization use it.
6. V2 cache reuse validates identity, input pointer, projection/simulation
   hash, artifact hash, source hashes, config, feature schema, parameters, and
   fitted artifact. Corrupt indexes become empty caches. Mixed hit/miss slates
   recompute only misses and merge results. The volatile final freeze timestamp
   hash is excluded from baseball cache validity while stable evidence,
   visual, and context hashes remain required.
7. Bullpen game IDs enter `processed_game_ids` only after strict parsing.
8. Publication writes a completed pipeline record with frozen/build/source,
   V1, fitted/config, immutable-root, and publication-time metadata before
   checksumming and commit.
9. Parity comparisons raise explicit `ValueError`; state is a consecutive
   streak, failures clear it, gaps restart it, reruns are idempotent, and five
   consecutive successful FINAL dates are required before verification is
   optional.
10. Refresh boundaries check the deadline before and after calls, discard late
    records, pass remaining timeout where supported, and check again before
    frozen assembly and immutable publication.

The pregame-side completeness adapter directly calls the existing private
non-scoring V2 predicate. This is intentional: changing the dirty V2 core was
forbidden, while copying the predicate would risk semantic drift. Delegation
keeps behavior byte-for-byte identical to the existing predicate.

## Publication Evidence

- `test_documented_ingress_topology_publishes_to_immutable_child` creates the
  exact documented `sources/confirmed-lineups.json` path, publishes to
  `final/`, confirms ingress bytes are unchanged, confirms identical reuse,
  and confirms differing publication fails.
- `test_bundle_preserves_selected_source_metadata_and_staging_checksum`
  compares every declared nested digest with the staged file bytes.
- `test_publish_day_rejects_tampered_staging_bundle_checksum` proves a
  divergent staged bundle is rejected before V2 build.
- `test_publish_day_binds_v1_and_renders_the_final_review` validates both
  checksum layers, removes `cache/`, and projects successfully using only the
  published manifest, published runtime snapshots, published V1 captures, and
  published `v2-input` root (`projected=1`, `blocked=0`).

## Clock Evidence

- Bundle and orchestration tests inject `2026-07-23T17:15:00+09:00` and assert
  that manifest/final snapshot generation uses that freeze time while lineup
  source capture remains unchanged.
- Publication rejects a clock value equal to first pitch.
- Publication records its post-build clock value and checks the clock again
  immediately before the atomic rename.
- Historical pregame fixtures pass explicit replay clocks; production
  defaults use the actual KST clock.
- The compatibility wrapper now reports the generated time read from the
  frozen manifest rather than lineup capture time.

## Verification

Commands and final results:

```bash
.venv/bin/python -m py_compile analysis_tools/pregame_pipeline/__init__.py analysis_tools/pregame_pipeline/bullpen.py analysis_tools/pregame_pipeline/bundle.py analysis_tools/pregame_pipeline/orchestrator.py analysis_tools/pregame_pipeline/profile_contracts.py analysis_tools/pregame_pipeline/publisher.py analysis_tools/pregame_pipeline/source_index.py tools/build_daily_v2_bundle.py
```

Result: success.

```bash
.venv/bin/python -m unittest tests.model_v2.test_daily_replay_bundle -v
```

Result: `Ran 11 tests in 0.560s`, `OK`.

```bash
.venv/bin/python -m unittest tests.pregame_pipeline.test_bullpen tests.pregame_pipeline.test_bundle tests.pregame_pipeline.test_source_index tests.pregame_pipeline.test_orchestrator tests.pregame_pipeline.test_publisher tests.pregame_pipeline.test_cli tests.pregame_pipeline.test_golden_20260723 tests.pregame_pipeline.test_real_local_integration -v
```

Result: `Ran 115 tests in 35.730s`, `OK`.

```bash
.venv/bin/python -m unittest discover -s tests/pregame_pipeline -p 'test_*.py' -v
```

Result: `Ran 143 tests in 46.303s`, `OK`.

```bash
git diff --check
```

Result: success with no output.

The full repository suite was intentionally not run, as directed by the
brief.

## Changed Files

- `.superpowers/sdd/final-review-fix-report.md`
- `analysis_tools/pregame_pipeline/__init__.py`
- `analysis_tools/pregame_pipeline/bullpen.py`
- `analysis_tools/pregame_pipeline/bundle.py`
- `analysis_tools/pregame_pipeline/orchestrator.py`
- `analysis_tools/pregame_pipeline/profile_contracts.py`
- `analysis_tools/pregame_pipeline/publisher.py`
- `analysis_tools/pregame_pipeline/source_index.py`
- `docs/pregame-pipeline.md`
- `docs/superpowers/specs/2026-07-23-final-lineup-fast-path-design.md`
- `tests/model_v2/test_daily_replay_bundle.py`
- `tests/pregame_pipeline/test_bullpen.py`
- `tests/pregame_pipeline/test_bundle.py`
- `tests/pregame_pipeline/test_golden_20260723.py`
- `tests/pregame_pipeline/test_orchestrator.py`
- `tests/pregame_pipeline/test_publisher.py`
- `tests/pregame_pipeline/test_real_local_integration.py`
- `tools/build_daily_v2_bundle.py`

## Remaining Concerns

- The pregame completeness adapter intentionally depends on a private V2
  non-scoring predicate because the approved scope forbids editing the dirty
  V2 core. A future V2 API cleanup should expose that predicate publicly.
- The large orchestrator and duplicated V1 loading/identity code remain the
  recorded minor debt; this fix wave did not broaden into that refactor.
- Repository-wide tests remain for the controller's re-review.
