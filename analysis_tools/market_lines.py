from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import time as time_module
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import requests


BETMAN_BASE_URL = "https://www.betman.co.kr"
ODDSPORTAL_KBO_URL = "https://www.oddsportal.com/baseball/south-korea/kbo/"

BETMAN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json;charset=UTF-8",
    "Origin": BETMAN_BASE_URL,
    "Referer": f"{BETMAN_BASE_URL}/",
}

ODDSPORTAL_TEAM_MAP = {
    "Doosan Bears": "두산",
    "Hanwha Eagles": "한화",
    "KIA Tigers": "KIA",
    "Kiwoom Heroes": "키움",
    "KT Wiz Suwon": "KT",
    "LG Twins": "LG",
    "Lotte Giants": "롯데",
    "NC Dinos": "NC",
    "Samsung Lions": "삼성",
    "SSG Landers": "SSG",
}


class MarketLinesCache:
    """Persist daily market-line snapshots used by the KBO model."""

    def __init__(self, root: Path | str = Path("cache/market-lines")):
        self.root = Path(root)

    def path_for(self, game_date: str) -> Path:
        return self.root / f"{game_date}.json"

    def save(self, game_date: str, payload: dict[str, Any]) -> Path:
        path = self.path_for(game_date)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return path

    def load(self, game_date: str) -> dict[str, Any]:
        return json.loads(self.path_for(game_date).read_text(encoding="utf-8"))

    def is_fresh(self, game_date: str, ttl_minutes: int) -> bool:
        path = self.path_for(game_date)
        if not path.exists():
            return False
        age = datetime.now().astimezone() - datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        return age <= timedelta(minutes=ttl_minutes)

    def save_thresholds(self, game_date: str, payload: dict[str, Any]) -> Path:
        """Persist a final threshold snapshot without changing legacy line-cache writes."""

        from analysis_tools.model_v2.market import write_threshold_snapshot

        return write_threshold_snapshot(self.root / f"{game_date}.thresholds.json", payload)

    def load_thresholds(self, game_date: str) -> dict[str, Any]:
        from analysis_tools.model_v2.market import load_threshold_snapshot

        return load_threshold_snapshot(self.root / f"{game_date}.thresholds.json")


