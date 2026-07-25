# KBO 확정 라인업 운영 SLA 자동화 설계

## 1. 목적

기존 `prepare`, `finalize`, `publish` 엔진의 야구 로직과 검증 강도는
유지하면서, 확정 라인업 확인부터 최종 표·리뷰·우선순위·프리게임
스냅샷 발행까지의 실제 사용자 대기시간을 줄인다.

운영 목표는 다음과 같다.

- 일반적인 준비 상태: 5분 이내
- 표적 외부 조회가 필요한 상태: 8분 이내
- 외부 소스가 응답하는 정상 조건의 절대 상한: 10분
- 소스가 실제로 차단된 경우: 90초 안에 영향을 받는 대상과 제한 상태를
  확정하고, 같은 작업을 처음부터 반복하지 않는다.

기존 `2026-07-23-final-lineup-fast-path-design.md`를 대체하지 않는다.
이번 설계는 그 파이프라인 밖에 남아 있던 소스 준비, 입력 컴파일, V1
슬레이트 전달, 사람용 보고서 생성을 연결하는 운영 계층이다.

## 2. 2026-07-24 기준선

2026-07-24 실행 기록은 다음과 같다.

- 네이버 확정 라인업 확보: 17:48:43 KST
- 변경 타자 Visual 대응 확보: 17:56:37 KST
- 최종 입력 빌드: 18:16:50 KST
- V2와 전체 재계산 검증 완료: 18:16:54 KST
- 불변 스냅샷 발행: 18:19:41 KST

확정 라인업 확보부터 발행까지 약 31분이었고, 사용자가 체감한 전체
대기시간은 약 40분이었다. 반면 `finalize` 내부의 실제 처리시간은 약
3.04초였다.

지연 원인은 모델 계산이 아니었다.

1. 변경 선수 Visual 페이지를 운영자가 순차 확인했다.
2. 당일 예상 대응 캐시는 가중 결과만 보존하고 원시 구종·구속 배열을
   보존하지 않아 전체 재계산 입력 계약을 만족하지 못했다.
3. 이 결함이 확정 단계에서 처음 발견돼 원시 입력 어댑터를 임시로
   작성하고 parity를 여러 번 재실행했다.
4. V1 판단을 경기별 파일로 수동 변환했다.
5. 표·리뷰·우선순위 Markdown을 발행 뒤 별도로 작성했다.
6. `pipeline-run.json`은 내부 계산시간만 기록해 외부 조회와 사람 판단
   시간을 사용자 대기시간에서 분리하지 못했다.

2026-07-25에 승인된 회귀 fixture 계약은 실제 경기 전 원시 자료가 있는
81명, 원시 배열이 없는 `weighted_only` 2명(`52415` 이재현, `65898`
김웅빈), 기존 승인 제외 7명이다. 두 가중 프로필은 동결된 근거를
보존하지만 원시 준비 또는 parity를 만족하지 않는다. 따라서 회귀 실행은
앞의 3경기만 완전한 staging 입력으로 만들고, 두 선수가 속한 뒤의 2경기를
명시적으로 차단하며 최종 발행하지 않는다.

## 3. 범위와 비범위

### 3.1 포함

- 예상 라인업 단계의 Visual 원시 프로필 사전 수집과 계약 검증
- 확정 라인업 자동 확보 또는 canonical 입력 검증
- 예상·확정 차이에 대한 선수별 표적 보강 작업 큐
- 당일 소스들을 V2 입력 계약으로 변환하는 날짜 독립 컴파일러
- 한 개의 구조화 V1 슬레이트를 경기별 불변 캡처로 분해하는 어댑터
- V1, V2, 시장, 대응, 사이클, 불펜을 결합한 한국어 보고서 렌더러
- 중단 지점부터 재개하는 운영 상태와 실제 wall-clock 계측
- 10분 SLA 경고와 단계별 시간 예산

### 3.2 제외

- V1 야구 규칙이나 우선순위 판단을 코드로 새로 추론하는 기능
- V2 fitted artifact, 확률식, 시뮬레이션 파라미터 변경
- 표본 제외 기준, 득점 변환 게이트, 불펜 티어 변경
- Betman·OddsPortal 배당 가격을 모델 특징으로 사용하는 기능
- 로그인 우회, 차단 회피, 비공개 API 사용

