# KBO V2 라이브 예측 파이프라인 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (- [ ]) syntax for tracking.

**목표:** 확정 KBO 전 경기 스냅샷과 로컬 야구 데이터를 V2 입력으로 컴파일하고, V1·V2 비교표와 SHADOW 자료를 한 명령으로 생성하는 재현 가능한 라이브 파이프라인을 구축한다.

**구조:** 로컬 소스 매니페스트 로더가 파일과 hash를 검증하고, fitted prior 어댑터와 라이브 입력 컴파일러가 시장 데이터가 없는 baseball_input을 만든다. 기존 시뮬레이터와 시장 변환기를 호출한 뒤 별도 비교·보고 계층이 V1 운영 판단과 V2 SHADOW 판단을 나란히 저장한다. 전향적 실행만 기존 SHADOW 원장에 등록하고 replay는 구조적으로 등록할 수 없게 한다.

**기술 스택:** Python 3.14, Pydantic 2, PyYAML, 표준 라이브러리 dataclasses/json/hashlib/pathlib/unittest, 기존 analysis_tools.model_v2 모듈

## 전역 제약

- V1이 승격 전까지 유일한 최종 통합 우선순위 판단 권한을 가진다.
- V2는 확률, 예상점수, 점수 분포, 상품별 SHADOW 판단만 제공한다.
- side priority calibration이 pending이면 승패와 연결 핸디캡을 V2 자동 우선순위에 올리지 않는다.
- Betman은 풀게임·5이닝 언더오버 기준점, OddsPortal은 승패 출처와 정확히 +1.5/-1.5 핸디캡만 제공한다.
- 배당, 환급률, 인기, 배당 변동, 시장 URL과 수집 시각은 야구 특성, baseball_input_hash, seed, draw hash에 들어갈 수 없다.
- Visual Baseball 대응 데이터는 실제 기회 수로 축소하며 미확보 표본 수를 임의로 만들지 않는다.
- 타격 사이클의 중첩 구간을 독립 가점으로 합산하지 않는다.
- 불펜 A/B/C/D 티어는 역할을 기준으로 유지하고 최근 한 경기 결과로 티어를 변경하지 않는다.
- 한 경기의 오류가 다른 경기의 예측을 지우면 안 된다.
- replay 결과는 항상 prospective_eligible: false이며 SHADOW 등록 원장에 쓸 수 없다.
- 새로운 라이브러리가 필요하면 설치 전에 사용자 승인을 받는다. 이 계획은 새 의존성을 요구하지 않는다.
- 테스트는 저장소 기존 방식인 unittest로 실행한다.
- worktree에는 .venv가 없으므로 /Users/minhyeok/workspaces/analytical_app/.venv/bin/python을 사용한다.

---

## 파일 구조

- analysis_tools/model_v2/live_sources.py: 소스 매니페스트, 경로, 시각, SHA-256 검증과 JSON 로딩
- analysis_tools/model_v2/live_priors.py: v2-initial.json을 라이브 컴파일용 고정 사전분포로 변환
- analysis_tools/model_v2/live_input.py: 선발, 타선, 사이클, 불펜, 환경을 baseball_input으로 컴파일
- analysis_tools/model_v2/comparison.py: V1 운영 결과와 V2 SHADOW 결과의 상품별 비교
- analysis_tools/model_v2/live_pipeline.py: 전 경기 오류 격리, 예측, 불변 저장, prospective/replay와 SHADOW 등록
- analysis_tools/model_v2/live_report.py: 경기별·전 경기 한글 Markdown 렌더링
- analysis_tools/model_v2/config.py, config/model_v2.yaml: 라이브 확보율과 변환 상수
- analysis_tools/model_v2/cli.py, tools/model_v2.py, docs/model-v2.md: project-slate 명령
- tests/model_v2/test_live_sources.py: 소스 매니페스트 계약
- tests/model_v2/test_live_priors.py: fitted artifact 사용과 불일치 차단
- tests/model_v2/test_live_input.py: 선발·타선·사이클·불펜·환경 컴파일
- tests/model_v2/test_comparison.py: 확률 방향, V1 권한, 상품 일치·불일치
- tests/model_v2/test_live_pipeline.py: 다경기 오류 격리와 prospective/replay
- tests/model_v2/test_live_pipeline_cli.py: 단일 명령 E2E와 한글 보고서
- tests/model_v2/live_test_support.py: 새 테스트가 공유하는 9명 라인업, fitted prior, 소스 매니페스트, V1·V2 fixture 생성기
- tests/fixtures/model_v2/live_slate/: 비밀정보가 없는 2026-07-19 5경기 replay fixture

---

### 작업 1: 승인된 V2 기준선 보정을 격리 브랜치에 반영

**파일:**
- 수정: analysis-model/merge_log.md
- 수정: analysis-model/v2/core.md
- 수정: analysis_tools/model_v2/cli.py
- 수정: analysis_tools/model_v2/config.py
- 수정: analysis_tools/model_v2/fit.py
- 수정: analysis_tools/model_v2/market.py
- 수정: analysis_tools/model_v2/starter.py
- 수정: config/model_v2.yaml
- 수정: tests/model_v2/test_config.py
- 수정: tests/model_v2/test_evaluate.py
- 수정: tests/model_v2/test_market.py
- 수정: tests/model_v2/test_starter.py

**인터페이스:**
- 입력: 원래 작업공간 /Users/minhyeok/workspaces/analytical_app에 이미 존재하는 위 12개 파일의 승인된 미커밋 diff
- 출력: SidePriorityConfig, 무승부 제외 승률, pending 승패 우선순위 차단, V1·V2 방향 합의 gate, 수정된 command-suppression 방향, 검증 구간이 기록된 fitted artifact

- [ ] **1단계: 승인된 테스트 변경만 먼저 반영**

원래 작업공간의 test_config.py, test_evaluate.py, test_market.py, test_starter.py diff에서 테스트 hunk만 apply_patch로 옮긴다. 시장 테스트에는 다음 계약이 있어야 한다.

~~~python
def test_pending_calibration_blocks_side_and_linked_handicap_priorities(self):
    result = translate_thresholds(
        self.simulation,
        {
            "full_game_handicap": {"team_id": "LG", "line": -1.5},
            "side": {"team_id": "LG"},
        },
        priority_policy={
            "calibration_status": "pending",
            "minimum_no_tie_probability": None,
            "minimum_win_probability_gap": None,
            "require_v1_v2_direction_agreement": True,
        },
    )
    self.assertEqual(result["priorities"], [])
    self.assertEqual(
        {row["reason"] for row in result["priority_blocks"]},
        {"side_priority_calibration_pending", "linked_side_priority_ineligible"},
    )