def extract_betman_kbo_markets(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    games: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("leagueName") != "KBO" or str(row.get("protoStatus")) != "2":
            continue

        game_key = row.get("gameKey") or _game_key_from_betman_names(row)
        home, away = _split_game_key(game_key)
        game = games.setdefault(
            game_key,
            {
                "home": home,
                "away": away,
                "betman_game_key": game_key,
                "source": "Betman",
            },
        )

        bet_name = row.get("betNm")
        if bet_name == "야구 언더오버":
            game["full_game_total"] = _betman_total_market(row, scope="full_game")
        elif bet_name == "야구 전반 언더오버":
            game["first5_total"] = _betman_total_market(row, scope="first5")

    return games


def parse_oddsportal_home_away_rows(text: str) -> dict[str, Any]:
    section = _text_before_any(text, ("My coupon", "User Predictions", "Betting Exchanges"))
    rows = []
    for match in re.finditer(r"\n(\d+\.\d{2})\s*\n(\d+\.\d{2})\s*\n(\d{2,3}\.\d)%", section):
        rows.append(
            {
                "home_odds": float(match.group(1)),
                "away_odds": float(match.group(2)),
                "payout": float(match.group(3)),
            }
        )
    if not rows:
        return {}

    best = max(rows, key=lambda row: row["payout"])
    best["favorite"] = "home" if best["home_odds"] < best["away_odds"] else "away"
    best["row_count"] = len(rows)
    return best


def parse_oddsportal_asian_handicap_rows(text: str) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    pattern = re.compile(
        r"Asian Handicap\s+([+-]\d+(?:\.\d+)?)\s*\n"
        r"(\d+)\s*\n"
        r"(\d+\.\d{2})\s*\n"
        r"(\d+\.\d{2})\s*\n"
        r"(\d{2,3}\.\d)%",
        re.MULTILINE,
    )
    for match in pattern.finditer(text):
        line = match.group(1)
        if line not in {"-1.5", "+1.5"}:
            continue
        rows[line] = {
            "line": float(line),
            "bookmakers": int(match.group(2)),
            "home_odds": float(match.group(3)),
            "away_odds": float(match.group(4)),
            "payout": float(match.group(5)),
        }
    return rows


def fetch_betman_kbo_markets(
    timeout_seconds: float = 20,
    *,
    monotonic_clock: Callable[[], float] = time_module.monotonic,
) -> tuple[dict[str, Any], dict[str, Any]]:
    deadline = _market_deadline(timeout_seconds, monotonic_clock)
    session = requests.Session()
    session.get(
        BETMAN_BASE_URL + "/",
        headers=BETMAN_HEADERS,
        timeout=_market_remaining(deadline, monotonic_clock),
    )
    _market_remaining(deadline, monotonic_clock)
    payload = {"_sbmInfo": {"_sbmInfo": {"debugMode": "false"}}}
    lottery_response = session.post(
        BETMAN_BASE_URL + "/matchinfo/inqMainGameInfo.do",
        headers=BETMAN_HEADERS,
        json=payload,
        timeout=_market_remaining(deadline, monotonic_clock),
    )
    _market_remaining(deadline, monotonic_clock)
    lottery = lottery_response.json()["currentLottery"]
    _market_remaining(deadline, monotonic_clock)
    game_payload = {
        "gmId": lottery["gmId"],
        "gmTs": lottery["gmTs"],
        "gameYear": "",
        "_sbmInfo": {"_sbmInfo": {"debugMode": "false"}},
    }
    game_response = session.post(
        BETMAN_BASE_URL + "/buyPsblGame/gameInfoInq.do",
        headers=BETMAN_HEADERS,
        json=game_payload,
        timeout=_market_remaining(deadline, monotonic_clock),
    )
    _market_remaining(deadline, monotonic_clock)
    data = game_response.json()
    _market_remaining(deadline, monotonic_clock)
    compressed = data["compSchedules"]
    rows = [dict(zip(compressed["keys"], values)) for values in compressed["datas"]]
    metadata = {
        "gm_id": lottery.get("gmId"),
        "gm_ts": lottery.get("gmTs"),
        "sale_status": lottery.get("saleStatus"),
    }
    return extract_betman_kbo_markets(rows), metadata


async def fetch_oddsportal_kbo_markets(page_url: str = ODDSPORTAL_KBO_URL) -> dict[str, dict[str, Any]]:
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1400, "height": 1000},
            user_agent=BETMAN_HEADERS["User-Agent"],
        )
        events = await _discover_oddsportal_events(context, page_url)
        semaphore = asyncio.Semaphore(3)

        async def fetch_one(event: dict[str, str]) -> dict[str, Any] | None:
            async with semaphore:
                direct = await _fetch_oddsportal_event(context, event)
                if direct:
                    return direct
                return await _fetch_oddsportal_event_from_listing(context, event, page_url)

        results = await asyncio.gather(*(fetch_one(event) for event in events))
        games = _oddsportal_results_by_game_key(results)
        for event in events:
            expected_key = _event_game_key(event)
            if expected_key in games and games[expected_key].get("asian_handicap_1_5"):
                continue
            retry = await _fetch_oddsportal_event(context, event)
            if not retry:
                retry = await _fetch_oddsportal_event_from_listing(context, event, page_url)
            if retry:
                games[retry["game_key"]] = retry
        await browser.close()
    return games


def _oddsportal_results_by_game_key(
    results: list[dict[str, Any] | None],
) -> dict[str, dict[str, Any]]:
    games: dict[str, dict[str, Any]] = {}
    for result in results:
        if not result or not result.get("moneyline"):
            continue
        game_key = result["game_key"]
        previous = games.get(game_key)
        if previous and previous["moneyline"].get("row_count", 0) >= result["moneyline"].get("row_count", 0):
            continue
        games[game_key] = result
    return games


async def _discover_oddsportal_events(context: Any, page_url: str) -> list[dict[str, str]]:
    page = await context.new_page()
    try:
        await page.goto(page_url, wait_until="domcontentloaded", timeout=45000)
        await _dismiss_cookie_prompt(page)
        await page.wait_for_timeout(2500)
        anchors = await page.eval_on_selector_all(
            "a[href]",
            """
            els => els
              .filter(a => a.href.includes('/baseball/h2h/') && a.href.includes('#'))
              .map(a => ({href: a.href, text: a.innerText}))
            """,
        )
    finally:
        await page.close()

    seen: set[str] = set()
    events: list[dict[str, str]] = []
    for anchor in anchors:
        base = _market_url(anchor["href"], "home-away")
        if base in seen:
            continue
        teams = _teams_from_anchor_text(anchor.get("text", ""))
        if not teams:
            continue
        seen.add(base)
        home, away = teams
        events.append({"url": base, "home_en": home, "away_en": away})
    return events


async def _fetch_oddsportal_event(context: Any, event: dict[str, str]) -> dict[str, Any] | None:
    page = await context.new_page()
    try:
        home_away_url = event["url"]
        await page.goto(home_away_url, wait_until="domcontentloaded", timeout=45000)
        await _dismiss_cookie_prompt(page)
        await page.wait_for_timeout(2500)
        return await _read_oddsportal_event_page(page, event)
    finally:
        await page.close()