V1 방향과 점수는 Codex가 기존 V1 규칙으로 판단한다. 시스템은 그
판단을 한 번의 구조화 슬레이트로 받고 검증·분해·렌더링할 뿐이다.

## 4. 설계 원칙

### 4.1 품질을 속도와 교환하지 않는다

- 원시 Visual 자료가 필요한 검증에서 과거 원시 자료나 임의의 동일값
  구종 배열을 현재 자료처럼 사용하지 않는다.
- 구종 AVG, 구속 AVG, 표본 수, 승인된 제외 목록의 동등성 허용 오차는
  `1e-9`를 유지한다.
- 첫 경기 이후 확보된 자료는 prospective 스냅샷에 넣지 않는다.
- 동일 경기의 반대 승리 사이드를 우선순위에 함께 올리지 않는 기존
  규칙을 유지한다.

### 4.2 느린 작업은 확정 라인업 전에 끝낸다

`prepare`는 가중 대응 결과뿐 아니라 해당 결과를 재현할 수 있는 타자별
원시 `stuffStats`, `velocityAvg`, 원본 해시를 저장해야 한다. 예상
라인업 선수와 네이버 후보 명단의 타자를 미리 준비한다.

### 4.3 확정 단계는 차이만 처리한다

- 타순 이동: 개인 자료 조회 0회, 팀 집계만 갱신
- 예상 라인업 포함 선수: 준비된 원시 프로필 재사용
- 후보 명단 포함 선수: 준비된 후보 캐시 재사용
- 완전 신규 선수: 그 선수만 표적 조회
- 선발 변경: 해당 경기 양 팀 대응만 다시 계산
- 시장 변경: 시장 변환과 보고서만 갱신

### 4.4 실패한 단계만 재개한다

날짜별 운영 상태는 `prepare`, `lineups`, `source_delta`, `analysis`,
`awaiting_v1`, `publish` 체크포인트를 가진다. 각 체크포인트는 입력 해시와
완료 산출물을 기록한다. 재실행은 유효한 이전 체크포인트를 건너뛴다.

## 5. 운영 구조

새 상위 진입점은 기존 파이프라인을 호출하는 얇은 조정 계층이다.

```text
tools/pregame_day.py
  prepare
  final
  status
  resume
```

내부 모듈은 다음 책임으로 나눈다.

```text
analysis_tools/pregame_operations/
  contracts.py       운영 상태, 시간 예산, 작업 큐 계약
  prepare.py         사전 소스 준비와 원시 프로필 완전성 검사
  final_lineups.py   네이버 FINAL 또는 canonical 라인업 입력
  source_delta.py    변경 선수·선발·시장·불펜 작업 큐
  compiler.py        날짜 독립 source-backed 입력 컴파일
  v1_slate.py        한 개의 V1 슬레이트 검증과 경기별 분해
  report.py          한국어 통합표·리뷰·우선순위 렌더링
  runner.py          체크포인트, 재개, 시간 예산, 기존 CLI 호출
```

`analysis_tools.pregame_pipeline`은 수정 범위를 최소화한다. 새 운영 계층은
검증된 `prepare_day`, `finalize_day`, `publish_day` API를 호출하며, 기존
publisher의 불변성과 checksum 계약을 유지한다.

## 6. Prepare 계약

예상 라인업 분석 직후 또는 첫 경기 30분 전까지 다음을 준비한다.

```text
cache/pregame/YYYY-MM-DD/operations/
  state.json
  source-plan.json
  visual-raw/
    PLAYER_ID.json
  visual-manifest.json
  candidate-roster.json
  source-readiness.json
```

`visual-manifest.json`의 각 선수는 다음을 가진다.

- 선수 ID와 이름
- 시즌
- `observed_at`
- `stuffStats` 전체 구종
- `velocityAvg` 전체 구속대
- 원본 content hash
- 수집 상태와 승인된 제외 사유

`prepare` 완료 조건은 다음과 같다.

