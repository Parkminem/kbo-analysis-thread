# 2026-07-22 승인 감사 규칙 구현 계획

## 목표

7월 19일과 7월 22일 FINAL 감사에서 반복 확인된 네 오류를 기존 V1/V2
레이어의 소유권을 유지한 채 보완한다. 새 종합 가중치는 추가하지 않는다.

## 작업 1: 선발 붕괴 꼬리 보존

**파일:** `analysis_tools/model_v2/simulation.py`,
`tests/model_v2/test_simulation.py`

1. 같은 평균 선발 입력에서 `collapse_probability`만 높은 경우 5이닝 고득점
   꼬리가 넓어지는 실패 테스트를 추가한다.
2. 선발 모듈이 이미 산출한 붕괴 확률을 시뮬레이션의 상단 꼬리에 연결한다.
3. 평균 득점을 이중 가산하지 않고 평균 보존 혼합으로 구현한다.

## 작업 2: 저신뢰 방향 중립화

**파일:** `analysis_tools/model_v2/simulation.py`,
`tests/model_v2/test_simulation.py`

1. 평균 입력이 같은 저신뢰 자료는 기대 득점 방향을 바꾸지 않고 분산만
   넓혀야 한다는 계약 테스트를 추가한다.
2. 결측·소표본 불확실성이 평균에 방향성 보정을 주지 않는지 검증하고,
   필요한 최소 수정만 한다.

## 작업 3: 득점 변환 공통 게이트

**파일:** `analysis_tools/model_v2/live_input.py`,
`tests/model_v2/test_live_input.py`

1. 라인업의 `conversion_rate`가 V2 야구 입력에 명시적으로 보존되는 실패
   테스트를 추가한다.
2. 해당 값을 5이닝·풀게임 승패, ±1.5, 언더오버가 공유하는 공격 입력에
   연결한다.
3. 접촉률과 장타/주루 변환률의 소유권을 분리하고 중복 가산을 막는다.

## 작업 4: 5이닝 승패/언더 충돌 게이트

**파일:** `analysis_tools/model_v2/market.py`,
`analysis_tools/model_v2/live_input.py`, `tests/model_v2/test_market.py`,
`tests/model_v2/test_live_input.py`

1. 선택 팀의 상대 선발 붕괴 위험이 큰데 5이닝 언더가 함께 상위에 놓이는
   실패 테스트를 추가한다.
2. 라이브 컴파일 결과의 선발 붕괴·공격 변환 근거를 `priority_context`로
   전달한다.
3. 상품 확률은 유지하고 우선순위만 차단하며, 차단 사유를 감사 가능하게
   기록한다.

## 작업 5: V1 실행 규칙 정리

**파일:** `analysis-model/main.md`, `tests/model_v2/test_rule_map.py`

1. 네 후보를 기존 규칙의 강제 실행 순서로만 추가한다.
2. 새로운 점수층이나 중복 가중치가 없음을 계약 테스트로 고정한다.

## 검증

1. 각 작업별 실패 테스트와 최소 구현을 반복한다.
2. 관련 집중 테스트를 실행한다.
3. 전체 V2 테스트를 실행한다.
4. 2026-07-22 저장 스냅샷을 재실행해 변경 전후 방향과 차단 사유를 비교한다.