~~~

마진 분위수 중첩 구조를 읽지 못해 핸디캡 확률이 0 또는 1로 붕괴하는 회귀도 먼저 고정한다.

~~~python
def test_handicap_probability_reads_nested_margin_percentiles(self):
    result = translate_thresholds(
        self.simulation,
        {"full_game_handicap": {"team_id": "LG", "line": -1.5}},
    )
    cover = result["products"]["full_game_handicap"]["probabilities"]["cover"]
    self.assertGreater(cover, 0.0)
    self.assertLess(cover, 1.0)
~~~

- [ ] **2단계: 기준선 테스트가 올바르게 실패하는지 확인**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_config tests.model_v2.test_evaluate \
  tests.model_v2.test_market tests.model_v2.test_starter -v
~~~

예상: SidePriorityConfig, priority_blocks, validation provenance, 수정된 command-suppression 동작이 없고 핸디캡 표준편차가 0.001로 붕괴해 FAIL.

- [ ] **3단계: 승인된 production·문서 hunk만 반영**

설정 계약은 다음과 같아야 한다.

~~~python
class SidePriorityConfig(StrictModel):
    calibration_status: Literal["pending", "calibrated"]
    minimum_no_tie_probability: float | None = Field(gt=0.5, lt=1.0)
    minimum_win_probability_gap: float | None = Field(gt=0.0, lt=1.0)
    require_v1_v2_direction_agreement: StrictBool
~~~

~~~yaml
market:
  full_game_handicap: 1.5
  allow_odds_as_features: false
  side_priority:
    calibration_status: pending
    minimum_no_tie_probability: null
    minimum_win_probability_gap: null
    require_v1_v2_direction_agreement: true
~~~

선발 command-suppression은 다음 방향을 사용한다.

~~~python
command_suppression = _sigmoid(
    (0.10 - walk_rate) * 11.0 + ((k_rate - walk_rate) - 0.16) * 2.5
)
~~~

핸디캡 정규근사 표준편차는 루트와 중첩 분위수를 모두 지원한다.

~~~python
def _stddev_from_percentiles(summary):
    percentiles = _mapping(summary.get("percentiles"))
    p10 = _number_or_none(summary.get("p10", percentiles.get("p10")))
    p90 = _number_or_none(summary.get("p90", percentiles.get("p90")))
    if p10 is not None and p90 is not None:
        return max(0.001, (p90 - p10) / 2.563)
    return max(0.001, _float(summary.get("stddev")))
~~~

- [ ] **4단계: 보정 테스트 통과 확인**

2단계 명령을 다시 실행한다.

예상: 모두 PASS.

- [ ] **5단계: 기준선 보정 커밋**

~~~bash
git add analysis-model/merge_log.md analysis-model/v2/core.md \
  analysis_tools/model_v2/cli.py analysis_tools/model_v2/config.py \
  analysis_tools/model_v2/fit.py analysis_tools/model_v2/market.py \
  analysis_tools/model_v2/starter.py config/model_v2.yaml \
  tests/model_v2/test_config.py tests/model_v2/test_evaluate.py \
  tests/model_v2/test_market.py tests/model_v2/test_starter.py
git commit -m "fix: preserve approved V2 calibration gates"
~~~

---

### 작업 2: 라이브 설정과 fitted prior 어댑터

**파일:**
- 생성: analysis_tools/model_v2/live_priors.py
- 생성: tests/model_v2/test_live_priors.py
- 생성: tests/model_v2/live_test_support.py
- 수정: analysis_tools/model_v2/config.py
- 수정: config/model_v2.yaml
- 수정: tests/model_v2/test_config.py

**인터페이스:**
- 입력: load_live_priors(path: str | Path, config: ModelConfig) -> FittedLivePriors
- 출력: posterior_count(family, target, observed_total, opportunities) -> float, provenance() -> dict[str, str], ModelConfig.live
- 테스트 출력: fitted_artifact, write_artifact, repository_config, final_lineup, hitter_profiles, visual_players, batting_cycle, strongly_rising_cycle, starter_profile, starter_prior_means, starter, priors, fitted_priors, live_config, bullpen_profile, game, bundle, config, v1_pick, v2_projection, full_product_projection, opposite_side_and_handicap_projection, temporary_manifest, slate_args, game_hashes, baseball_projection, market_evaluation, run_cli, run_replay_fixture. 이후 테스트는 이 이름과 반환 계약을 변경하지 않는다.

- [ ] **1단계: fitted artifact가 실제 prior로 사용되는 실패 테스트 작성**

~~~python
class LivePriorTest(unittest.TestCase):
    def test_loads_frozen_prior_strength_and_posterior_count(self):
        artifact = fitted_artifact(empirical_bayes_k=40.0, starter_outs=15.0)
        path = write_artifact(artifact)
        priors = load_live_priors(path, repository_config())

        self.assertEqual(priors.response_prior_strength, 40.0)
        self.assertAlmostEqual(
            priors.posterior_count("starter-appearance", "outs", 36.0, 2),
            (36.0 + 40.0 * 15.0) / 42.0,
        )
        self.assertEqual(
            priors.provenance()["parameter_hash"], artifact["parameter_hash"]
        )

    def test_rejects_config_prior_that_differs_from_fitted_artifact(self):
        artifact = fitted_artifact(empirical_bayes_k=30.0, starter_outs=15.0)
        with self.assertRaises(LivePriorError):
            load_live_priors(write_artifact(artifact), repository_config())
~~~

설정 테스트에는 다음 값도 추가한다.

~~~python
self.assertEqual(config.live.minimum_hitter_profiles, 7)
self.assertEqual(config.live.cycle_minimum_plate_appearances, 20)
self.assertEqual(config.live.cycle_prior_plate_appearances, 120.0)
self.assertEqual(config.live.bullpen_bridge_innings, 1.0)
self.assertEqual(config.live.bullpen_late_innings, 1.8)
~~~

- [ ] **2단계: 새 모듈과 설정이 없어 실패하는지 확인**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_live_priors tests.model_v2.test_config -v
~~~

예상: live_priors import 또는 ModelConfig.live 부재로 FAIL.

- [ ] **3단계: 엄격한 라이브 설정 추가**

