# KBO Park Factors Standalone Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `/Users/minhyeok/workspaces/kbo-park-factors` as an independent KBO Park Factors project with a working public Next.js page and a Python JSON-generation pipeline.

**Architecture:** The standalone project uses a split pipeline: Python collects schedule/weather/stadium inputs and writes daily JSON artifacts, while Next.js renders those artifacts as a public park-factor table. The first working release uses a local stadium catalog, KBO official Daily Schedule scraping, Open-Meteo weather, and an explainable factor formula.

**Tech Stack:** Next.js 15, React 19, TypeScript, CSS modules/global CSS, Python 3.11+, pytest, requests, beautifulsoup4, pydantic.

## Global Constraints

- Build outside `analytical_app` at `/Users/minhyeok/workspaces/kbo-park-factors`.
- Keep `analytical_app` as reference material only; do not add the app implementation inside it.
- The public page must not expose odds, payouts, market movement, or betting recommendation language.
- The MVP page must immediately show the daily factor table, not a landing page.
- Data artifacts live under `data/daily-factors/YYYY-MM-DD.json`.
- The first UI supports `Combined Effect`, `Stadium Only`, and `Weather Only`.
- Weather provider access must go through a replaceable adapter.
- Missing data must render as a visible state rather than breaking the page.

---

## File Structure

Create this standalone project:

```text
/Users/minhyeok/workspaces/kbo-park-factors/
  app/
    globals.css
    layout.tsx
    page.tsx
  data/
    daily-factors/
      2026-07-07.json
    stadiums/
      kbo-stadiums.json
  pipeline/
    kbo_park_factors/
      __init__.py
      artifacts.py
      factors.py
      schedule.py
      stadiums.py
      weather.py
    generate_daily_factors.py
  tests/
    test_artifacts.py
    test_factors.py
    test_schedule.py
    test_weather.py
  .gitignore
  README.md
  next-env.d.ts
  package.json
  pyproject.toml
  tsconfig.json
```

Responsibilities:

- `app/page.tsx`: server-rendered public daily factors screen.
- `app/globals.css`: visual styling, responsive table/list behavior, segmented controls.
- `data/stadiums/kbo-stadiums.json`: manually reviewed stadium catalog.
- `data/daily-factors/*.json`: generated public artifacts.
- `pipeline/kbo_park_factors/stadiums.py`: stadium catalog loading and validation.
- `pipeline/kbo_park_factors/weather.py`: weather provider interface and Open-Meteo implementation.
- `pipeline/kbo_park_factors/schedule.py`: KBO official Daily Schedule parser.
- `pipeline/kbo_park_factors/factors.py`: explainable park-factor model.
- `pipeline/kbo_park_factors/artifacts.py`: artifact schema and writer.
- `pipeline/generate_daily_factors.py`: CLI entry point.
- `tests/*.py`: pipeline unit tests.

---

### Task 1: Standalone Project Scaffold

**Files:**
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/.gitignore`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/README.md`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/package.json`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/tsconfig.json`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/next-env.d.ts`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/pyproject.toml`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/pipeline/kbo_park_factors/__init__.py`

**Interfaces:**
- Consumes: no project files.
- Produces: a standalone git repo with Node and Python commands available through `npm` and `pytest`.

- [ ] **Step 1: Create the standalone directory and initialize git**

Run:

```bash
mkdir -p /Users/minhyeok/workspaces/kbo-park-factors
cd /Users/minhyeok/workspaces/kbo-park-factors
git init
```

Expected: `Initialized empty Git repository` or `Reinitialized existing Git repository` if the directory already exists.

- [ ] **Step 2: Create project metadata files**

Create `.gitignore`:

```gitignore
node_modules/
.next/
out/
.vercel/
.venv/
__pycache__/
.pytest_cache/
*.pyc
.DS_Store
```

Create `package.json`:

```json
{
  "name": "kbo-park-factors",
  "version": "0.1.0",
  "private": true,
  "scripts": {
    "dev": "next dev",
    "build": "next build",
    "start": "next start",
    "typecheck": "tsc --noEmit"
  },
  "dependencies": {
    "next": "^15.3.0",
    "react": "^19.0.0",
    "react-dom": "^19.0.0"
  },
  "devDependencies": {
    "@types/node": "^22.0.0",
    "@types/react": "^19.0.0",
    "@types/react-dom": "^19.0.0",
    "typescript": "^5.8.0"
  }
}
```

Create `tsconfig.json`:

```json
{
  "compilerOptions": {
    "target": "ES2017",
    "lib": ["dom", "dom.iterable", "esnext"],
    "allowJs": false,
    "skipLibCheck": true,
    "strict": true,
    "noEmit": true,
    "esModuleInterop": true,
    "module": "esnext",
    "moduleResolution": "bundler",
    "resolveJsonModule": true,
    "isolatedModules": true,
    "jsx": "preserve",
    "incremental": true,
    "plugins": [{ "name": "next" }]
  },
  "include": ["next-env.d.ts", "**/*.ts", "**/*.tsx", ".next/types/**/*.ts"],
  "exclude": ["node_modules"]
}
```

Create `next-env.d.ts`:

```ts
/// <reference types="next" />
/// <reference types="next/image-types/global" />
```

Create `pyproject.toml`:

```toml
[project]
name = "kbo-park-factors-pipeline"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
  "beautifulsoup4>=4.12",
  "pydantic>=2.7",
  "requests>=2.32"
]