async def _fetch_oddsportal_event_from_listing(
    context: Any,
    event: dict[str, str],
    page_url: str,
) -> dict[str, Any] | None:
    page = await context.new_page()
    try:
        await page.goto(page_url, wait_until="domcontentloaded", timeout=45000)
        await _dismiss_cookie_prompt(page)
        await page.wait_for_timeout(2500)
        row = (
            page.locator("a[href*='/baseball/h2h/']")
            .filter(has_text=event["home_en"])
            .filter(has_text=event["away_en"])
            .last
        )
        await row.click(timeout=5000)
        await page.wait_for_timeout(4500)
        return await _read_oddsportal_event_page(page, event)
    finally:
        await page.close()


async def _read_oddsportal_event_page(page: Any, event: dict[str, str]) -> dict[str, Any] | None:
    title = await page.title()
    teams = _teams_from_oddsportal_title(title) or (event["home_en"], event["away_en"])
    home, away = teams
    moneyline_text = await page.locator("body").inner_text(timeout=10000)
    moneyline = parse_oddsportal_home_away_rows(moneyline_text)
    if not moneyline:
        return None

    await page.get_by_test_id("bet-types-nav").get_by_text(
        "Asian Handicap", exact=True
    ).click(timeout=5000)
    await page.wait_for_timeout(3000)
    handicap_text = await page.locator("body").inner_text(timeout=10000)
    asian_handicap_1_5 = parse_oddsportal_asian_handicap_rows(handicap_text)

    home_kr = ODDSPORTAL_TEAM_MAP.get(home, home)
    away_kr = ODDSPORTAL_TEAM_MAP.get(away, away)
    return {
        "home": home_kr,
        "away": away_kr,
        "game_key": f"{home_kr}:{away_kr}",
        "source": "OddsPortal",
        "url": page.url,
        "moneyline": moneyline,
        "asian_handicap_1_5": asian_handicap_1_5,
    }


async def _dismiss_cookie_prompt(page: Any) -> None:
    for label in ("Reject All", "I Accept"):
        try:
            await page.get_by_text(label, exact=True).click(timeout=1200)
            return
        except Exception:
            continue


def _market_url(url: str, market: str) -> str:
    if "#" not in url:
        return url
    base, fragment = url.split("#", 1)
    event_id = fragment.split(":", 1)[0]
    return f"{base}#{event_id}:{market};1"


def _teams_from_oddsportal_title(title: str) -> tuple[str, str] | None:
    match = re.match(r"(.+?)\s+vs\s+(.+?)\s+\|\s+KBO", title)
    if not match:
        return None
    return match.group(1).strip(), match.group(2).strip()


def _teams_from_anchor_text(text: str) -> tuple[str, str] | None:
    parts = [part.strip() for part in text.splitlines() if part.strip()]
    if "–" not in parts:
        return None
    dash_index = parts.index("–")
    if dash_index == 0 or dash_index + 1 >= len(parts):
        return None
    return parts[dash_index - 1], parts[dash_index + 1]


def _event_game_key(event: dict[str, str]) -> str:
    home = ODDSPORTAL_TEAM_MAP.get(event["home_en"], event["home_en"])
    away = ODDSPORTAL_TEAM_MAP.get(event["away_en"], event["away_en"])
    return f"{home}:{away}"


def build_market_lines_snapshot(
    game_date: str,
    *,
    timeout_seconds: float | None = None,
    monotonic_clock: Callable[[], float] = time_module.monotonic,
) -> dict[str, Any]:
    deadline = _market_deadline(timeout_seconds, monotonic_clock)
    fetched_at = datetime.now().astimezone().isoformat(timespec="seconds")
    if deadline is None:
        betman_games, betman_meta = fetch_betman_kbo_markets()
        oddsportal_games = asyncio.run(fetch_oddsportal_kbo_markets())
    else:
        betman_games, betman_meta = fetch_betman_kbo_markets(
            timeout_seconds=_market_remaining(
                deadline, monotonic_clock
            )
        )
        remaining = _market_remaining(deadline, monotonic_clock)
        try:
            oddsportal_games = asyncio.run(
                asyncio.wait_for(
                    fetch_oddsportal_kbo_markets(),
                    timeout=remaining,
                )
            )
        except TimeoutError as error:
            raise TimeoutError(
                "market refresh deadline exceeded"
            ) from error
        _market_remaining(deadline, monotonic_clock)

    games: dict[str, dict[str, Any]] = {}
    for game_key, markets in betman_games.items():
        games.setdefault(game_key, {"home": markets["home"], "away": markets["away"]})
        games[game_key]["betman"] = markets
    for game_key, markets in oddsportal_games.items():
        games.setdefault(game_key, {"home": markets["home"], "away": markets["away"]})
        games[game_key]["oddsportal"] = markets

    return {
        "metadata": {
            "date": game_date,
            "fetched_at": fetched_at,
            "betman": betman_meta,
            "oddsportal_page": ODDSPORTAL_KBO_URL,
            "usage_rule": (
                "Betman only for full-game and first-five totals; "
                "OddsPortal only for moneyline and full-game 1.5 Asian handicap."
            ),
        },
        "games": dict(sorted(games.items())),
    }