1. 예상 선발 신원이 고정됐다.
2. 예상 라인업 선수의 원시 Visual 또는 승인 제외 계약이 충족됐다.
3. 네이버 후보 명단의 추가 타자는 확보 또는 명시적 미확보 상태다.
4. 타격 사이클, 불펜, 시장, 구장 자료의 신선도가 검사됐다.
5. 전체 재계산 dry-run이 원시 자료 부족 없이 시작될 수 있다.

가중 평균만 있고 원시 배열이 없는 응답은 `weighted_only`로 표시하며,
원시 parity 준비 완료로 세지 않는다.

Visual 타자 프로필은 경기 연도와 같은 시즌을 명시해야 한다. 시즌 누적
프로필과 경기 전 캐시의 결정적 freshness 기준은 각 경기의 현지
`scheduled_first_pitch` 날짜를 기준으로 관측 날짜가 0일부터 15일 전까지인
것이다. 관측 시각은 첫 투구보다 엄격히 빨라야 한다. 시즌이 없는 기존
프로필은 원본을 보존하되 `missing`으로 이관하여 표적 갱신 대상으로
취급하고, 잘못된 시즌, 미래 관측, 15일 초과 관측은 거부한다.

시장 threshold는 필드별 권한을 가진다. Betman은 정규 경기 합계와
5이닝 합계, OddsPortal은 승리 선호 팀과 정확한 정규 경기 `+/-1.5`
핸디캡의 권한 소스다. 각 필드는 source ID, 수집 시각, content hash에
결합하며 필수 필드의 누락, 다른 소스, 다른 핸디캡은 발행을 차단한다.
배당률과 가격은 모델 입력에서 거부한다.

## 7. Final 작업 흐름

`pregame_day.py final`은 다음 순서로 동작한다.

1. 네이버 FINAL 라인업 또는 전달받은 canonical 파일을 검증한다.
2. `state.json`에 `lineup_captured_at`과 최초 확정 요청 epoch를 기록한다.
3. 예상·확정 delta를 계산한다.
4. source 작업 큐를 만든다.
5. 캐시 miss 선수만 병렬 표적 보강한다.
6. 날짜 독립 컴파일러가 source 문서를 생성한다.
7. 기존 `prepare`와 `finalize --verify-full-recompute`를 실행한다.
8. `analysis-packet.json`과 하나의 V1 슬레이트 템플릿을 생성한다.
9. Codex의 구조화 V1 판단 한 번을 검증해 경기별 캡처로 분해한다.
10. report renderer를 주입한 기존 `publish`를 실행해 통합표·리뷰·
    우선순위를 불변 발행 트리 안에서 생성한다.
11. 최종 checksum과 SLA 기록을 검증하고 사용자 응답을 만든다.

원시 자료 준비와 로컬 컴파일은 독립 대상끼리 병렬 실행한다. 같은
선수나 같은 소스를 중복 요청하지 않는다.

## 8. V1 슬레이트 한 번 입력

기존 경기별 V1 파일 다섯 개를 직접 만들지 않는다. Codex는 다음 형태의
슬레이트 파일 하나만 제공한다.

```json
{
  "schema_version": "v1-pregame-slate.v1",
  "game_date": "2026-07-24",
  "frozen_input_hash": "sha256:...",
  "generated_at": "2026-07-24T18:10:00+09:00",
  "games": [
    {
      "game_id": "20260724-NC-SSG",
      "side": "NC",
      "run_line": {"team_id": "NC", "line": -1.5},
      "first_five": "NC",
      "totals": {"full_game": "under", "first_five": "over"},
      "explicit_score": [6, 3],
      "priority_scores": [
        {"product": "full_game_side", "selection": "NC 승", "score": 88}
      ],
      "narrative": "..."
    }
  ]
}
```

어댑터는 canonical 원정·홈 팀 ID, 첫 경기 시각, V1 freeze hash, 시장
threshold hash, frozen input hash를 자동 주입한다. Codex가 이 값을
경기별로 반복 복사하지 않는다.

검증 규칙:

