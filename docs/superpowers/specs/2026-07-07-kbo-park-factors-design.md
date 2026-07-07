# KBO Park Factors Public Site Design

Date: 2026-07-07
Status: approved for implementation planning

## Goal

Build a public KBO version of BallparkPal's Park Factors page. The site should let general baseball fans quickly see whether today's KBO game environments favor home runs, extra-base hits, singles, or scoring.

The first release should feel like a real public site, not an internal betting or analysis dashboard. It should be automated enough to publish daily values without manual editing, while keeping the model transparent and easy to explain.

## Non-Goals

- Do not connect the first release directly to betting recommendations.
- Do not require a database for the MVP.
- Do not build a historical model before the daily public page works.
- Do not expose odds, payouts, or market movement as part of the public park factor score.

## Product Scope

The MVP is a single "today" page centered on KBO games.

The page includes:

- Date navigation for previous day, current day, and next day.
- Last updated timestamp.
- View controls for `Combined Effect`, `Stadium Only`, and `Weather Only`.
- A table of today's KBO games.
- Per-game columns for game, weather, HR, 2B/3B, 1B, and Runs.
- A compact summary or expandable detail for why the numbers moved.
- Data status markers when schedule, weather, or factor calculation is incomplete.

Future tabs such as `Wind`, `Air`, `Traits`, and `Summary` should be supported by the data model, but they do not need to be fully built in the MVP.

## User Experience

The first screen should show the actual daily factor table immediately. It should not start with a landing page, feature explanation, or marketing hero.

The visual style should be clearer and more modern than the reference page while keeping the same useful density:

- A restrained header with the product name and date controls.
- A compact segmented control for effect view.
- A responsive table on desktop.
- A card-like stacked list on mobile if the table becomes too cramped.
- Positive values shown in a favorable color, negative values shown in an unfavorable color, and neutral values kept visually quiet.
- Weather icons or short text labels for rain risk, wind, heat, cold, and dome/roof conditions.

The table should make the public meaning obvious:

- `HR`: effect on home run carry.
- `2B/3B`: effect on gap hits and extra-base contact.
- `1B`: effect on balls falling in for singles.
- `Runs`: overall run environment.

## Architecture

Use a split pipeline:

```text
Python data pipeline -> daily JSON artifact -> Next.js public site
```

The Python side owns data collection and factor calculation. The Next.js side owns public rendering and simple API/static-file access.

This should be built as a standalone project, separate from `analytical_app`. The existing `analytical_app` repository may be used as reference material for KBO analysis conventions and cached-data ideas, but the public site should have its own project directory, git history, dependencies, tests, and deployment configuration.

Recommended standalone project name:

```text
kbo-park-factors
```

Recommended top-level structure:

```text
kbo-park-factors/
  app/ or src/
  public/
  data/
    daily-factors/
    stadiums/
    samples/
  pipeline/
    kbo_park_factors/
  tests/
  package.json
  pyproject.toml or requirements.txt
  README.md
```

The standalone repo may still use the same split shape: Python for data/modeling, Next.js for the public site.

## Data Flow

For each target date:

1. Fetch the KBO schedule.
2. Normalize game keys, teams, stadium, and game time.
3. Attach stadium metadata from a static stadium catalog.
4. Fetch hourly weather forecast for the stadium location.
5. Select weather windows around scheduled first pitch.
6. Calculate `stadium_only`, `weather_only`, and `combined` factors.
7. Write `daily-factors/YYYY-MM-DD.json`.
8. The Next.js site reads that artifact and renders the page.

The daily JSON should be deterministic for a given input snapshot. Each generated artifact includes source metadata, provider names, fetch timestamps, and warnings.

## Data Sources

### Schedule

The schedule collector should use the most stable available KBO schedule source. The first implementation may use a direct public endpoint or a scraper, but it must normalize into an internal schedule schema so the source can be replaced later.

Required normalized fields:

- `game_id`
- `date`
- `start_time_local`
- `away_team`
- `home_team`
- `stadium_id`
- `status`

### Stadium Catalog

Maintain a local static catalog for all KBO stadiums.

Required fields:

- `stadium_id`
- Korean and English stadium names
- home team or teams
- city
- latitude and longitude
- dome or outdoor type
- roof behavior if relevant
- altitude
- outfield size label
- left, center, and right field distances when available
- wall height notes when available
- baseline factor priors for HR, 2B/3B, 1B, and Runs

The catalog is versioned in the standalone project repo and should be reviewed manually because stadium metadata changes rarely.

### Weather

Use a provider adapter interface.

The MVP provider should be a free API such as Open-Meteo. The adapter boundary should allow later replacement with a paid provider such as Tomorrow.io, WeatherAPI, or AccuWeather without changing the factor model or frontend schema.

Required normalized weather fields:

- temperature
- humidity
- pressure
- precipitation probability
- wind speed
- wind direction
- weather condition code
- provider timestamp

Dome or fully indoor stadiums should cap or ignore outdoor weather effects depending on the stadium catalog setting.

## Factor Model

Use a hybrid model strategy.

The MVP uses an explainable scoring formula. Later releases can add an observed KBO historical model once enough game, weather, and result data has been collected.