[project.optional-dependencies]
test = [
  "pytest>=8.2"
]

[tool.setuptools.packages.find]
where = ["pipeline"]

[tool.pytest.ini_options]
pythonpath = ["pipeline"]
testpaths = ["tests"]
```

Create `pipeline/kbo_park_factors/__init__.py`:

```python
"""KBO Park Factors data pipeline."""
```

Create `README.md`:

```markdown
# KBO Park Factors

Public KBO park-factor site inspired by daily ballpark/weather factor pages.

## Commands

```bash
npm install
npm run dev
python -m pip install -e ".[test]"
pytest
python pipeline/generate_daily_factors.py --date 2026-07-07
```

## Data Flow

Python pipeline writes `data/daily-factors/YYYY-MM-DD.json`.
The Next.js app renders the latest available daily artifact.

## Public Scope

This project shows stadium and weather environment factors only. It does not publish betting odds, payouts, market movement, or recommendations.
```

- [ ] **Step 3: Install dependencies**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
npm install
python -m pip install -e ".[test]"
```

Expected: `node_modules/` is created and Python package installs without dependency errors.

- [ ] **Step 4: Verify baseline commands**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
npm run typecheck
pytest
```

Expected: `npm run typecheck` may fail until `app/` files exist; `pytest` reports `no tests ran`. Record the exact output for Task 5 verification.

- [ ] **Step 5: Commit**

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
git add .gitignore README.md package.json tsconfig.json next-env.d.ts pyproject.toml package-lock.json pipeline/kbo_park_factors/__init__.py
git commit -m "chore: scaffold standalone project"
```

---

### Task 2: Stadium Catalog and Validation

**Files:**
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/data/stadiums/kbo-stadiums.json`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/pipeline/kbo_park_factors/stadiums.py`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/tests/test_stadiums.py`

**Interfaces:**
- Produces: `load_stadium_catalog(path: Path) -> dict[str, Stadium]`.
- Produces: `Stadium` pydantic model with `id`, `name_ko`, `city`, `latitude`, `longitude`, `type`, `baseline_factors`.

- [ ] **Step 1: Write the failing stadium test**

Create `tests/test_stadiums.py`:

```python
from pathlib import Path

from kbo_park_factors.stadiums import load_stadium_catalog


def test_load_stadium_catalog_contains_jamsil():
    catalog = load_stadium_catalog(Path("data/stadiums/kbo-stadiums.json"))

    assert "jamsil" in catalog
    assert catalog["jamsil"].name_ko == "잠실야구장"
    assert catalog["jamsil"].type == "outdoor"
    assert catalog["jamsil"].baseline_factors.hr_pct < 0
```

- [ ] **Step 2: Run test to verify it fails**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
pytest tests/test_stadiums.py -v
```

Expected: FAIL with `ModuleNotFoundError` or missing file errors.

- [ ] **Step 3: Create catalog and loader**

Create `data/stadiums/kbo-stadiums.json`:

```json
[
  {
    "id": "jamsil",
    "name_ko": "잠실야구장",
    "name_en": "Jamsil Baseball Stadium",
    "city": "서울",
    "home_teams": ["두산", "LG"],
    "latitude": 37.5122,
    "longitude": 127.0719,
    "type": "outdoor",
    "altitude_m": 25,
    "outfield_size": "large",
    "orientation_deg": 45,
    "baseline_factors": { "hr_pct": -8, "xbh_pct": 3, "single_pct": 1, "runs_pct": -2 }
  },
  {
    "id": "gocheok",
    "name_ko": "고척스카이돔",
    "name_en": "Gocheok Sky Dome",
    "city": "서울",
    "home_teams": ["키움"],
    "latitude": 37.4982,
    "longitude": 126.8671,
    "type": "dome",
    "altitude_m": 20,
    "outfield_size": "neutral",
    "orientation_deg": 45,
    "baseline_factors": { "hr_pct": 1, "xbh_pct": 0, "single_pct": 0, "runs_pct": 0 }
  }
]
```

Create `pipeline/kbo_park_factors/stadiums.py`:

```python
from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field


class FactorSet(BaseModel):
    hr_pct: int
    xbh_pct: int
    single_pct: int
    runs_pct: int


class Stadium(BaseModel):
    id: str
    name_ko: str
    name_en: str
    city: str
    home_teams: list[str]
    latitude: float
    longitude: float
    type: str = Field(pattern="^(outdoor|dome)$")
    altitude_m: int
    outfield_size: str
    orientation_deg: int
    baseline_factors: FactorSet


def load_stadium_catalog(path: Path) -> dict[str, Stadium]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    catalog = {row["id"]: Stadium.model_validate(row) for row in rows}
    if len(catalog) != len(rows):
        raise ValueError("stadium catalog contains duplicate ids")
    return catalog
```