- 모든 확정 경기가 정확히 한 번 존재
- 점수는 0부터 100
- 핸디는 정확히 `-1.5` 또는 `+1.5`
- 승패와 핸디의 팀 방향 충돌 금지
- 같은 경기 반대 승리 사이드의 우선순위 동시 진입 금지
- 합계 방향은 승패와 독립 허용
- 생성·저장 시각은 첫 경기 전

## 9. 보고서 자동 생성

publisher는 V1 JSON 덤프만 보여주지 않고 다음 섹션을 동일 데이터에서
렌더링한다.

1. 상품별 V1 점수와 V2 선택 확률
2. V2 확률의 무승부 제외 여부
3. 선발 손잡이, 주 구종, 구속
4. 팀 전체와 1번부터 6번 구종·구속 AVG
5. 대응 좋은 타자
6. 통합 및 상대 손잡이 타격 사이클
7. 불펜 핵심 티어와 직전 경기 기준 2연투
8. 경기별 리뷰
9. 반대 사이드 충돌이 제거된 통합 우선순위
10. 자료 제한과 V1·V2 불일치

`final-review.md`와 사용자에게 보여주는 표는 같은 renderer를 사용한다.
renderer는 publisher가 최종 체크섬을 계산하기 전에 실행한다. 발행 후
별도 Markdown을 수동 작성하거나 불변 트리를 수정하지 않는다.

## 10. 시간 예산과 중단 규칙

| 단계 | 일반 목표 | 상한 |
| --- | ---: | ---: |
| 확정 라인업 확보·검증 | 15초 | 30초 |
| delta·작업 큐 | 2초 | 5초 |
| 변경 선수 표적 보강 | 60초 | 90초 |
| 입력 컴파일·prepare | 15초 | 30초 |
| V2·전체 parity | 10초 | 20초 |
| V1 구조화 판단 | 120초 | 180초 |
| 보고서·publish·checksum | 15초 | 30초 |
| 합계 | 약 4분 | 6분 5초 |

나머지 시간을 외부 응답 변동과 한 번의 표적 재시도 예산으로 둔다.
10분을 넘기며 무한 재시도하지 않는다.

동일한 `(source_kind, player_id, reason)` 실패는 한 번만 자동 재시도한다.
최초 조회와 재시도는 별도의 창을 받지 않고 하나의 90초 창을 공유한다.
창의 최초 wall-clock 시작시각을 `visual-progress.json`에 기록하고,
프로세스 안에서는 그 잔여 시간에 종속된 monotonic deadline을 사용한다.
따라서 중단 후 재개해도 원래 시작시각에서 계산한 잔여 시간만 받으며,
이 deadline은 전체 작업의 절대 상한보다 먼저 끝난다.
두 번째 실패 시 상태를 고정하고 다음 단계로 진행한다. 완전한 경기만
발행하며, 제한 경기는 숨기지 않고 `partial` 또는 `blocked`로 보고한다.

## 11. 관측성

기존 내부 stage 시간에 다음 wall-clock 필드를 추가한다.

- `request_received_at`
- `lineup_captured_at`
- `prepare_ready_at`
- `analysis_ready_at`
- `v1_received_at`
- `published_at`
- `user_wait_seconds`
- `external_wait_seconds`
- `operator_wait_seconds`
- `compute_seconds`
- `resume_count`
- `source_retry_count`
- `generation`

`user_wait_seconds`는 확정 분석 요청 수신부터 최종 응답 준비까지다.
라인업 파일의 과거 생성시각만으로 대기시간을 축소해서 보고하지 않는다.

상태 명령은 다음처럼 보여준다.

```text
경과 02:14 / 상한 10:00
라인업 완료 5/5
Visual cache 87/90, 표적 조회 3
분석 준비 완료
V1 판단 대기
예상 잔여 02:00
```

## 12. 오류 처리와 재개

- `state.json` 전이는 교체 가능한 이름 기반 lock 파일이 아니라 고정된
  작업 디렉터리 inode 자체를 잠가 직렬화하고, generation CAS로 오래된
  쓰기를 거부한다.
- 상태와 모든 운영 산출물의 임시 파일 및 원자적 rename은 no-follow
  디렉터리 descriptor에 상대적으로 수행하고 파일과 디렉터리를
  fsync한다.
