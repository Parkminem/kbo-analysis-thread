# Market Lines Cache

Daily market lines are cached before KBO analysis so lineup refreshes can reuse the same market snapshot quickly.

## Source Rules

| Market | Source | Use |
|---|---|---|
| Full-game total | Betman | Under/over 기준점 |
| First-five total | Betman | 5이닝 언더오버 기준점 |
| Moneyline | OddsPortal | 승패 상품 확인 |
| Full-game 1.5 handicap | OddsPortal | 풀게임 플핸/마핸 상품 확인 |

Betman full-game handicap is intentionally ignored because it often opens at 2.5, while the model rule is fixed at 1.5.

## Fetch Today

```bash
source .venv/bin/activate
python tools/market_lines.py fetch --date 2026-06-25 --refresh
```

This writes:

```text
cache/market-lines/2026-06-25.json
```

## Reuse Cache

```bash
source .venv/bin/activate
python tools/market_lines.py fetch --date 2026-06-25
```

By default, a snapshot younger than 10 minutes is reused. On 2026-06-25 this reduced the command to about 0.1 seconds locally.

## Inspect

```bash
source .venv/bin/activate
python tools/market_lines.py show --date 2026-06-25
```