- [ ] **Step 4: Run test to verify it passes**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
pytest tests/test_stadiums.py -v
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
git add data/stadiums/kbo-stadiums.json pipeline/kbo_park_factors tests/test_stadiums.py
git commit -m "feat: add KBO stadium catalog"
```

---

### Task 3: Weather Adapter and Factor Formula

**Files:**
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/pipeline/kbo_park_factors/weather.py`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/pipeline/kbo_park_factors/factors.py`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/tests/test_weather.py`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/tests/test_factors.py`

**Interfaces:**
- Consumes: `Stadium`, `FactorSet` from `stadiums.py`.
- Produces: `WeatherSnapshot` with weather fields normalized from Open-Meteo.
- Produces: `calculate_factor_groups(stadium: Stadium, weather: WeatherSnapshot | None) -> FactorGroups`.

- [ ] **Step 1: Write failing tests**

Create `tests/test_weather.py`:

```python
from kbo_park_factors.weather import select_nearest_hour


def test_select_nearest_hour_uses_game_hour():
    payload = {
        "hourly": {
            "time": ["2026-07-07T17:00", "2026-07-07T18:00", "2026-07-07T19:00"],
            "temperature_2m": [25.0, 27.0, 26.5],
            "relative_humidity_2m": [70, 65, 68],
            "surface_pressure": [1005, 1004, 1004],
            "precipitation_probability": [10, 20, 15],
            "weather_code": [1, 1, 2],
            "wind_speed_10m": [2.0, 3.5, 3.0],
            "wind_direction_10m": [180, 210, 220]
        }
    }

    snapshot = select_nearest_hour(payload, "2026-07-07T18:30")

    assert snapshot.temperature_c == 27.0
    assert snapshot.wind_speed_mps == 3.5
    assert snapshot.wind_direction_deg == 210
```

Create `tests/test_factors.py`:

```python
from kbo_park_factors.factors import calculate_factor_groups
from kbo_park_factors.stadiums import FactorSet, Stadium
from kbo_park_factors.weather import WeatherSnapshot


def test_dome_uses_stadium_only_for_combined_weather_effect():
    stadium = Stadium(
        id="gocheok",
        name_ko="고척스카이돔",
        name_en="Gocheok Sky Dome",
        city="서울",
        home_teams=["키움"],
        latitude=37.4982,
        longitude=126.8671,
        type="dome",
        altitude_m=20,
        outfield_size="neutral",
        orientation_deg=45,
        baseline_factors=FactorSet(hr_pct=1, xbh_pct=0, single_pct=0, runs_pct=0),
    )
    weather = WeatherSnapshot(
        label="더움",
        temperature_c=31.0,
        humidity_pct=70,
        pressure_hpa=999,
        precipitation_probability_pct=10,
        weather_code=1,
        wind_speed_mps=6.0,
        wind_direction_deg=220,
    )

    groups = calculate_factor_groups(stadium, weather)

    assert groups.weather_only.hr_pct == 0
    assert groups.combined.hr_pct == 1


def test_hot_low_pressure_outdoor_weather_boosts_hr():
    stadium = Stadium(
        id="jamsil",
        name_ko="잠실야구장",
        name_en="Jamsil Baseball Stadium",
        city="서울",
        home_teams=["두산", "LG"],
        latitude=37.5122,
        longitude=127.0719,
        type="outdoor",
        altitude_m=25,
        outfield_size="large",
        orientation_deg=45,
        baseline_factors=FactorSet(hr_pct=-8, xbh_pct=3, single_pct=1, runs_pct=-2),
    )
    weather = WeatherSnapshot(
        label="더움",
        temperature_c=31.0,
        humidity_pct=62,
        pressure_hpa=998,
        precipitation_probability_pct=5,
        weather_code=1,
        wind_speed_mps=4.0,
        wind_direction_deg=225,
    )

    groups = calculate_factor_groups(stadium, weather)

    assert groups.weather_only.hr_pct > 0
    assert groups.combined.hr_pct > stadium.baseline_factors.hr_pct
    assert "따뜻한 기온" in groups.explanations[0]
```

- [ ] **Step 2: Run tests to verify they fail**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
pytest tests/test_weather.py tests/test_factors.py -v
```

Expected: FAIL with missing modules/functions.

- [ ] **Step 3: Implement weather normalization**

Create `pipeline/kbo_park_factors/weather.py`:

```python
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import requests


@dataclass(frozen=True)
class WeatherSnapshot:
    label: str
    temperature_c: float
    humidity_pct: int
    pressure_hpa: float
    precipitation_probability_pct: int
    weather_code: int
    wind_speed_mps: float
    wind_direction_deg: int


def weather_label(code: int, precipitation_probability_pct: int, temperature_c: float) -> str:
    if precipitation_probability_pct >= 50:
        return "비 가능"
    if temperature_c >= 30:
        return "더움"
    if temperature_c <= 10:
        return "쌀쌀"
    if code <= 1:
        return "맑음"
    if code <= 3:
        return "구름"
    return "흐림"


def select_nearest_hour(payload: dict[str, Any], game_time_local: str) -> WeatherSnapshot:
    hourly = payload["hourly"]
    target = datetime.fromisoformat(game_time_local)
    times = [datetime.fromisoformat(value) for value in hourly["time"]]
    index = min(range(len(times)), key=lambda idx: abs(times[idx] - target))
    temp = float(hourly["temperature_2m"][index])
    precip = int(hourly["precipitation_probability"][index])
    code = int(hourly["weather_code"][index])
    return WeatherSnapshot(
        label=weather_label(code, precip, temp),
        temperature_c=temp,
        humidity_pct=int(hourly["relative_humidity_2m"][index]),
        pressure_hpa=float(hourly["surface_pressure"][index]),
        precipitation_probability_pct=precip,
        weather_code=code,
        wind_speed_mps=float(hourly["wind_speed_10m"][index]),
        wind_direction_deg=int(hourly["wind_direction_10m"][index]),
    )


def fetch_open_meteo(latitude: float, longitude: float, game_time_local: str) -> WeatherSnapshot:
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "hourly": ",".join(
            [
                "temperature_2m",
                "relative_humidity_2m",
                "surface_pressure",
                "precipitation_probability",
                "weather_code",
                "wind_speed_10m",
                "wind_direction_10m",
            ]
        ),
        "timezone": "Asia/Seoul",
        "wind_speed_unit": "ms",
    }
    response = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=20)
    response.raise_for_status()
    return select_nearest_hour(response.json(), game_time_local)
```