~~~python
class LiveConfig(StrictModel):
    minimum_hitter_profiles: int = Field(ge=1, le=9)
    cycle_minimum_plate_appearances: int = Field(gt=0)
    cycle_prior_plate_appearances: float = Field(gt=0)
    cycle_max_traffic_adjustment: float = Field(ge=0, le=0.2)
    cycle_max_damage_adjustment: float = Field(ge=0, le=0.2)
    bullpen_bridge_innings: float = Field(gt=0, le=3)
    bullpen_late_innings: float = Field(gt=0, le=5)
    bullpen_quality_run_weight: float = Field(ge=0, le=1)
    context_base_confidence: float = Field(ge=0, le=1)
~~~

~~~yaml
live:
  minimum_hitter_profiles: 7
  cycle_minimum_plate_appearances: 20
  cycle_prior_plate_appearances: 120.0
  cycle_max_traffic_adjustment: 0.035
  cycle_max_damage_adjustment: 0.055
  bullpen_bridge_innings: 1.0
  bullpen_late_innings: 1.8
  bullpen_quality_run_weight: 0.35
  context_base_confidence: 0.92
~~~

- [ ] **4단계: prior 어댑터 최소 구현**

~~~python
class LivePriorError(ValueError):
    pass

@dataclass(frozen=True)
class FittedLivePriors:
    model_version: str
    feature_schema_hash: str
    parameter_hash: str
    fitted_artifact_hash: str
    response_prior_strength: float
    label_means: dict[str, dict[str, float]]

    def posterior_count(
        self,
        family: str,
        target: str,
        observed_total: float,
        opportunities: int,
    ) -> float:
        if opportunities < 0 or observed_total < 0:
            raise LivePriorError(
                "observed totals and opportunities must be nonnegative"
            )
        prior = self.label_means[family][target]
        strength = self.response_prior_strength
        return (observed_total + strength * prior) / (
            opportunities + strength
        )

    def provenance(self) -> dict[str, str]:
        return {
            "model_version": self.model_version,
            "feature_schema_hash": self.feature_schema_hash,
            "parameter_hash": self.parameter_hash,
            "fitted_artifact_hash": self.fitted_artifact_hash,
        }
~~~

load_live_priors는 parameters.selected_prior_strengths.empirical_bayes_k, 네 estimator의 label_means, 필수 hash를 검증한다. 설정의 sample_prior.initial_response_strength와 artifact prior strength가 다르면 거부한다.

tests/model_v2/live_test_support.py의 모든 builder는 호출마다 새 dict를 반환한다. final_lineup은 1번부터 9번까지 slot/player_id/name/team_id를, hitter_profiles(count)는 요청한 수만큼 offense rate 전체를, visual_players는 실제 pitch/velocity opportunity 수를 포함한다. slate_args는 TemporaryDirectory 아래의 완전한 manifest·source·output 경로를 만들고 실제 source bytes로 sha256 hash를 계산한다. URL 세션, 쿠키, 브라우저 프로필은 fixture에 넣지 않는다.

- [ ] **5단계: 집중 테스트 통과 확인**

2단계 명령을 다시 실행한다.

예상: PASS.

- [ ] **6단계: prior 어댑터 커밋**

~~~bash
git add analysis_tools/model_v2/live_priors.py analysis_tools/model_v2/config.py \
  config/model_v2.yaml tests/model_v2/test_live_priors.py \
  tests/model_v2/test_config.py tests/model_v2/live_test_support.py
git commit -m "feat: add fitted priors for live V2 inputs"
~~~

---

### 작업 3: 라이브 소스 매니페스트와 hash 검증

**파일:**
- 생성: analysis_tools/model_v2/live_sources.py
- 생성: tests/model_v2/test_live_sources.py

**인터페이스:**
- 입력: load_live_source_manifest(path, repository_root) -> LiveSourceBundle
- 출력: reference(source_id) -> LiveSourceReference, payload(source_id) -> dict

- [ ] **1단계: 유효 소스, 변조, 경로 이탈 테스트 작성**

~~~python
class LiveSourceManifestTest(unittest.TestCase):
    def test_loads_hashed_repo_relative_json_sources(self):
        with temporary_manifest() as fixture:
            bundle = load_live_source_manifest(
                fixture.manifest, fixture.root
            )
        self.assertEqual(bundle.phase, "FINAL")
        self.assertEqual(
            bundle.payload("final")["schema_version"],
            "kbo-pregame-snapshot.v1",
        )

    def test_rejects_content_hash_mismatch(self):
        with temporary_manifest() as fixture:
            fixture.source.write_text('{"changed":true}', encoding="utf-8")
            with self.assertRaisesRegex(LiveSourceError, "hash mismatch"):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_path_outside_repository_root(self):
        with temporary_manifest(source_path="../outside.json") as fixture:
            with self.assertRaisesRegex(
                LiveSourceError, "outside repository root"
            ):
                load_live_source_manifest(fixture.manifest, fixture.root)
~~~

- [ ] **2단계: 모듈 부재로 실패하는지 확인**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_live_sources -v
~~~

예상: import FAIL.

- [ ] **3단계: strict manifest 모델과 로더 구현**

~~~python
class LiveSourceReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    source_id: str
    kind: str
    path: str
    sha256: str
    captured_at: datetime
    game_id: str | None = None

class FittedArtifactContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    feature_schema_hash: str
    parameter_hash: str
    fitted_artifact_hash: str

class LiveSourceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal["live-source-manifest.v1"]
    game_date: date
    generated_at: datetime
    phase: Literal["FINAL"]
    final_snapshot_source_id: str
    fitted_contract: FittedArtifactContract
    sources: tuple[LiveSourceReference, ...]

@dataclass(frozen=True)
class LiveSourceBundle:
    manifest: LiveSourceManifest
    repository_root: Path
    references: dict[str, LiveSourceReference]
    payloads: dict[str, dict[str, Any]]

    @property
    def phase(self) -> str:
        return self.manifest.phase

    def reference(self, source_id: str) -> LiveSourceReference:
        return self.references[source_id]

    def payload(self, source_id: str) -> dict[str, Any]:
        return json.loads(
            json.dumps(self.payloads[source_id], ensure_ascii=False)
        )
~~~

로더는 중복 source_id, 절대경로, repository root 이탈, object가 아닌 JSON, hash 형식·내용 불일치를 거부한다. final snapshot 참조와 kind를 확인하며 모든 시각은 timezone-aware KST여야 한다. fitted_contract의 세 hash도 sha256 형식으로 검증한다.

- [ ] **4단계: 소스 테스트 통과 확인**

2단계 명령을 다시 실행한다.

예상: PASS.

- [ ] **5단계: 소스 경계 커밋**

~~~bash
git add analysis_tools/model_v2/live_sources.py \
  tests/model_v2/test_live_sources.py