- 기존 generation 없는 v1 상태는 generation 0으로 읽고 다음 쓰기에서
  이관한다.
- 각 단계는 입력 hash와 출력 hash를 기록한다.
- 입력 hash가 같으면 완료 단계를 재사용한다.
- source 보강 실패는 해당 선수·경기에만 연결한다.
- parity 실패는 incremental과 full 차이 파일을 자동 생성한다.
- V1 binding 실패는 V2를 다시 계산하지 않고 V1 단계부터 재개한다.
- publish 실패는 검증된 staging과 V1 캡처를 재사용한다.
- 기존 `final/`은 절대 덮어쓰지 않는다.

## 13. 테스트

### 13.1 단위

- 원시 Visual 배열 누락을 prepare에서 조기 탐지
- `weighted_only` 자료가 raw parity 준비로 오인되지 않음
- 타순 이동은 Visual 조회 0회
- 신규 선수만 작업 큐에 들어감
- 한 개 V1 슬레이트가 경기별 캡처로 정확히 분해됨
- 반대 승리 사이드 우선순위 충돌 차단
- V1 binding 실패 후 V2 재계산 0회
- 보고서와 V1 캡처가 같은 선택을 표시
- user wall-clock과 compute 시간이 별도로 기록됨
- 동시 상태 갱신, stale generation, symlink parent, 중단된 쓰기 격리

### 13.2 통합

- 2026-07-24를 회귀 fixture로 사용
- 예상 단계에서 원시 Visual 누락을 발견해 확정 전 보강
- 원시 81명, `weighted_only` 2명, 승인 제외 7명 계약 검증
- 확정 라인업 17명 변경과 `weighted_only` 2명만 표적 처리
- 3경기 completed, 2 blocked, V2 3 projected
- parity `1e-9` 통과
- 제한 없는 경기만 권한 일관적인 staging 입력으로 생성
- 제한 경기가 있는 fixture는 최종 발행하지 않음

### 13.3 성능

- 네트워크 없는 warm fixture: 15초 이내
- 모의 신규 선수 20명, 각 1초 지연 병렬 조회: 30초 이내
- 동일 partial 입력 재실행: 5초 이내
- 동일 입력 재실행에서 외부 조회와 V2 야구 재계산 0회

실제 10분 SLA는 5일 연속 운영 기록으로 검증한다. 성공 기준은 일반
실행 중앙값 5분 이내, 모든 정상 소스 실행 10분 이내다.

## 14. 단계적 도입

### 단계 A: 원시 준비 계약과 조기 실패

- Visual 원시 프로필 manifest
- 후보 명단 사전 준비
- weighted-only와 raw-ready 구분
- 2026-07-24 원시 계약 회귀 테스트

### 단계 B: 운영 runner와 재개

- 날짜별 상태
- source delta 작업 큐
- 시간 예산과 wall-clock
- 실패 단계 재개

### 단계 C: V1 슬레이트와 보고서

- 단일 V1 입력
- 경기별 캡처 자동 분해
- 한국어 표·리뷰·우선순위 renderer
- publish 연결

### 단계 D: 운영 검증

- 5일 연속 실제 시간 기록
- 첫날 parity 유지
- 회귀와 전체 테스트
- 문서와 일일 명령 갱신

## 15. 완료 기준

1. 확정 분석 요청 한 번으로 source delta부터 최종 발행까지 이어진다.
2. Codex는 V1 판단을 한 개의 구조화 슬레이트로 한 번만 제공한다.
3. 예상 단계에서 원시 Visual 계약이 검증돼 확정 단계에서 같은 결함을
   처음 발견하지 않는다.
4. 표·리뷰·우선순위가 발행 후 수동으로 다시 작성되지 않는다.
5. 오류 뒤 전체 재실행 없이 실패 체크포인트부터 재개한다.
6. V1 규칙, V2 모델, 표본 기준, 시장 정책은 변하지 않는다.
7. parity와 checksum 검증 강도는 낮아지지 않는다.
8. 5일 운영에서 중앙값 5분 이내, 정상 소스 모든 실행 10분 이내다.