- [ ] **Step 4: Implement factor calculation**

Create `pipeline/kbo_park_factors/factors.py`:

```python
from __future__ import annotations

from pydantic import BaseModel

from kbo_park_factors.stadiums import FactorSet, Stadium
from kbo_park_factors.weather import WeatherSnapshot


class FactorGroups(BaseModel):
    stadium_only: FactorSet
    weather_only: FactorSet
    combined: FactorSet
    explanations: list[str]


def calculate_factor_groups(stadium: Stadium, weather: WeatherSnapshot | None) -> FactorGroups:
    stadium_only = stadium.baseline_factors
    if weather is None or stadium.type == "dome":
        weather_only = FactorSet(hr_pct=0, xbh_pct=0, single_pct=0, runs_pct=0)
        explanation = "돔 구장이라 외부 날씨 영향 제한"
        return FactorGroups(
            stadium_only=stadium_only,
            weather_only=weather_only,
            combined=_combine(stadium_only, weather_only),
            explanations=[explanation],
        )

    hr = 0
    xbh = 0
    single = 0
    runs = 0
    explanations: list[str] = []

    if weather.temperature_c >= 28:
        hr += 4
        xbh += 1
        runs += 2
        explanations.append("따뜻한 기온이 비거리와 득점 환경을 올림")
    elif weather.temperature_c <= 12:
        hr -= 3
        xbh -= 1
        runs -= 2
        explanations.append("낮은 기온이 비거리와 득점 환경을 낮춤")

    if weather.pressure_hpa <= 1002:
        hr += 2
        runs += 1
        explanations.append("낮은 기압이 타구 비거리에 우호적")
    elif weather.pressure_hpa >= 1020:
        hr -= 2
        runs -= 1
        explanations.append("높은 기압이 타구 비거리를 누름")

    wind_alignment = _wind_alignment(stadium.orientation_deg, weather.wind_direction_deg)
    if weather.wind_speed_mps >= 3.0 and wind_alignment == "out":
        hr += 4
        xbh += 2
        runs += 2
        explanations.append("외야 방향 바람이 장타를 도움")
    elif weather.wind_speed_mps >= 3.0 and wind_alignment == "in":
        hr -= 4
        xbh -= 1
        runs -= 2
        explanations.append("홈 방향 바람이 장타를 억제")

    if weather.precipitation_probability_pct >= 50:
        hr -= 2
        single -= 1
        runs -= 1
        explanations.append("강수 가능성이 타구 질과 경기 흐름을 낮춤")

    weather_only = FactorSet(hr_pct=hr, xbh_pct=xbh, single_pct=single, runs_pct=runs)
    if not explanations:
        explanations.append("날씨 영향은 중립에 가까움")
    return FactorGroups(
        stadium_only=stadium_only,
        weather_only=weather_only,
        combined=_combine(stadium_only, weather_only),
        explanations=explanations,
    )


def _combine(stadium: FactorSet, weather: FactorSet) -> FactorSet:
    return FactorSet(
        hr_pct=stadium.hr_pct + weather.hr_pct,
        xbh_pct=stadium.xbh_pct + weather.xbh_pct,
        single_pct=stadium.single_pct + weather.single_pct,
        runs_pct=stadium.runs_pct + weather.runs_pct,
    )


def _wind_alignment(orientation_deg: int, wind_direction_deg: int) -> str:
    diff = abs((wind_direction_deg - orientation_deg + 180) % 360 - 180)
    if diff <= 45:
        return "out"
    if diff >= 135:
        return "in"
    return "cross"
```

- [ ] **Step 5: Run tests to verify they pass**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
pytest tests/test_weather.py tests/test_factors.py -v
```

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
git add pipeline/kbo_park_factors/weather.py pipeline/kbo_park_factors/factors.py tests/test_weather.py tests/test_factors.py
git commit -m "feat: add weather adapter and factor model"
```

---

### Task 4: Schedule Parser and Daily Artifact Generator

**Files:**
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/pipeline/kbo_park_factors/schedule.py`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/pipeline/kbo_park_factors/artifacts.py`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/pipeline/generate_daily_factors.py`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/tests/test_schedule.py`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/tests/test_artifacts.py`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/data/daily-factors/2026-07-07.json`

**Interfaces:**
- Consumes: `load_stadium_catalog`, `fetch_open_meteo`, `calculate_factor_groups`.
- Produces: `GameSchedule`, `DailyArtifact`, and CLI command `python pipeline/generate_daily_factors.py --date YYYY-MM-DD`.