git commit -m "feat: validate live V2 source manifests"
~~~

---

### 작업 4: 선발·타선·대응·타격 사이클 컴파일

**파일:**
- 생성: analysis_tools/model_v2/live_input.py
- 생성: tests/model_v2/test_live_input.py
- 수정: analysis_tools/model_v2/starter.py
- 수정: tests/model_v2/test_starter.py

**인터페이스:**
- project_live_starter(profile, prior_means, prior_strength, opponent) -> StarterProjection
- compile_offense(lineup, hitter_profiles, visual_players, batting_cycle, priors, live_config) -> CompiledComponent
- CompiledComponent는 simulation, detail, quality_flags, confidence를 제공한다.

- [ ] **1단계: 선발 posterior와 대응 소유권 테스트 작성**

~~~python
def test_live_starter_uses_fitted_count_priors(self):
    projection = project_live_starter(
        starter_profile(),
        prior_means=starter_prior_means(),
        prior_strength=40.0,
        opponent={"traffic_rate": 0.34, "damage_rate": 0.39},
    )
    self.assertAlmostEqual(
        projection.expected_outs, (36 + 40 * 15) / 42
    )
    self.assertLessEqual(
        projection.exit_before_4,
        projection.exit_before_6,
    )

def test_matchup_response_is_owned_once_by_offense(self):
    result = compile_offense(
        final_lineup(),
        hitter_profiles(),
        visual_players(high_response=True),
        batting_cycle(),
        fitted_priors(),
        live_config(),
    )
    self.assertGreater(
        result.simulation["damage_mean"],
        result.detail["baseline_damage_mean"],
    )
    self.assertEqual(result.detail["response_owner"], "offense")
    self.assertNotIn(
        "pitch_response_adjustment",
        result.detail["starter_opponent_baseline"],
    )
~~~

- [ ] **2단계: 확보율과 중첩 사이클 테스트 작성**

~~~python
def test_seven_profiles_pass_with_neutral_missing_rows_but_six_block(self):
    seven = compile_offense(
        final_lineup(), hitter_profiles(count=7), {}, batting_cycle(),
        fitted_priors(), live_config(),
    )
    self.assertIn("partial_hitter_profiles:7/9", seven.quality_flags)
    with self.assertRaisesRegex(LiveInputError, "hitter profile coverage"):
        compile_offense(
            final_lineup(), hitter_profiles(count=6), {}, batting_cycle(),
            fitted_priors(), live_config(),
        )

def test_cycle_uses_one_residual_not_sum_of_nested_windows(self):
    result = compile_offense(
        final_lineup(), hitter_profiles(), {}, strongly_rising_cycle(),
        fitted_priors(), live_config(),
    )
    self.assertLessEqual(
        abs(result.detail["cycle"]["traffic_adjustment"]), 0.035
    )
    self.assertLessEqual(
        abs(result.detail["cycle"]["damage_adjustment"]), 0.055
    )
    self.assertEqual(
        result.detail["cycle"]["method"], "single_ewma_residual"
    )
~~~

- [ ] **3단계: 새 API가 없어 실패하는지 확인**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_live_input tests.model_v2.test_starter -v
~~~

예상: compile_offense와 project_live_starter 부재로 FAIL.

- [ ] **4단계: 기존 StarterProjection을 반환하는 라이브 선발 함수 구현**

count target은 다음 경험 베이즈 식을 사용한다.

~~~python
def posterior(target: str, observed_total: float) -> float:
    prior = float(prior_means[target])
    return (observed_total + prior_strength * prior) / (
        profile["appearances"] + prior_strength
    )

expected_hits = posterior("hits", profile["hits"])
expected_walks_hbp = posterior(
    "walks_hbp", profile["walks_hbp"]
)
expected_bf = posterior("batters_faced", profile["batters_faced"])
expected_runs = posterior("runs", profile["runs"])
traffic_mean = (
    expected_hits + expected_walks_hbp
) / max(expected_bf, 1.0)
damage_mean = expected_runs / max(
    expected_hits + expected_walks_hbp, 1.0
)
~~~

exit 확률도 관측 횟수와 fitted 평균을 같은 방식으로 축소하고 _monotonic을 적용한다. collapse path는 기존 _collapse_paths를 호출한다.

- [ ] **5단계: 공격 컴파일러 최소 구현**

~~~python
class LiveInputError(ValueError):
    pass

@dataclass(frozen=True)
class CompiledComponent:
    simulation: dict[str, Any]
    detail: dict[str, Any]
    quality_flags: tuple[str, ...]
    confidence: float
~~~

최대 2명의 profile 누락은 league default로 중립 처리한다. Visual 집계값은 실제 기회 수 배열로 변환해 기존 project_lineup에 전달한다.

~~~python
row["pitch_responses"] = [{
    "pitch_type": "opposing_starter_mix",
    "avg": visual["pitch_avg"],
    "opportunities": visual["pitch_response_sample_sum"],
}]
row["velocity_responses"] = [{
    "velocity_band": "opposing_starter_velocity",
    "avg": visual["velocity_avg"],
    "opportunities": visual["velocity_response_sample_sum"],
}]
~~~

타격 사이클은 build_recency_features를 사용한다. 3일 20 PA 미만은 설명 전용이다. 상대 투구 손 split과 통합 residual은 split season PA 신뢰도로 한 번 혼합하고 설정 상한을 적용한다.

~~~python
simulation = {
    "traffic_mean": bounded(
        full["traffic_rate"] + cycle_traffic
    ),
    "damage_mean": bounded(
        full["damage_rate"] + cycle_damage
    ),
    "first_five_runs": max(
        0.0, full["expected_runs"] * 5.0 / 9.0
    ),
    "uncertainty": max(
        0.0, 1.0 - projection["confidence"]
    ),
}
~~~

detail에는 모델 가중치와 분리된 보고용 대응 집계를 저장한다.

~~~python
detail["response_summary"] = {
    "full_lineup": {
        "pitch_avg": expected_pa_weighted_pitch_avg,
        "velocity_avg": expected_pa_weighted_velocity_avg,
    },
    "top_six": {
        "pitch_avg": top_six_expected_pa_weighted_pitch_avg,
        "velocity_avg": top_six_expected_pa_weighted_velocity_avg,
    },
    "good_hitters": good_hitters_sorted_by_adjusted_response,
}
~~~

good_hitters는 matchup_response.adjusted가 fitted team response prior보다 높은 실제 확보 선수만 포함한다. 선수별 pitch AVG, velocity AVG, 두 opportunity 수, confidence를 함께 저장하며 추가 모델 가점으로 사용하지 않는다.