def fetch_or_load_market_lines(
    *,
    game_date: str,
    cache_root: Path | str = Path("cache/market-lines"),
    refresh: bool = False,
    ttl_minutes: int = 10,
    timeout_seconds: float | None = None,
    monotonic_clock: Callable[[], float] = time_module.monotonic,
) -> tuple[dict[str, Any], Path, bool]:
    cache = MarketLinesCache(cache_root)
    if not refresh and cache.is_fresh(game_date, ttl_minutes):
        return cache.load(game_date), cache.path_for(game_date), True

    snapshot = build_market_lines_snapshot(
        game_date,
        timeout_seconds=timeout_seconds,
        monotonic_clock=monotonic_clock,
    )
    path = cache.save(game_date, snapshot)
    return snapshot, path, False


def _market_deadline(
    timeout_seconds: float | None,
    clock: Callable[[], float],
) -> float | None:
    if timeout_seconds is None:
        return None
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(float(timeout_seconds))
        or float(timeout_seconds) <= 0
    ):
        raise ValueError("market timeout must be positive")
    return clock() + float(timeout_seconds)


def _market_remaining(
    deadline: float,
    clock: Callable[[], float],
) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError("market refresh deadline exceeded")
    return remaining


def _betman_total_market(row: dict[str, Any], *, scope: str) -> dict[str, Any]:
    return {
        "scope": scope,
        "market": row.get("betNm"),
        "line": float(row.get("winHandi")),
        "under_odds": float(row.get("winAllot")),
        "over_odds": float(row.get("loseAllot")),
        "source": "Betman",
    }


def _split_game_key(game_key: str) -> tuple[str, str]:
    if ":" in game_key:
        home, away = game_key.split(":", 1)
        return home, away
    return game_key, ""


def _game_key_from_betman_names(row: dict[str, Any]) -> str:
    return f"{_short_betman_team(row.get('homeName'))}:{_short_betman_team(row.get('awayName'))}"


def _short_betman_team(name: str | None) -> str:
    if not name:
        return ""
    for short in ("KIA", "NC", "KT", "LG", "SSG", "키움", "롯데", "두산", "한화", "삼성"):
        if short in name:
            return short
    return name.split()[0]


def _text_before_any(text: str, markers: tuple[str, ...]) -> str:
    end = len(text)
    for marker in markers:
        index = text.find(marker)
        if index != -1:
            end = min(end, index)
    return text[:end]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch and cache KBO market lines.")
    parser.add_argument("--root", default="cache/market-lines", help="cache root directory")
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch = subparsers.add_parser("fetch", help="fetch Betman and OddsPortal market lines")
    fetch.add_argument("--date", required=True, help="game date, e.g. 2026-06-25")
    fetch.add_argument("--refresh", action="store_true", help="ignore a fresh cache and refetch")
    fetch.add_argument("--ttl-minutes", type=int, default=10)

    show = subparsers.add_parser("show", help="print cached market lines")
    show.add_argument("--date", required=True)

    thresholds = subparsers.add_parser("build-thresholds", help="freeze exact threshold products from a cached line snapshot")
    thresholds.add_argument("--date", required=True)
    thresholds.add_argument("--game-id")
    thresholds.add_argument("--output", type=Path)
    thresholds.add_argument("--totocan", type=Path)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cache = MarketLinesCache(args.root)

    if args.command == "fetch":
        snapshot, path, cache_hit = fetch_or_load_market_lines(
            game_date=args.date,
            cache_root=args.root,
            refresh=args.refresh,
            ttl_minutes=args.ttl_minutes,
        )
        print(
            json.dumps(
                {
                    "cache_hit": cache_hit,
                    "path": str(path),
                    "snapshot": snapshot,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.command == "show":
        print(json.dumps(cache.load(args.date), ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.command == "build-thresholds":
        from analysis_tools.model_v2.market import build_threshold_snapshot, write_threshold_snapshot

        try:
            market_snapshot = cache.load(args.date)
            manual = json.loads(args.totocan.read_text(encoding="utf-8")) if args.totocan else None
            payload = build_threshold_snapshot(
                market_snapshot,
                game_id=args.game_id,
                manual_totocan=manual,
            )
            output = args.output or cache.root / f"{args.date}.thresholds.json"
            path = write_threshold_snapshot(output, payload)
        except (OSError, json.JSONDecodeError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps({"output": str(path), "thresholds": payload["thresholds"]}, ensure_ascii=False, sort_keys=True))
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