- [ ] **Step 1: Write failing parser and artifact tests**

Create `tests/test_schedule.py`:

```python
from kbo_park_factors.schedule import parse_daily_schedule_html


def test_parse_daily_schedule_html_extracts_game():
    html = """
    <table>
      <tr><th>DATE</th><th>TYPE</th><th>TIME</th><th>GAME</th><th>LOCATION</th></tr>
      <tr><td>07.07(TUE)</td><td>REGULAR</td><td>18:30</td><td>SSG 0:0 DOOSAN</td><td>JAMSIL</td></tr>
    </table>
    """

    games = parse_daily_schedule_html(html, "2026-07-07")

    assert games[0].away_team == "SSG"
    assert games[0].home_team == "두산"
    assert games[0].stadium_id == "jamsil"
    assert games[0].start_time_local == "18:30"
```

Create `tests/test_artifacts.py`:

```python
import json
from pathlib import Path

from kbo_park_factors.artifacts import write_daily_artifact
from kbo_park_factors.factors import FactorGroups
from kbo_park_factors.stadiums import FactorSet
from kbo_park_factors.weather import WeatherSnapshot


def test_write_daily_artifact(tmp_path: Path):
    output = tmp_path / "2026-07-07.json"
    write_daily_artifact(
        output,
        date="2026-07-07",
        games=[
            {
                "game_id": "2026-07-07-SSG-DOO",
                "start_time_local": "18:30",
                "away_team": "SSG",
                "home_team": "두산",
                "stadium": {"id": "jamsil", "name_ko": "잠실야구장", "city": "서울", "type": "outdoor"},
                "weather": WeatherSnapshot(
                    label="맑음",
                    temperature_c=27.0,
                    humidity_pct=65,
                    pressure_hpa=1004,
                    precipitation_probability_pct=20,
                    weather_code=1,
                    wind_speed_mps=3.5,
                    wind_direction_deg=210,
                ),
                "factor_groups": FactorGroups(
                    stadium_only=FactorSet(hr_pct=-8, xbh_pct=3, single_pct=1, runs_pct=-2),
                    weather_only=FactorSet(hr_pct=4, xbh_pct=1, single_pct=0, runs_pct=2),
                    combined=FactorSet(hr_pct=-4, xbh_pct=4, single_pct=1, runs_pct=0),
                    explanations=["따뜻한 기온이 비거리와 득점 환경을 올림"],
                ),
                "data_status": "complete",
            }
        ],
        warnings=[],
    )

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["date"] == "2026-07-07"
    assert payload["games"][0]["factors"]["combined"]["hr_pct"] == -4
```

- [ ] **Step 2: Run tests to verify they fail**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
pytest tests/test_schedule.py tests/test_artifacts.py -v
```

Expected: FAIL with missing modules/functions.

- [ ] **Step 3: Implement schedule parser**

Create `pipeline/kbo_park_factors/schedule.py`:

```python
from __future__ import annotations

import re
from dataclasses import dataclass

import requests
from bs4 import BeautifulSoup


TEAM_MAP = {
    "DOOSAN": "두산",
    "LG": "LG",
    "SSG": "SSG",
    "KIA": "KIA",
    "LOTTE": "롯데",
    "SAMSUNG": "삼성",
    "HANWHA": "한화",
    "KIWOOM": "키움",
    "KT": "KT",
    "NC": "NC",
}

STADIUM_MAP = {
    "JAMSIL": "jamsil",
    "GOCHEOKSKY": "gocheok",
}


@dataclass(frozen=True)
class GameSchedule:
    game_id: str
    date: str
    start_time_local: str
    away_team: str
    home_team: str
    stadium_id: str
    status: str


def parse_daily_schedule_html(html: str, date: str) -> list[GameSchedule]:
    soup = BeautifulSoup(html, "html.parser")
    text_rows = [" ".join(row.stripped_strings) for row in soup.find_all("tr")]
    games: list[GameSchedule] = []
    for row in text_rows:
        time_match = re.search(r"\b(\d{2}:\d{2})\b", row)
        if not time_match:
            continue
        team_matches = list(re.finditer(r"\b(DOOSAN|LG|SSG|KIA|LOTTE|SAMSUNG|HANWHA|KIWOOM|KT|NC)\b", row))
        stadium = next((code for code in STADIUM_MAP if code in row), None)
        if len(team_matches) < 2 or stadium is None:
            continue
        away_code = team_matches[0].group(1)
        home_code = team_matches[1].group(1)
        away = TEAM_MAP[away_code]
        home = TEAM_MAP[home_code]
        game_id = f"{date}-{away_code}-{home_code}"
        games.append(
            GameSchedule(
                game_id=game_id,
                date=date,
                start_time_local=time_match.group(1),
                away_team=away,
                home_team=home,
                stadium_id=STADIUM_MAP[stadium],
                status="scheduled",
            )
        )
    return games


def fetch_kbo_daily_schedule(date: str) -> list[GameSchedule]:
    year, month, day = date.split("-")
    response = requests.get(
        "https://eng.koreabaseball.com/Schedule/DailySchedule.aspx",
        params={"date": f"{month}.{day}.{year}"},
        timeout=20,
    )
    response.raise_for_status()
    return parse_daily_schedule_html(response.text, date)