- [ ] **6단계: 선발·공격 테스트 통과 확인**

3단계 명령을 다시 실행한다.

예상: PASS.

- [ ] **7단계: 선발·공격 컴파일 커밋**

~~~bash
git add analysis_tools/model_v2/live_input.py \
  analysis_tools/model_v2/starter.py \
  tests/model_v2/test_live_input.py tests/model_v2/test_starter.py
git commit -m "feat: compile live starter and lineup inputs"
~~~

---

### 작업 5: 불펜·경기 환경·경기 전체 입력 컴파일

**파일:**
- 수정: analysis_tools/model_v2/live_input.py
- 수정: tests/model_v2/test_live_input.py

**인터페이스:**
- compile_bullpen(team_profile, starter_projection, priors, live_config) -> CompiledComponent
- compile_context(raw_context, first_pitch, live_config) -> CompiledComponent
- compile_live_game(game, bundle, priors, config, mode) -> CompiledLiveGame

- [ ] **1단계: 티어와 비핵심 불펜 가중치 테스트 작성**

~~~python
def test_core_unavailability_costs_more_than_noncore_workload(self):
    baseline = compile_bullpen(
        bullpen_profile(), starter(), priors(), live_config()
    )
    core_tired = compile_bullpen(
        bullpen_profile(core_consecutive=True),
        starter(), priors(), live_config(),
    )
    noncore_tired = compile_bullpen(
        bullpen_profile(noncore_consecutive=True),
        starter(), priors(), live_config(),
    )
    self.assertGreater(
        core_tired.simulation["late_runs"],
        noncore_tired.simulation["late_runs"],
    )
    self.assertGreater(
        noncore_tired.simulation["late_runs"],
        baseline.simulation["late_runs"],
    )

def test_bad_last_outing_does_not_demote_core_role_tier(self):
    result = compile_bullpen(
        bullpen_profile(core_last_game_runs=4),
        starter(), priors(), live_config(),
    )
    self.assertEqual(
        result.detail["relievers"]["core-a"]["tier"], "A"
    )
~~~

- [ ] **2단계: 중립 환경과 시각 인과성 테스트 작성**

~~~python
def test_missing_context_is_neutral_with_uncertainty(self):
    result = compile_context(
        None, first_pitch=FIRST_PITCH, live_config=live_config()
    )
    self.assertEqual(result.simulation["traffic_multiplier"], 1.0)
    self.assertEqual(result.simulation["damage_multiplier"], 1.0)
    self.assertIn("missing_context", result.quality_flags)

def test_replay_is_ineligible_but_does_not_backdate(self):
    replay = compile_live_game(
        game(), bundle(), priors(), config(), "replay"
    )
    self.assertFalse(replay.prospective_eligible)
    self.assertIn(
        "retrospective_replay", replay.quality["flags"]
    )
~~~

신원·타순·전향적 시각 hard blocker도 같은 RED 단계에서 고정한다.

~~~python
def test_duplicate_slots_and_unresolved_player_ids_are_blocked(self):
    with self.assertRaisesRegex(LiveInputError, "lineup slots"):
        compile_live_game(
            game(duplicate_home_slot=True), bundle(), priors(), config(),
            "prospective",
        )
    with self.assertRaisesRegex(LiveInputError, "unresolved player identity"):
        compile_live_game(
            game(unknown_hitter=True), bundle(), priors(), config(),
            "prospective",
        )

def test_prospective_rejects_source_at_or_after_first_pitch(self):
    with self.assertRaisesRegex(LiveInputError, "before first pitch"):
        compile_live_game(
            game(source_captured_at=FIRST_PITCH), bundle(), priors(), config(),
            "prospective",
        )
~~~

- [ ] **3단계: 새 함수가 없어 실패하는지 확인**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_live_input -v
~~~

예상: 새 함수 또는 결과 필드 부재로 FAIL.

- [ ] **4단계: 불펜 run 변환 구현**

기존 fit_bullpen_model과 project_bullpen을 사용한다.

~~~python
labels = priors.label_means["bullpen-segment"]
league_runs_per_inning = labels["runs"] / max(
    labels["innings"], 1e-9
)
bridge_factor = (
    1.0
    + projection.team_penalty
    - (projection.bridge_quality - 0.5)
    * live_config.bullpen_quality_run_weight
)
late_factor = (
    1.0
    + projection.team_penalty
    - (projection.late_quality - 0.5)
    * live_config.bullpen_quality_run_weight
)
simulation = {
    "bridge_runs": max(
        0.0,
        league_runs_per_inning
        * live_config.bullpen_bridge_innings
        * bridge_factor,
    ),
    "late_runs": max(
        0.0,
        league_runs_per_inning
        * live_config.bullpen_late_innings
        * late_factor,
    ),
    "uncertainty": projection.uncertainty,
    "entry_band": entry_band_from_outs(
        starter_projection.expected_outs
    ),
}
~~~

- [ ] **5단계: 경기 환경과 baseball_input 구현**

compile_context는 project_game_context를 호출한다. xbh_multiplier, hr_multiplier, runner_conversion_multiplier의 평균을 damage_multiplier로 전달한다.

~~~python
baseball_input = {
    "home_team": home_team_id,
    "away_team": away_team_id,
    "home_starter": compiled_home_starter,
    "away_starter": compiled_away_starter,
    "home_offense": compiled_home_offense,
    "away_offense": compiled_away_offense,
    "bullpen": {
        "home": compiled_home_bullpen,
        "away": compiled_away_bullpen,
    },
    "context": compiled_context,
}
~~~

시장 payload는 thresholds에만 두고 baseball_input과 component detail에 넣지 않는다. CompiledLiveGame은 fitted provenance, source hash, 데이터 품질, 구종·구속 대응 상세를 따로 저장한다.

라인업은 정확히 1번부터 9번까지 중복 없이 존재해야 한다. `player_id`가 없는 현재형 스냅샷은 baseball-evidence의 `(team_id, normalized_name)` 인덱스로 한 명만 찾을 수 있을 때만 안정 ID를 부여하며 0명 또는 2명 이상이면 차단한다. 선발도 같은 규칙을 사용한다. prospective에서는 final snapshot의 generated_at과 참조한 모든 source의 captured_at이 scheduled_first_pitch보다 빨라야 한다.

- [ ] **6단계: 전체 입력 테스트 통과 확인**

3단계 명령을 다시 실행한다.

예상: PASS.

- [ ] **7단계: 전체 입력 커밋**

