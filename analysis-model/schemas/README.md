# 감사 기록 스키마

감사 데이터는 세 종류로 분리한다.

- `pregame`: 경기 시작 전 확정된 라인업, 선발, 구종/구속, 불펜 가용성, 기준점, 예측 분포와 설명.
- `postgame`: 공식 경기 결과, 타격·투구·불펜 실적, 실제 득점 흐름.
- `audit`: pregame과 postgame을 비교한 전개 일치도, 시장 결과, 1차 원인과 보조 태그.

각 기록은 `game_id`, `as_of_kst`, `source_manifest`를 가져야 한다. `pregame`의 `as_of_kst` 이후 생성된 자료는 그 경기의 예측 근거로 소급할 수 없다.

필수 감사 구분:

- `script_grade`: 예상한 경기 내용의 일치도 (`A`, `B`, `C`, `EXCLUDED`)
- `market_result`: 승패, ±1.5, 5이닝, 언더오버의 결과
- `primary_cause`: 여섯 가지 1차 원인 중 최대 1개
- `secondary_tags`: 원인 보조 태그 배열
- `exclusion_reasons`: 제외 시 사유 배열

점수 예측이 없는 기존 리뷰는 임의의 구간을 만들어 채우지 않고, 해당 항목을 `unscorable`로 둔다.