```

- [ ] **Step 4: Implement artifact writer and CLI**

Create `pipeline/kbo_park_factors/artifacts.py`:

```python
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any


def write_daily_artifact(
    output: Path,
    *,
    date: str,
    games: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    payload = {
        "date": date,
        "timezone": "Asia/Seoul",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sources": {
            "schedule": "KBO official Daily Schedule",
            "weather": "open-meteo",
            "stadiums": "local-catalog",
        },
        "warnings": warnings,
        "games": [_serialize_game(game) for game in games],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _serialize_game(game: dict[str, Any]) -> dict[str, Any]:
    weather = game["weather"]
    factors = game["factor_groups"]
    return {
        "game_id": game["game_id"],
        "start_time_local": game["start_time_local"],
        "away_team": game["away_team"],
        "home_team": game["home_team"],
        "stadium": game["stadium"],
        "weather": weather.__dict__ if weather is not None else None,
        "factors": {
            "stadium_only": factors.stadium_only.model_dump(),
            "weather_only": factors.weather_only.model_dump(),
            "combined": factors.combined.model_dump(),
        },
        "explanations": factors.explanations,
        "data_status": game["data_status"],
    }
```

Create `pipeline/generate_daily_factors.py`:

```python
from __future__ import annotations

import argparse
from pathlib import Path

from kbo_park_factors.artifacts import write_daily_artifact
from kbo_park_factors.factors import calculate_factor_groups
from kbo_park_factors.schedule import fetch_kbo_daily_schedule
from kbo_park_factors.stadiums import load_stadium_catalog
from kbo_park_factors.weather import fetch_open_meteo


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", required=True)
    parser.add_argument("--output-root", default="data/daily-factors")
    args = parser.parse_args()

    catalog = load_stadium_catalog(Path("data/stadiums/kbo-stadiums.json"))
    warnings: list[str] = []
    games = []
    schedules = fetch_kbo_daily_schedule(args.date)
    for schedule in schedules:
        stadium = catalog.get(schedule.stadium_id)
        if stadium is None:
            warnings.append(f"missing stadium metadata for {schedule.stadium_id}")
            continue
        game_time = f"{args.date}T{schedule.start_time_local}"
        weather = None
        data_status = "complete"
        try:
            weather = fetch_open_meteo(stadium.latitude, stadium.longitude, game_time)
        except Exception as exc:
            warnings.append(f"weather_missing:{schedule.game_id}:{exc}")
            data_status = "weather_missing"
        factors = calculate_factor_groups(stadium, weather)
        games.append(
            {
                "game_id": schedule.game_id,
                "start_time_local": schedule.start_time_local,
                "away_team": schedule.away_team,
                "home_team": schedule.home_team,
                "stadium": {
                    "id": stadium.id,
                    "name_ko": stadium.name_ko,
                    "city": stadium.city,
                    "type": stadium.type,
                },
                "weather": weather,
                "factor_groups": factors,
                "data_status": data_status,
            }
        )

    write_daily_artifact(Path(args.output_root) / f"{args.date}.json", date=args.date, games=games, warnings=warnings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 5: Create a sample artifact for UI development**

Create `data/daily-factors/2026-07-07.json`:

```json
{
  "date": "2026-07-07",
  "timezone": "Asia/Seoul",
  "generated_at": "2026-07-07T10:15:00+09:00",
  "sources": {
    "schedule": "sample",
    "weather": "sample",
    "stadiums": "local-catalog"
  },
  "warnings": [],
  "games": [
    {
      "game_id": "2026-07-07-SSG-DOO",
      "start_time_local": "18:30",
      "away_team": "SSG",
      "home_team": "두산",
      "stadium": { "id": "jamsil", "name_ko": "잠실야구장", "city": "서울", "type": "outdoor" },
      "weather": {
        "label": "맑음",
        "temperature_c": 27.0,
        "humidity_pct": 65,
        "pressure_hpa": 1004,
        "precipitation_probability_pct": 20,
        "weather_code": 1,
        "wind_speed_mps": 3.5,
        "wind_direction_deg": 210
      },
      "factors": {
        "stadium_only": { "hr_pct": -8, "xbh_pct": 3, "single_pct": 1, "runs_pct": -2 },
        "weather_only": { "hr_pct": 4, "xbh_pct": 1, "single_pct": 0, "runs_pct": 2 },
        "combined": { "hr_pct": -4, "xbh_pct": 4, "single_pct": 1, "runs_pct": 0 }
      },
      "explanations": ["따뜻한 기온이 비거리와 득점 환경을 올림"],
      "data_status": "complete"
    },
    {
      "game_id": "2026-07-07-LG-KIW",
      "start_time_local": "18:30",
      "away_team": "LG",
      "home_team": "키움",
      "stadium": { "id": "gocheok", "name_ko": "고척스카이돔", "city": "서울", "type": "dome" },
      "weather": null,
      "factors": {
        "stadium_only": { "hr_pct": 1, "xbh_pct": 0, "single_pct": 0, "runs_pct": 0 },
        "weather_only": { "hr_pct": 0, "xbh_pct": 0, "single_pct": 0, "runs_pct": 0 },
        "combined": { "hr_pct": 1, "xbh_pct": 0, "single_pct": 0, "runs_pct": 0 }
      },
      "explanations": ["돔 구장이라 외부 날씨 영향 제한"],
      "data_status": "complete"
    }
  ]
}
```

- [ ] **Step 6: Run tests and sample generator**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
pytest tests/test_schedule.py tests/test_artifacts.py -v
python pipeline/generate_daily_factors.py --date 2026-07-07
```

Expected: tests PASS; generator writes `data/daily-factors/2026-07-07.json`. If the live schedule has no rows, the artifact contains an empty `games` array and the command exits with code 0.

- [ ] **Step 7: Commit**

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
git add pipeline/kbo_park_factors/schedule.py pipeline/kbo_park_factors/artifacts.py pipeline/generate_daily_factors.py tests/test_schedule.py tests/test_artifacts.py data/daily-factors/2026-07-07.json
git commit -m "feat: generate daily factor artifacts"
```

---

### Task 5: Public Next.js Page

**Files:**
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/app/layout.tsx`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/app/page.tsx`
- Create: `/Users/minhyeok/workspaces/kbo-park-factors/app/globals.css`

**Interfaces:**
- Consumes: `data/daily-factors/2026-07-07.json`.
- Produces: responsive public UI with `combined`, `stadium_only`, and `weather_only` view switching through a query parameter named `view`.

- [ ] **Step 1: Create layout**

Create `app/layout.tsx`:

```tsx
import "./globals.css";
import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "KBO Park Factors",
  description: "Daily KBO stadium and weather factors"
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="ko">
      <body>{children}</body>
    </html>
  );
}
```

- [ ] **Step 2: Create page**

Create `app/page.tsx`:

```tsx
import fs from "node:fs";
import path from "node:path";

type FactorSet = {
  hr_pct: number;
  xbh_pct: number;
  single_pct: number;
  runs_pct: number;
};

type Game = {
  game_id: string;
  start_time_local: string;
  away_team: string;
  home_team: string;
  stadium: { id: string; name_ko: string; city: string; type: string };
  weather: null | {
    label: string;
    temperature_c: number;
    humidity_pct: number;
    pressure_hpa: number;
    precipitation_probability_pct: number;
    wind_speed_mps: number;
    wind_direction_deg: number;
  };
  factors: {
    stadium_only: FactorSet;
    weather_only: FactorSet;
    combined: FactorSet;
  };
  explanations: string[];
  data_status: string;
};

type DailyArtifact = {
  date: string;
  generated_at: string;
  warnings: string[];
  games: Game[];
};

const views = [
  ["combined", "통합 효과"],
  ["stadium_only", "구장만"],
  ["weather_only", "날씨만"]
] as const;

type ViewKey = (typeof views)[number][0];

function loadArtifact(): DailyArtifact {
  const filePath = path.join(process.cwd(), "data", "daily-factors", "2026-07-07.json");
  return JSON.parse(fs.readFileSync(filePath, "utf-8")) as DailyArtifact;
}

function formatPct(value: number) {
  if (value > 0) return `+${value}%`;
  return `${value}%`;
}

function valueClass(value: number) {
  if (value > 0) return "positive";
  if (value < 0) return "negative";
  return "neutral";
}

export default async function Home({
  searchParams
}: {
  searchParams: Promise<{ view?: string }>;
}) {
  const params = await searchParams;
  const requestedView = params.view;
  const view: ViewKey = requestedView === "stadium_only" || requestedView === "weather_only" ? requestedView : "combined";
  const artifact = loadArtifact();

  return (
    <main className="page">
      <header className="topbar">
        <div>
          <p className="eyebrow">KBO PARK FACTORS</p>
          <h1>{artifact.date}</h1>
          <p className="updated">Last updated {new Date(artifact.generated_at).toLocaleString("ko-KR")}</p>
        </div>
        <nav className="segments" aria-label="factor view">
          {views.map(([key, label]) => (
            <a className={view === key ? "active" : ""} href={`/?view=${key}`} key={key}>
              {label}
            </a>
          ))}
        </nav>
      </header>

      {artifact.warnings.length > 0 ? (
        <section className="warning">{artifact.warnings.join(" · ")}</section>
      ) : null}

      <section className="tableWrap">
        <table>
          <thead>
            <tr>
              <th>Game</th>
              <th>Weather</th>
              <th>HR</th>
              <th>2B/3B</th>
              <th>1B</th>
              <th>Runs</th>
            </tr>
          </thead>
          <tbody>
            {artifact.games.map((game) => {
              const factors = game.factors[view];
              return (
                <tr key={game.game_id}>
                  <td>
                    <strong>{game.away_team} @ {game.home_team}</strong>
                    <span>{game.stadium.name_ko} · {game.start_time_local}</span>
                    <small>{game.explanations[0]}</small>
                  </td>
                  <td>
                    {game.weather ? (
                      <span>{game.weather.label} · {Math.round(game.weather.temperature_c)}°C · {game.weather.wind_speed_mps}m/s</span>
                    ) : (
                      <span>{game.stadium.type === "dome" ? "돔/날씨 제한" : "날씨 미확보"}</span>
                    )}
                  </td>
                  <td className={valueClass(factors.hr_pct)}>{formatPct(factors.hr_pct)}</td>
                  <td className={valueClass(factors.xbh_pct)}>{formatPct(factors.xbh_pct)}</td>
                  <td className={valueClass(factors.single_pct)}>{formatPct(factors.single_pct)}</td>
                  <td className={valueClass(factors.runs_pct)}>{formatPct(factors.runs_pct)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </section>
    </main>
  );
}
```

- [ ] **Step 3: Create styles**

Create `app/globals.css`:

```css
:root {
  color-scheme: light;
  --bg: #f6f1e5;
  --ink: #1f2933;
  --muted: #617080;
  --line: #c8c0af;
  --brand: #1f6fd1;
  --positive: #168a3a;
  --negative: #cc3030;
  --panel: #fffaf0;
}

* {
  box-sizing: border-box;
}

body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: Arial, Helvetica, sans-serif;
}

.page {
  width: min(1040px, calc(100vw - 32px));
  margin: 0 auto;
  padding: 28px 0 48px;
}

.topbar {
  display: flex;
  align-items: end;
  justify-content: space-between;
  gap: 20px;
  border-bottom: 2px solid var(--line);
  padding-bottom: 18px;
}

.eyebrow {
  margin: 0 0 6px;
  color: var(--brand);
  font-weight: 700;
  font-size: 13px;
}

h1 {
  margin: 0;
  font-size: 36px;
}

.updated {
  margin: 8px 0 0;
  color: var(--muted);
}

.segments {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.segments a {
  border: 1px solid var(--brand);
  border-radius: 8px;
  color: var(--brand);
  font-weight: 700;
  padding: 10px 14px;
  text-decoration: none;
}

.segments a.active {
  background: var(--brand);
  color: white;
}

.warning {
  margin-top: 18px;
  padding: 12px 14px;
  border: 1px solid #d6a000;
  background: #fff4c7;
  border-radius: 8px;
}

.tableWrap {
  margin-top: 24px;
  overflow-x: auto;
  border: 1px solid var(--line);
  background: var(--panel);
}

table {
  width: 100%;
  border-collapse: collapse;
  min-width: 760px;
}

th {
  background: var(--brand);
  color: white;
  text-align: center;
  padding: 10px;
}

td {
  border-top: 1px solid var(--line);
  padding: 12px;
  text-align: center;
  font-size: 18px;
}

td:first-child,
td:nth-child(2) {
  text-align: left;
  font-size: 15px;
}

td strong,
td span,
td small {
  display: block;
}

td small {
  color: var(--muted);
  margin-top: 4px;
}

.positive {
  color: var(--positive);
  font-weight: 700;
}

.negative {
  color: var(--negative);
  font-weight: 700;
}

.neutral {
  color: var(--ink);
}

@media (max-width: 720px) {
  .topbar {
    align-items: stretch;
    flex-direction: column;
  }

  h1 {
    font-size: 30px;
  }

  .segments a {
    flex: 1 1 auto;
    text-align: center;
  }
}
```

- [ ] **Step 4: Verify frontend**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
npm run typecheck
npm run build
```

Expected: both commands pass.

- [ ] **Step 5: Start dev server**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
npm run dev
```

Expected: Next.js serves the page at `http://localhost:3000`. If port 3000 is occupied, use `npm run dev -- -p 3001`.

- [ ] **Step 6: Commit**

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
git add app/layout.tsx app/page.tsx app/globals.css
git commit -m "feat: add public park factors page"
```

---

### Task 6: Final Verification and Handoff

**Files:**
- Modify: `/Users/minhyeok/workspaces/kbo-park-factors/README.md`

**Interfaces:**
- Consumes: all previous tasks.
- Produces: verified standalone MVP and running local URL.

- [ ] **Step 1: Update README with verified workflow**

Append to `README.md`:

```markdown
## MVP Verification

```bash
pytest
npm run typecheck
npm run build
python pipeline/generate_daily_factors.py --date 2026-07-07
```

The app reads `data/daily-factors/2026-07-07.json` and renders the public factor table.
```

- [ ] **Step 2: Run full verification**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
pytest
npm run typecheck
npm run build
```

Expected: all commands pass.

- [ ] **Step 3: Check git status**

Run:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
git status --short
```

Expected: only `README.md` is modified before the final commit.

- [ ] **Step 4: Commit**

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
git add README.md
git commit -m "docs: add MVP verification workflow"
```

- [ ] **Step 5: Report local URL**

Start the dev server if it is not already running:

```bash
cd /Users/minhyeok/workspaces/kbo-park-factors
npm run dev
```

Report the local URL and the verification commands that passed.

---

## Self-Review

Spec coverage:

- Standalone project path is explicit: `/Users/minhyeok/workspaces/kbo-park-factors`.
- Public page scope is covered by Task 5.
- Python pipeline, JSON artifact, stadium catalog, weather adapter, schedule parser, and explainable model are covered by Tasks 2 through 4.
- Missing weather is handled in Task 4 by `weather_missing` and in Task 5 by visible text.
- Betting-market language is excluded by README and UI copy.

Completeness scan:

- No empty markers or incomplete implementation steps are present.
- Open implementation choices from the design are resolved for this first build: path, schedule source, weather provider, and single-root Next.js layout.

Type consistency:

- `FactorSet`, `Stadium`, `WeatherSnapshot`, and `FactorGroups` names match across tasks.
- Artifact keys use `stadium_only`, `weather_only`, and `combined` consistently.
- The frontend reads the same artifact keys written by `artifacts.py`.