~~~bash
git add analysis_tools/model_v2/live_input.py \
  tests/model_v2/test_live_input.py
git commit -m "feat: compile bullpen context and live game inputs"
~~~

---

### 작업 6: V1·V2 비교와 표시 선택지 확률

**파일:**
- 생성: analysis_tools/model_v2/comparison.py
- 생성: tests/model_v2/test_comparison.py

**인터페이스:**
- compare_v1_v2(v1: Mapping | None, v2: Mapping) -> dict
- 출력: authority, expected_scores, products, agreements, v1_final_priority, v2_diagnostic_priority

- [ ] **1단계: 47.1% 방향 혼동을 막는 실패 테스트 작성**

~~~python
def test_side_probability_is_for_the_displayed_selection(self):
    compared = compare_v1_v2(
        None,
        v2_projection(home=0.471, away=0.451, tie=0.078),
    )
    side = compared["products"]["full_game_side"]
    self.assertEqual(side["selection"], "HOME 승")
    self.assertAlmostEqual(
        side["selection_probability"],
        0.471 / (0.471 + 0.451),
    )
    self.assertEqual(
        side["probability_basis"],
        "무승부 제외 표시 선택지 적중확률",
    )

def test_v1_keeps_final_priority_when_v2_disagrees(self):
    compared = compare_v1_v2(
        v1_pick(side="AWAY"),
        v2_projection(home=0.60, away=0.30, tie=0.10),
    )
    self.assertEqual(compared["authority"]["production"], "V1")
    self.assertEqual(
        compared["v1_final_priority"][0]["selection"],
        "AWAY 승",
    )
    self.assertEqual(
        compared["agreements"]["full_game_side"],
        "disagree",
    )
~~~

- [ ] **2단계: totals, 핸디, 5이닝 선택지 테스트 작성**

~~~python
def test_products_name_selected_outcome_and_probability(self):
    compared = compare_v1_v2(
        None, full_product_projection()
    )
    self.assertEqual(
        compared["products"]["full_game_total"]["selection"],
        "8.5 언더",
    )
    self.assertEqual(
        compared["products"]["full_game_handicap"]["selection"],
        "HOME -1.5",
    )
    self.assertIn(
        "5이닝",
        compared["products"]["first_five_side"]["selection"],
    )
~~~

같은 경기의 반대 팀 승패·핸디가 통합 진단 우선순위에 함께 들어가지 않는지도 고정한다.

~~~python
def test_diagnostic_priority_keeps_one_opposite_side_exposure(self):
    compared = compare_v1_v2(
        None, opposite_side_and_handicap_projection()
    )
    side_rows = [
        row for row in compared["v2_diagnostic_priority"]
        if row["kind"] in {"side", "handicap"}
    ]
    self.assertEqual(len(side_rows), 1)
    self.assertIn(
        "opposite_side_conflict",
        compared["products"]["full_game_handicap"]["limitations"],
    )
~~~

- [ ] **3단계: 비교 모듈 부재로 실패하는지 확인**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_comparison -v
~~~

예상: import FAIL.

- [ ] **4단계: 상품별 선택과 권한 분리 구현**

~~~python
conditional_home = raw_home / max(
    raw_home + raw_away, 1e-12
)
conditional_away = raw_away / max(
    raw_home + raw_away, 1e-12
)
selected_team, probability = max(
    (
        (home_team, conditional_home),
        (away_team, conditional_away),
    ),
    key=lambda row: row[1],
)
~~~

- 승패와 5이닝 승패는 무승부 제외 확률을 쓰고 raw home/away/tie도 남긴다.
- 언더오버는 under/over 중 높은 값을 선택하고 push는 별도 표시한다.
- +/-1.5 cover가 0.5 미만이면 상대 팀과 반대 line을 표시한다.
- market_evaluation.priority_blocks는 진단 사유로 남긴다.
- v1_final_priority는 V1 categorical 결과에서만 만들고 V2로 대체하지 않는다.
- 상품별 방향은 agree/disagree/unavailable로 기록한다.
- v2_diagnostic_priority는 totals와 side 계열을 함께 허용한다. 같은 경기에서 반대 팀을 선택한 side·handicap은 selection_probability가 낮은 항목을 제외하고 해당 상품에 opposite_side_conflict를 남긴다. 같은 팀 승리와 같은 팀 -1.5는 함께 유지할 수 있다.

- [ ] **5단계: 비교 테스트 통과 확인**

3단계 명령을 다시 실행한다.

예상: PASS.

- [ ] **6단계: 비교 계층 커밋**

~~~bash
git add analysis_tools/model_v2/comparison.py \
  tests/model_v2/test_comparison.py
git commit -m "feat: compare V1 and V2 displayed selections"
~~~

---

### 작업 7: 전 경기 실행, 오류 격리, SHADOW 모드

**파일:**
- 생성: analysis_tools/model_v2/live_pipeline.py
- 생성: tests/model_v2/test_live_pipeline.py

**인터페이스:**
- project_live_slate(manifest_path, fitted_path, config_path, repository_root, mode, output_root, report_root, v1_root=None, shadow_start_path=None) -> dict
- 출력: projected, blocked, market_partial, 경기별 artifact 경로, SHADOW 상태

- [ ] **1단계: 오류 격리와 결정론 테스트 작성**

~~~python
def test_one_blocked_game_does_not_discard_other_games(self):
    result = project_live_slate(
        **slate_args(one_invalid_game=True)
    )
    self.assertEqual(
        result["counts"],
        {"projected": 1, "blocked": 1, "market_partial": 0},
    )
    self.assertEqual(
        result["games"]["bad-game"]["status"], "blocked"
    )
    self.assertTrue(
        Path(
            result["games"]["good-game"]["artifact_path"]
        ).is_file()
    )

def test_same_inputs_reproduce_baseball_and_draw_hashes(self):
    first = project_live_slate(
        **slate_args(output_suffix="one")
    )
    second = project_live_slate(
        **slate_args(output_suffix="two")
    )
    self.assertEqual(game_hashes(first), game_hashes(second))

def test_fitted_contract_mismatch_blocks_before_projection(self):
    args = slate_args(
        fitted_parameter_hash="sha256:" + "f" * 64
    )
    with self.assertRaisesRegex(
        LivePriorError, "fitted contract mismatch"
    ):
        project_live_slate(**args)
~~~

- [ ] **2단계: odds 격리와 replay 차단 테스트 작성**

