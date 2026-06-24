# Visual Baseball Cache

Visual Baseball data should be cached as a dated snapshot before it is used in final KBO analysis.
This prevents two problems:

- slow repeated lookups during lineup-confirmed analysis;
- postgame review using data that changed after first pitch.

## Snapshot Phases

Use these phase names consistently:

| Phase | Use |
|---|---|
| `prelineup` | Early analysis before confirmed lineups |
| `confirmed` | Confirmed lineup analysis before final priority ranking |
| `final` | Last Visual Baseball dataset used for final picks |
| `postgame_refetch` | Optional later refetch, never used to score the original pick |

The `final` snapshot is protected from accidental overwrite. Use `--overwrite` only when you intentionally replace a mistaken same-day snapshot before analysis is sent.

## Save A Snapshot

Prepare a JSON payload from the Visual Baseball lookup, then save it:

```bash
source .venv/bin/activate
python tools/visualbaseball_cache.py save \
  --date 2026-06-25 \
  --phase final \
  --game-key "SSG @ KT" \
  --payload /path/to/visualbaseball_payload.json \
  --fetched-at 2026-06-25T17:18:00+09:00 \
  --lineup-version confirmed-lineup
```

This writes:

```text
cache/visualbaseball/2026-06-25/final/raw/SSG_KT.json
cache/visualbaseball/2026-06-25/final/normalized/SSG_KT.jsonl
cache/visualbaseball/2026-06-25/manifest.jsonl
```

## Review Rule

Postgame review should use the `final` snapshot that existed before the game.
If Visual Baseball is queried again after the game, save that as `postgame_refetch` and compare it only as a data drift note.

## Inspect A Snapshot

```bash
python tools/visualbaseball_cache.py show \
  --date 2026-06-25 \
  --phase final \
  --game-key "SSG @ KT"
```

## Inspect A Date Manifest

```bash
python tools/visualbaseball_cache.py manifest --date 2026-06-25
```