Each game produces three factor groups:

- `stadium_only`
- `weather_only`
- `combined`

Each group contains:

- `hr_pct`
- `xbh_pct`
- `single_pct`
- `runs_pct`

Percent values are relative to a neutral KBO run environment. For example, `+8% HR` means the environment is estimated to increase home run probability by 8 percent relative to neutral conditions.

The first formula should be intentionally transparent:

- Stadium priors set the baseline.
- Temperature, humidity, pressure, and wind adjust ball flight.
- Wind direction is converted into out-blowing, in-blowing, crosswind, or variable relative to stadium orientation when orientation data is available.
- Rain risk and cold conditions reduce confidence and can suppress carry/contact values.
- Runs combine HR, extra-base hit, single, and general weather comfort effects with conservative weights.

Every factor row should include an explanation payload listing the largest positive and negative contributors.

## JSON Artifact Shape

The daily artifact should follow this shape:

```json
{
  "date": "2026-07-07",
  "timezone": "Asia/Seoul",
  "generated_at": "2026-07-07T10:15:00+09:00",
  "sources": {
    "schedule": "provider-name",
    "weather": "open-meteo",
    "stadiums": "local-catalog"
  },
  "warnings": [],
  "games": [
    {
      "game_id": "2026-07-07-DOO-SSG",
      "start_time_local": "18:30",
      "away_team": "SSG",
      "home_team": "두산",
      "stadium": {
        "id": "jamsil",
        "name_ko": "잠실야구장",
        "city": "서울",
        "type": "outdoor"
      },
      "weather": {
        "label": "맑음",
        "temperature_c": 27.4,
        "humidity_pct": 68,
        "pressure_hpa": 1008,
        "wind_speed_mps": 2.9,
        "wind_direction_deg": 240,
        "wind_label": "좌중간 방향"
      },
      "factors": {
        "stadium_only": {
          "hr_pct": -6,
          "xbh_pct": 3,
          "single_pct": 1,
          "runs_pct": -1
        },
        "weather_only": {
          "hr_pct": 4,
          "xbh_pct": 1,
          "single_pct": 0,
          "runs_pct": 2
        },
        "combined": {
          "hr_pct": -2,
          "xbh_pct": 4,
          "single_pct": 1,
          "runs_pct": 1
        }
      },
      "explanations": [
        "잠실의 넓은 외야가 HR을 낮춤",
        "따뜻한 기온과 약한 외야 방향 바람이 비거리를 일부 보정"
      ],
      "data_status": "complete"
    }
  ]
}
```

## Automation

For Vercel deployment, use one of these automation paths:

- Preferred MVP path: GitHub Actions generates JSON on a schedule and commits or uploads artifacts used by the site.
- Alternative path: Vercel Cron calls a serverless route that refreshes remote storage.

The first implementation should prefer the simplest reliable path for the standalone project. If the site stores JSON in-repo, generated commits should be limited to artifact files and should avoid noisy unrelated changes.

Suggested refresh cadence:

- Morning KST schedule/weather refresh.
- Afternoon KST lineup-window weather refresh.
- One late refresh before first pitch.

## Error Handling

- If schedule fetch fails, show the most recent successful artifact for that date when available and mark the page as delayed.
- If one game's weather fetch fails, show stadium-only factors and mark that game as `weather_missing`.
- If stadium metadata is missing, mark the game as `stadium_missing` and do not calculate combined factors.
- If factor calculation fails for one game, keep other games visible and attach a warning to the artifact.
- If there are no KBO games, show a compact no-games state for that date.

## Testing

Python tests:

- Stadium catalog validation.
- Weather provider normalization.
- Schedule normalization.
- Factor formula unit tests for hot, cold, high-pressure, low-pressure, out-blowing wind, in-blowing wind, dome, and missing weather cases.
- Daily artifact schema validation.

Frontend tests:

- Daily table renders from a sample JSON artifact.
- Date navigation links point to the expected dates.
- View switch changes displayed factor group.
- Missing weather and no-games states render clearly.
- Mobile layout keeps text readable without overlap.

Manual visual verification:

- Desktop viewport.
- Mobile viewport.
- At least one normal outdoor game.
- At least one dome or weather-capped game.
- Missing weather sample.

## Open Implementation Decisions

These decisions are intentionally left for the implementation plan, not for product scope:

- Exact standalone project path on disk.
- Exact KBO schedule source.
- Exact first version of the stadium metadata values.
- Whether the first deployment uses GitHub Actions artifact commits or Vercel Cron plus object storage.
- Whether the standalone repo uses a single Next.js root app or a light monorepo-style layout with `web/` and `pipeline/`.

## Acceptance Criteria

The MVP is complete when:

- A public-style Next.js page displays KBO park factors for a sample date.
- The Python pipeline can generate a valid daily JSON artifact.
- The page supports `Combined Effect`, `Stadium Only`, and `Weather Only`.
- Weather is fetched through a replaceable provider adapter.
- Stadium metadata comes from a local catalog.
- Missing data states are visible and do not break the page.
- Tests cover the factor formula and frontend rendering of the main states.
- The design remains free of betting-market language on the public page.