~~~python
def test_market_change_does_not_change_baseball_projection(self):
    base = project_live_slate(
        **slate_args(total=8.5, odds=1.70)
    )
    changed = project_live_slate(
        **slate_args(total=10.5, odds=9.99)
    )
    self.assertEqual(
        baseball_projection(base),
        baseball_projection(changed),
    )
    self.assertNotEqual(
        market_evaluation(base),
        market_evaluation(changed),
    )

def test_replay_never_writes_shadow_enrollment(self):
    args = slate_args(
        mode="replay", with_shadow_start=True
    )
    result = project_live_slate(**args)
    ledger = Path(args["shadow_start_path"]).parent / \
        "enrollment.jsonl"
    self.assertFalse(ledger.exists())
    self.assertEqual(
        result["shadow"]["reason"], "retrospective_replay"
    )

def test_missing_market_keeps_baseball_projection_and_counts_partial(self):
    result = project_live_slate(
        **slate_args(with_thresholds=False)
    )
    self.assertEqual(result["counts"]["projected"], 1)
    self.assertEqual(result["counts"]["market_partial"], 1)
    self.assertEqual(
        result["games"]["good-game"]["market_status"],
        "unavailable",
    )
~~~

- [ ] **3단계: pipeline 부재로 실패하는지 확인**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_live_pipeline -v
~~~

예상: import FAIL.

- [ ] **4단계: 경기별 project와 불변 저장 구현**

먼저 priors.provenance()의 feature_schema_hash, parameter_hash, fitted_artifact_hash를 manifest.fitted_contract와 비교한다. 하나라도 다르면 개별 경기 문제가 아니므로 시뮬레이션 전에 전 경기 실행을 중단한다.

~~~python
compiled = compile_live_game(
    game, bundle, priors, config, mode
)
projection = run_projection(
    compiled.pregame,
    fitted_model=fitted_payload,
    thresholds=compiled.thresholds,
    priority_policy=config.market.side_priority.model_dump(),
    priority_context=compiled.priority_context,
)
comparison = compare_v1_v2(
    v1_payload, projection.to_dict()
)
~~~

LiveSourceError, LiveInputError, IdentityError, MarketThresholdError만 경기 단위 blocked로 바꾼다. TypeError, KeyError, AssertionError는 숨기지 않는다. 같은 경로에 같은 canonical bytes가 있으면 성공하고 다른 bytes면 FileExistsError로 기존 파일을 보호한다.

- [ ] **5단계: prospective V2 artifact와 SHADOW 연결 구현**

prospective이며 shadow-start와 V1 입력이 있을 때만 다음을 수행한다.

1. capture_v1_artifact로 V1을 캡처한다.
2. V2를 v2-shadow-artifact.v1로 감싸 epoch pin과 artifact store를 기록한다.
3. artifact_hash를 계산한다.
4. enroll_shadow_game으로 shadow root/enrollment.jsonl에 append한다.

replay는 다음 상태만 반환한다.

~~~python
{
    "eligible": False,
    "enrolled": False,
    "reason": "retrospective_replay",
}
~~~

- [ ] **6단계: pipeline 테스트 통과 확인**

3단계 명령을 다시 실행한다.

예상: PASS.

- [ ] **7단계: pipeline 커밋**

~~~bash
git add analysis_tools/model_v2/live_pipeline.py \
  tests/model_v2/test_live_pipeline.py
git commit -m "feat: orchestrate live V2 slate projections"
~~~

---

### 작업 8: CLI와 한글 경기·전 경기 보고서

**파일:**
- 생성: analysis_tools/model_v2/live_report.py
- 생성: tests/model_v2/test_live_pipeline_cli.py
- 수정: analysis_tools/model_v2/cli.py
- 수정: tools/model_v2.py
- 수정: tests/model_v2/test_end_to_end.py
- 수정: docs/model-v2.md

**인터페이스:**
- render_live_game_report(game_artifact) -> str
- render_live_slate_report(slate_artifact) -> str
- CLI project-slate와 JSON stdout 요약

- [ ] **1단계: CLI와 필수 한글 표 테스트 작성**

~~~python
def test_project_slate_cli_writes_korean_reports(self):
    code, summary = run_cli(
        "project-slate",
        "--manifest", str(MANIFEST),
        "--fitted", str(FITTED),
        "--config", str(CONFIG),
        "--repository-root", str(FIXTURE_ROOT),
        "--mode", "replay",
        "--output-root", str(output_root),
        "--report-root", str(report_root),
    )
    self.assertEqual(code, 0)
    self.assertEqual(summary["mode"], "replay")
    report = Path(
        summary["report_path"]
    ).read_text(encoding="utf-8")
    for heading in (
        "구종·구속 대응",
        "경기별 리뷰",
        "V1·V2 비교",
        "상품별 독립 분석",
        "최종 V1 우선순위",
        "V2 진단 우선순위",
    ):
        self.assertIn(heading, report)
~~~

- [ ] **2단계: 명령 부재로 실패하는지 확인**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_live_pipeline_cli \
  tests.model_v2.test_end_to_end -v
~~~

예상: parser에 project-slate가 없어 FAIL.

- [ ] **3단계: parser와 handler 구현**

~~~python
slate = commands.add_parser(
    "project-slate",
    help="compile and project a frozen final KBO slate",
)
slate.add_argument("--manifest", type=Path, required=True)
slate.add_argument("--fitted", type=Path, required=True)
slate.add_argument("--config", type=Path, required=True)
slate.add_argument(
    "--repository-root", type=Path, default=Path.cwd()
)
slate.add_argument("--v1-root", type=Path)
slate.add_argument("--shadow-start", type=Path)
slate.add_argument(
    "--mode",
    choices=("prospective", "replay"),
    required=True,
)
slate.add_argument("--output-root", type=Path, required=True)
slate.add_argument("--report-root", type=Path, required=True)
~~~

main에서 _project_slate로 분기하고 LiveSourceError와 LiveInputError를 기존 exit code에 매핑한다. tools/model_v2.py::COMMANDS와 E2E required set에도 project-slate를 추가한다.

- [ ] **4단계: 한글 renderer 구현**

경기 표 열:

~~~text
경기 | 상대 선발(투구 손·주요 구종) | 전체 구종/구속 AVG | 1-6번 구종/구속 AVG | 대응 좋은 타자 | 데이터 품질
~~~

상품별 표 열:

~~~text
상품 | V1 운영 판단 | V2 표시 선택지 | V2 선택지 적중확률 | 일치 여부 | 제한 사유
~~~

selection_probability만 주확률로 표시하고 raw home/away/tie는 보조 항목에 둔다. V1과 V2 우선순위는 별도 표로 렌더링한다.

- [ ] **5단계: CLI·보고서 테스트 통과 확인**

2단계 명령을 다시 실행한다.

예상: PASS.

- [ ] **6단계: CLI·보고서 커밋**

~~~bash
git add analysis_tools/model_v2/live_report.py \
  analysis_tools/model_v2/cli.py tools/model_v2.py \
  tests/model_v2/test_live_pipeline_cli.py \
  tests/model_v2/test_end_to_end.py docs/model-v2.md
git commit -m "feat: expose live V2 slate workflow"
~~~

---

### 작업 9: 2026-07-19 replay fixture와 전체 검증

**파일:**
- 생성: tests/fixtures/model_v2/live_slate/manifest.json
- 생성: tests/fixtures/model_v2/live_slate/final-snapshot.json
- 생성: tests/fixtures/model_v2/live_slate/baseball-evidence.json
- 생성: tests/fixtures/model_v2/live_slate/visual-response.json
- 생성: tests/fixtures/model_v2/live_slate/thresholds.json
- 생성: tests/fixtures/model_v2/live_slate/fitted.json
- 생성: tests/fixtures/model_v2/live_slate/v1/*.json
- 수정: tests/model_v2/test_live_pipeline_cli.py
- 수정: docs/model-v2.md

**인터페이스:**
- 입력 game ID: 20260719-KIA-SSG, 20260719-KT-LG, 20260719-LT-SS, 20260719-OB-NC, 20260719-WO-HH
- 출력: 다섯 경기 replay artifact, 전 경기 보고서, prospective_eligible false, SHADOW 원장 미생성

- [ ] **1단계: 5경기 replay 완료 조건 테스트 작성**

~~~python
def test_20260719_five_game_replay_is_not_prospective(self):
    code, summary = run_replay_fixture()
    self.assertEqual(code, 0)
    self.assertEqual(summary["counts"]["projected"], 5)
    self.assertEqual(summary["counts"]["blocked"], 0)
    slate = json.loads(
        Path(summary["slate_path"]).read_text(encoding="utf-8")
    )
    self.assertEqual(
        set(slate["games"]),
        {
            "20260719-KIA-SSG",
            "20260719-KT-LG",
            "20260719-LT-SS",
            "20260719-OB-NC",
            "20260719-WO-HH",
        },
    )
    self.assertTrue(
        all(
            not row["prospective_eligible"]
            for row in slate["games"].values()
        )
    )
~~~

- [ ] **2단계: fixture 부재로 실패하는지 확인**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_live_pipeline_cli.LivePipelineCliTest.test_20260719_five_game_replay_is_not_prospective -v
~~~

예상: fixture 파일 부재로 FAIL.

- [ ] **3단계: 비밀정보 없는 fixture 작성**

다음 동결 자료에서 라인업, 선발, 시장 기준점, 구종·구속 대응 집계만 가져온다.

~~~text
data/pregame/2026-07-19/final-snapshot.json
data/pregame/2026-07-19/derived/confirmed-visual-response.json
~~~

baseball-evidence.json에는 테스트에 필요한 누적 count/rate와 불펜 역할·사용량만 넣고 URL 세션, 쿠키, 브라우저 프로필, 인증 응답은 넣지 않는다. 선수는 fixture 전용 안정 ID를 명시한다. 모든 source hash는 최종 fixture bytes에서 다시 계산한다.

- [ ] **4단계: replay fixture 통과 확인**

2단계 명령을 다시 실행한다.

예상: 5 projected, 0 blocked, SHADOW 원장 없음.

- [ ] **5단계: 집중 테스트 전체 실행**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  tests.model_v2.test_live_priors \
  tests.model_v2.test_live_sources \
  tests.model_v2.test_live_input \
  tests.model_v2.test_comparison \
  tests.model_v2.test_live_pipeline \
  tests.model_v2.test_live_pipeline_cli \
  tests.model_v2.test_config \
  tests.model_v2.test_market \
  tests.model_v2.test_starter \
  tests.model_v2.test_end_to_end -v
~~~

예상: 모두 PASS.

- [ ] **6단계: 전체 저장소 테스트 실행**

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python -m unittest \
  discover -s tests -p 'test_*.py' -v
~~~

예상: 모두 PASS. 새 코드 회귀는 완료 전에 수정한다.

- [ ] **7단계: 정적·Git 검증**

~~~bash
git diff --check
git status --short
git log --oneline --decorate -10
~~~

예상: whitespace 오류 없음. 의도한 파일과 작업별 커밋만 존재함.

- [ ] **8단계: 실제 7월 19일 동결 자료 replay 실행**

실제 자료를 가리키는 임시 manifest를 /private/tmp에 만들고 replay로 실행한다. 필수 profile이 없으면 값을 추측하지 않고 정확한 필드와 source ID를 blocked reason으로 보고한다.

~~~bash
/Users/minhyeok/workspaces/analytical_app/.venv/bin/python \
  tools/model_v2.py project-slate \
  --manifest /private/tmp/2026-07-19-live-source-manifest.json \
  --fitted /Users/minhyeok/workspaces/analytical_app/data/fitted/v2-initial.json \
  --config config/model_v2.yaml \
  --repository-root /Users/minhyeok/workspaces/analytical_app \
  --mode replay \
  --output-root /private/tmp/v2-live-replay/predictions \
  --report-root /private/tmp/v2-live-replay/reports
~~~

예상: 사용 가능한 실제 자료는 재현되고 미확보 필수 자료는 임의 수치 없이 blocked reason으로 출력됨. prospective enrollment는 생성되지 않음.

- [ ] **9단계: fixture·문서 커밋**

~~~bash
git add tests/fixtures/model_v2/live_slate \
  tests/model_v2/test_live_pipeline_cli.py docs/model-v2.md
git commit -m "test: verify five-game V2 replay workflow"
~~~

---

## 구현 후 사용 흐름

1. 예상 라인업 단계에서는 기존 V1 분석을 수행하고 V2 정식 SHADOW 등록은 하지 않는다.
2. 확정 라인업과 경기 전 소스가 준비되면 project-slate --mode prospective를 실행한다.
3. V1 최종 우선순위와 V2 확률·예상점수·진단 우선순위를 분리해서 본다.
4. 경기 종료 후 기존 postgame·grade·evaluate 흐름으로 복기한다.
5. 반복 오류 후보는 사용자가 승인한 경우에만 V1 또는 다음 V2 epoch 후보로 반영한다.
6. V2 승격은 최소 표본과 기존 promotion gate를 모두 통과했을 때 별도로 결정한다.
