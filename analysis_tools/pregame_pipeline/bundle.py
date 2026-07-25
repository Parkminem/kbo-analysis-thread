"""Date-independent construction of immutable V2 pregame input bundles."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from .bullpen import build_bullpen_ledger, build_team_bullpen_profile, merge_role_evidence
from .contracts import CanonicalGame, CanonicalPlayer, CanonicalSlate, SourceRecord
from .market_authority import validate_market_authority
from .prepared_cache import canonical_json_bytes
from .response import PlayerResponse


KST = timezone(timedelta(hours=9))
PARKS = {
    "광주 KIA 챔피언스필드": {"venue_id": "GWANGJU", "roof_state": "open"},
    "서울 잠실야구장": {"venue_id": "JAMSIL", "roof_state": "open"},
    "부산 사직야구장": {"venue_id": "SAJIK", "roof_state": "open"},
    "서울 고척스카이돔": {"venue_id": "GOCHEOK", "roof_state": "closed"},
}
PITCH_TYPES = {
    "FAST": "포심", "TWOS": "투심", "SINK": "싱커", "SLID": "슬라이더",
    "SWEE": "스위퍼", "CUTT": "커터", "CHUP": "체인지업", "FORK": "포크",
    "CURV": "커브",
}
PITCH_NAMES = {
    "포심": "fastball", "투심": "two_seam", "싱커": "sinker", "슬라이더": "slider",
    "스위퍼": "sweeper", "커터": "cutter", "체인지업": "changeup", "포크": "forkball",
    "커브": "curveball",
}
EXPECTED_PA = (4.73, 4.56, 4.39, 4.22, 4.05, 3.88, 3.71, 3.54, 3.37)
LEAGUE = {
    "obp": 0.330, "bb_rate": 0.085, "contact_rate": 0.740,
    "slg": 0.410, "iso": 0.160, "xbh_rate": 0.075, "hr_rate": 0.030,
    "speed": 0.500, "gdp_rate": 0.045, "cs_rate": 0.055,
    "runner_out_rate": 0.020,
}


@dataclass(frozen=True)
class FrozenBundleInputs:
    final_slate: CanonicalSlate
    hitter_profiles: dict[str, dict[str, Any]]
    starter_profiles: dict[str, dict[str, Any]]
    bullpen_profiles: dict[str, dict[str, Any]]
    batting_cycles: dict[str, dict[str, Any]]
    visual_responses: dict[str, PlayerResponse]
    contexts: dict[str, dict[str, Any]]
    thresholds: dict[str, dict[str, Any]]
    source_records: tuple[SourceRecord, ...]
    fitted_path: Path
    market_authority: dict[str, dict[str, Any]] | None = None


@dataclass(frozen=True)
class FrozenBundle:
    root: Path
    manifest_path: Path
    frozen_input_hash: str
    game_count: int


def innings_to_outs(value: str | float | int) -> int:
    text = str(value)
    whole, dot, fraction = text.partition(".")
    partial = int(fraction or "0") if dot else 0
    if partial not in (0, 1, 2):
        raise ValueError(f"invalid baseball innings: {value}")
    return int(whole) * 3 + partial


def stabilize_rate(observed: float, opportunities: int, prior: float, strength: int = 40) -> float:
    if opportunities < 0 or strength <= 0:
        raise ValueError("opportunities and strength are invalid")
    value = (float(observed) * opportunities + prior * strength) / (opportunities + strength)
    return max(0.0, min(1.0, value))


def choose_statiz_row(rows: list[dict[str, Any]], name: str, team_id: str, position: str) -> dict[str, Any]:
    matches = [row for row in rows if row.get("name") == name]
    if not matches:
        raise KeyError(f"Statiz row unavailable: {team_id} {name}")
    if len(matches) == 1:
        return matches[0]
    if name == "박건우" and team_id == "NC":
        return next(row for row in matches if row.get("position") != "C")
    if name == "박건우" and team_id == "LT":
        return next(row for row in matches if row.get("position") == "C")
    exact = [row for row in matches if row.get("position") == position]
    return exact[0] if len(exact) == 1 else max(matches, key=lambda row: int(row.get("PA", 0)))


def _raw_rate(numerator: float, denominator: float, default: float) -> float:
    return default if denominator <= 0 else max(0.0, min(1.0, numerator / denominator))


def _hitter_profile(row: dict[str, Any], lineup_row: dict[str, Any], *, source: str = "Statiz") -> dict[str, Any]:
    pa = int(row["PA"])
    attempts = int(row["SB"]) + int(row["CS"])
    observed = {
        "obp": float(row["OBP"]),
        "bb_rate": _raw_rate(row["BB"], pa, LEAGUE["bb_rate"]),
        "contact_rate": 1.0 - _raw_rate(row["SO"], pa, 1.0 - LEAGUE["contact_rate"]),
        "slg": float(row["SLG"]),
        "iso": max(0.0, float(row["SLG"]) - float(row["AVG"])),
        "xbh_rate": _raw_rate(row["2B"] + row["3B"] + row["HR"], pa, LEAGUE["xbh_rate"]),
        "hr_rate": _raw_rate(row["HR"], pa, LEAGUE["hr_rate"]),
        "speed": max(0.0, min(1.0, 0.5 + 4.0 * (row["SB"] - row["CS"]) / max(1, pa))),
        "gdp_rate": _raw_rate(row["GDP"], pa, LEAGUE["gdp_rate"]),
        "cs_rate": _raw_rate(row["CS"], attempts, LEAGUE["cs_rate"]),
        "runner_out_rate": _raw_rate(row["CS"], pa, LEAGUE["runner_out_rate"]),
    }
    stabilized = {field: stabilize_rate(value, pa if field != "cs_rate" else attempts, LEAGUE[field]) for field, value in observed.items()}
    return {"team_id": lineup_row["team_id"], "player_id": lineup_row["player_id"], "name": lineup_row["name"], "slot": lineup_row["slot"], "expected_pa": EXPECTED_PA[lineup_row["slot"] - 1], "observed_pa": pa, "source": source, "stabilization": {"method": "beta-style league mean shrinkage", "prior_opportunities": 40}, **stabilized}


def normalize_starter_profile(
    raw: dict[str, Any],
    identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize raw or prepared starter evidence to one dual-mix contract."""

    identity = identity or {}
    if "currentSeasonStats" in raw:
        stats = raw["currentSeasonStats"]
        outs = innings_to_outs(stats["inn"])
        walks_hbp = int(stats["bb"]) + int(stats.get("hp", 0))
        batters_faced = outs + int(stats["hit"]) + walks_hbp
        profile = {
            "starter_id": identity["player_id"],
            "player_id": identity["player_id"],
            "team_id": identity["team_id"],
            "name": identity["name"],
            "handedness": identity["handedness"],
            "role": (
                "established_starter"
                if int(stats["gameCount"]) >= 4
                else "unknown_starter"
            ),
            "appearances": int(stats["gameCount"]),
            "outs": outs,
            "batters_faced": batters_faced,
            "hits": int(stats["hit"]),
            "walks_hbp": walks_hbp,
            "home_runs": int(stats["hr"]),
            "strikeouts": int(stats["kk"]),
            "runs": int(stats["r"]),
            "pitch_mix_opportunities": batters_faced,
            "source_as_of": str(stats.get("gday", "")),
            "batters_faced_derivation": (
                "outs + hits + walks + hit_by_pitch; "
                "ROE and interference unavailable"
            ),
        }
        pitch_mix = [
            {
                "pitch_type": PITCH_NAMES.get(
                    PITCH_TYPES.get(item["type"], item["type"]),
                    item["type"],
                ),
                "usage": float(item["pit_rt"]) / 100.0,
                "velocity_kph": float(item["speed"]),
            }
            for item in raw.get("currentPitKindStats", [])
        ]
    else:
        profile = dict(raw)
        for key, value in (
            ("starter_id", identity.get("player_id")),
            ("player_id", identity.get("player_id")),
            ("team_id", identity.get("team_id")),
            ("name", identity.get("name")),
            ("handedness", identity.get("handedness")),
        ):
            if value is not None:
                profile.setdefault(key, value)
        pitch_mix = profile.get("full_pitch_mix", profile.get("pitch_mix"))

    if not isinstance(pitch_mix, list) or not pitch_mix:
        raise ValueError("starter full pitch mix is unavailable")
    full_pitch_mix = []
    for row in pitch_mix:
        normalized = {
            "pitch_type": str(row["pitch_type"]),
            "usage": float(row["usage"]),
        }
        if row.get("velocity_kph") is not None:
            normalized["velocity_kph"] = float(row["velocity_kph"])
        full_pitch_mix.append(normalized)
    velocity_mix = profile.get(
        "top3_velocity_mix", profile.get("top_three_velocity_mix")
    )
    if velocity_mix is None:
        velocity_mix = sorted(
            full_pitch_mix,
            key=lambda row: (-row["usage"], row["pitch_type"]),
        )[:3]
    if not isinstance(velocity_mix, list) or not velocity_mix:
        raise ValueError("starter top-three velocity mix is unavailable")
    top3_velocity_mix = []
    for row in velocity_mix[:3]:
        normalized = {
            "pitch_type": str(row["pitch_type"]),
            "usage": float(row["usage"]),
        }
        if row.get("velocity_kph") is not None:
            normalized["velocity_kph"] = float(row["velocity_kph"])
        top3_velocity_mix.append(normalized)
    profile["pitch_mix"] = full_pitch_mix
    profile["full_pitch_mix"] = full_pitch_mix
    profile["top3_velocity_mix"] = top3_velocity_mix
    profile.pop("top_three_velocity_mix", None)
    return profile


def _cycle_scope(cycle: dict[str, Any], team_id: str) -> dict[str, Any]:
    windows = {"30d": "30day", "1w": "7day", "3d": "3day"}

    def values(raw: dict[str, Any]) -> dict[str, Any]:
        counts = raw["raw"]
        pa = int(counts["AB"] + counts["BB"] + counts["HBP"] + counts["SF"])
        return {"traffic": {"rate": float(raw["OBP"]), "opportunities": pa}, "damage": {"rate": float(raw["SLG"]), "opportunities": pa}}

    return {"team_id": team_id, "overall": {"season": values(cycle["season"]), "windows": {target: values(cycle[source]) for source, target in windows.items()}}, "source_as_of": str(cycle.get("source_as_of", cycle.get("as_of", "")))}


def index_naver_pitcher_history(paths: list[Path], target_date: str) -> dict[str, dict[str, Any]]:
    cutoff = date.fromisoformat(target_date)
    ledger = build_bullpen_ledger(paths, season=cutoff.year, cutoff=cutoff)
    history = {}
    for player_id, sample in ledger["pitchers"].items():
        history[player_id] = {
            "name": sample["name"], "appearances": sample["appearances"],
            "save_opportunities": sample["saves"], "era": sample["season_era"],
            "source_date": sample["source_date"],
            "recent_appearances": sorted(({"days_ago": (cutoff - date.fromisoformat(row["game_date"])).days, "pitches": row["pitches"], "runs": row["runs"]} for row in sample["recent_appearances"]), key=lambda row: row["days_ago"]),
        }
    return history


def _tier_code(value: Any) -> str:
    text = str(value or "").strip()
    return "S" if text.startswith("S") else "A" if text.startswith("A") else "B" if text.startswith("B") else "non_core"


def _legacy_history_ledger(*, team_id, current_roster, history, target_day):
    pitchers = {}
    for roster_row in current_roster:
        player_id = roster_row["player_id"]
        sample = history.get(player_id, {})
        pitchers[player_id] = {
            "name": str(sample.get("name", roster_row["name"])), "team_id": team_id,
            "appearances": sample.get("appearances"), "saves": sample.get("save_opportunities"),
            "holds": sample.get("holds"), "season_era": sample.get("era"), "source_tier": "non_core",
            "source_date": sample.get("source_date"),
            "recent_appearances": [{"game_date": (target_day - timedelta(days=int(row["days_ago"]))).isoformat(), "game_id": f"legacy-{player_id}-{index}", "pitches": row.get("pitches"), "runs": row.get("runs")} for index, row in enumerate(sample.get("recent_appearances", ()))],
            "consecutive_days": 0,
        }
    previous = (target_day - timedelta(days=1)).isoformat()
    return {"schema_version": "bullpen-ledger.v1", "season": target_day.year, "through_date": previous, "processed_game_ids": [], "source_notes": {"adapter": "legacy_pitcher_history"}, "teams": {team_id: {"latest_roster_player_ids": [row["player_id"] for row in current_roster], "roster_game_date": previous}}, "pitchers": pitchers}


def build_bullpen_profile(team_name, team_id, context, preview_team, history, role_history, target_date):
    target_day = date.fromisoformat(target_date)
    current_roster = [{"player_id": str(row["playerCode"]), "name": str(row["playerName"])} for row in preview_team.get("pitcherBullpen", [])]
    ledger = history if history.get("schema_version") == "bullpen-ledger.v1" else _legacy_history_ledger(team_id=team_id, current_roster=current_roster, history=history, target_day=target_day)
    profile = build_team_bullpen_profile(team_id=team_id, current_roster=current_roster, ledger=merge_role_evidence(ledger, role_history), effective_date=target_day - timedelta(days=1))
    relievers = []
    for row in profile["relievers"]:
        sample = ledger["pitchers"][row["player_id"]]
        appearances, saves, holds = row["appearances"], row["save_opportunities"], row["holds"]
        relievers.append({"player_id": row["player_id"], "name": row["name"], "role_tier": row["role_tier"], "source_tier": row["source_tier"], "holds": holds, "component_quality": 0.8 if row["role_tier"] == "core" else 0.7 if row["role_tier"] == "bridge" else 0.5, "appearances": appearances, "high_leverage_appearances": min(appearances, saves + holds) if appearances is not None and saves is not None and holds is not None else None, "save_opportunities": saves, "recent_appearances": sorted(({"days_ago": (target_day - date.fromisoformat(item["game_date"])).days, "pitches": item["pitches"], "runs": item["runs"]} for item in row["recent_appearances"]), key=lambda item: item["days_ago"]), "season_era": row["season_era"], "season_source_date": sample.get("source_date")})
    return {"team_id": team_id, "source_status": context["bullpen"]["status"], "effective_date": datetime.combine(target_day - timedelta(days=1), datetime.max.time().replace(microsecond=0), tzinfo=KST).isoformat(), "season_profile_coverage": sum(row["appearances"] is not None for row in relievers), "roster_size": len(relievers), "relievers": relievers}


def _bullpen_role_history(payload: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    result = {}
    for team_name, team in payload.get("teams", {}).items():
        roles = {}
        for key in sorted(team):
            if key.startswith("usage_"):
                for row in team[key]:
                    player_id = str(row.get("code", row.get("pcode", row.get("playerCode", row.get("player_id", ""))))).strip()
                    if player_id:
                        roles[player_id] = {"tier": _tier_code(row.get("tier")), "holds": row.get("hld")}
        result[team_name] = roles
    return result


def build_game_context_bundle(strict: dict[str, Any], legacy: dict[str, Any], factors: dict[str, Any]) -> dict[str, Any]:
    legacy_games = {row["game_id"]: row for row in legacy["games"]}
    games = []
    for game in strict["games"]:
        park_name = legacy_games[game["game_id"]]["park"]
        park = PARKS[park_name]
        factor = factors["venues"][park["venue_id"]]
        games.append({"schema_version": "game-context.v1", "game_id": game["game_id"], "away_team_id": game["away_team_id"], "home_team_id": game["home_team_id"], "context": {"venue_id": park["venue_id"], "roof_state": park["roof_state"], "first_pitch": game["scheduled_first_pitch"], "park_factor": {"version": factors.get("version", "park-factor"), "effective_at": factors["effective_at"], "traffic_multiplier": factor["traffic_multiplier"], "xbh_multiplier": factor["xbh_multiplier"], "hr_multiplier": factor["hr_multiplier"]}, "source_timestamps": {"park_factor": factors["effective_at"]}, "source_hashes": [factors["content_hash"]]}})
    return {"schema_version": "game-context-bundle.v1", "method": "source-backed venue rates", "games": games}


def excluded_visual_names(payload: dict[str, Any]) -> set[str]:
    return {row["name"] for team in payload.get("teams", {}).values() for row in team.get("excluded_samples", []) if row.get("name")}


def build_frozen_bundle(
    inputs: FrozenBundleInputs,
    output_root: Path,
    *,
    clock=None,
) -> FrozenBundle:
    _validate_inputs(inputs)
    frozen_at = (clock or (lambda: datetime.now(KST)))()
    _validate_freeze_time(inputs.final_slate, frozen_at)
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    payloads = _bundle_payloads(inputs, generated_at=frozen_at)
    file_hashes = {}
    for filename, payload in payloads.items():
        data = canonical_json_bytes(payload)
        (root / filename).write_bytes(data)
        file_hashes[filename] = _hash_bytes(data)
    frozen_input_hash = _frozen_input_hash(file_hashes)
    fitted_bytes = Path(inputs.fitted_path).read_bytes()
    manifest = {
        "schema_version": "live-source-manifest.v1",
        "game_date": inputs.final_slate.game_date.isoformat(),
        "phase": "FINAL",
        "generated_at": frozen_at.isoformat(),
        "final_snapshot_source_id": "final",
        "fitted_contract": _fitted_contract(fitted_bytes),
        "sources": _manifest_sources(inputs, file_hashes),
    }
    manifest_bytes = canonical_json_bytes(manifest)
    (root / "manifest.json").write_bytes(manifest_bytes)
    all_hashes = {**file_hashes, "manifest.json": _hash_bytes(manifest_bytes)}
    (root / "SHA256SUMS").write_text("".join(f"{value.removeprefix('sha256:')}  {name}\n" for name, value in sorted(all_hashes.items())), encoding="ascii")
    return FrozenBundle(root, root / "manifest.json", frozen_input_hash, len(inputs.final_slate.games))


def _validate_inputs(inputs: FrozenBundleInputs) -> None:
    if inputs.final_slate.phase != "FINAL":
        raise ValueError("frozen bundles require a FINAL slate")
    if inputs.final_slate.captured_at.tzinfo is None:
        raise ValueError("final slate capture time must be timezone-aware")
    if not Path(inputs.fitted_path).is_file():
        raise ValueError("fitted artifact is unavailable")
    if len({game.game_id for game in inputs.final_slate.games}) != len(inputs.final_slate.games):
        raise ValueError("final slate game IDs must be unique")
    if inputs.market_authority is not None:
        for game in inputs.final_slate.games:
            try:
                thresholds = inputs.thresholds[game.game_id]
                authority = inputs.market_authority[game.game_id]
            except KeyError as error:
                raise ValueError(
                    f"market authority unavailable: {game.game_id}"
                ) from error
            validate_market_authority(
                thresholds,
                authority,
                game_id=game.game_id,
                away_team_id=game.away.team_id,
                home_team_id=game.home.team_id,
            )


def _validate_freeze_time(slate: CanonicalSlate, frozen_at: datetime) -> None:
    if not isinstance(frozen_at, datetime) or frozen_at.utcoffset() is None:
        raise ValueError("freeze time must be timezone-aware")
    if any(
        frozen_at >= game.scheduled_first_pitch
        for game in slate.games
    ):
        raise ValueError(
            "freeze time must be strictly before first pitch"
        )


def _bundle_payloads(
    inputs: FrozenBundleInputs, *, generated_at: datetime
) -> dict[str, Any]:
    games = tuple(inputs.final_slate.games)
    game_date = inputs.final_slate.game_date.isoformat()
    payloads = {
        "final-snapshot.json": _final_snapshot(
            inputs.final_slate, generated_at
        ),
        "baseball-evidence.json": {"schema_version": "baseball-evidence-bundle.v1", "game_date": game_date, "games": [_evidence_game(game, inputs) for game in games]},
        "visual-response.json": {"schema_version": "visual-response-bundle.v1", "game_date": game_date, "games": [_visual_game(game, inputs) for game in games]},
        "game-context.json": {"schema_version": "game-context-bundle.v1", "game_date": game_date, "games": [_context_game(game, inputs) for game in games]},
        "thresholds.json": {"schema_version": "market-thresholds-bundle.v1", "game_date": game_date, "games": [_threshold_game(game, inputs) for game in games]},
    }
    source_kinds = {
        "final-snapshot.json": "final",
        "baseball-evidence.json": "baseball-evidence",
        "visual-response.json": "visual-response",
        "game-context.json": "game-context",
        "thresholds.json": "market-thresholds",
    }
    records = _component_source_records(inputs.source_records)
    for filename, source_kind in source_kinds.items():
        selected = records.get(source_kind, ())
        if not selected:
            raise ValueError(
                f"source record unavailable: {source_kind}"
            )
        payloads[filename]["source_provenance"] = {
            "selected_sources": [
                _source_provenance(record) for record in selected
            ]
        }
    return payloads


def _final_snapshot(
    slate: CanonicalSlate, generated_at: datetime
) -> dict[str, Any]:
    return {"schema_version": "kbo-pregame-snapshot.v1", "game_date": slate.game_date.isoformat(), "phase": "FINAL", "generated_at": generated_at.isoformat(), "games": [_snapshot_game(game, slate.captured_at) for game in slate.games]}


def _snapshot_game(game: CanonicalGame, captured_at: datetime) -> dict[str, Any]:
    return {"game_id": game.game_id, "game_date": game.scheduled_first_pitch.date().isoformat() if game.scheduled_first_pitch else captured_at.date().isoformat(), "scheduled_first_pitch": _timestamp(game.scheduled_first_pitch, "scheduled first pitch"), "source_captured_at": captured_at.isoformat(), "away_team_id": game.away.team_id, "home_team_id": game.home.team_id, "venue_id": game.venue, "away_starter": _starter_identity(game.away_starter, game.away.team_id), "home_starter": _starter_identity(game.home_starter, game.home.team_id), "away_lineup": _lineup(game.away), "home_lineup": _lineup(game.home), "referenced_source_ids": ["baseball-evidence", "visual-response", "game-context", "market-thresholds"]}


def _evidence_game(game: CanonicalGame, inputs: FrozenBundleInputs) -> dict[str, Any]:
    return {"schema_version": "baseball-evidence.v1", "game_id": game.game_id, "away_team_id": game.away.team_id, "home_team_id": game.home.team_id, "away": _team_evidence(game.away, game.away_starter, inputs), "home": _team_evidence(game.home, game.home_starter, inputs)}


def _team_evidence(team, starter, inputs):
    profiles = []
    for player in team.players:
        try:
            profile = dict(inputs.hitter_profiles[player.player_id])
        except KeyError as error:
            raise ValueError(f"hitter profile unavailable: {player.player_id}") from error
        profile.update({"team_id": team.team_id, "player_id": player.player_id, "name": player.name, "slot": player.slot})
        profiles.append(profile)
    try:
        starter_profile = normalize_starter_profile(
            dict(inputs.starter_profiles[starter.player_id]),
            {
                "player_id": starter.player_id,
                "team_id": team.team_id,
                "name": starter.name,
                "handedness": starter.hand,
            },
        )
        bullpen = dict(inputs.bullpen_profiles[team.team_id])
        cycle = dict(inputs.batting_cycles[team.team_id])
    except KeyError as error:
        raise ValueError(f"team evidence unavailable: {team.team_id}") from error
    starter_profile.setdefault("starter_id", starter.player_id)
    starter_profile.setdefault("player_id", starter.player_id)
    starter_profile.setdefault("team_id", team.team_id)
    starter_profile.setdefault("name", starter.name)
    starter_profile.setdefault("handedness", starter.hand)
    return {"hitters": {"team_id": team.team_id, "players": profiles}, "starter": {"identity": _starter_identity(starter, team.team_id), "profile": starter_profile}, "bullpen": bullpen, "batting_cycle": cycle}


def _visual_game(game, inputs):
    return {"schema_version": "visual-response.v1", "game_id": game.game_id, "away_team_id": game.away.team_id, "home_team_id": game.home.team_id, "away": _visual_team(game.away, inputs), "home": _visual_team(game.home, inputs)}


def _visual_team(team, inputs):
    players = []
    for player in team.players:
        response = inputs.visual_responses.get(player.player_id)
        if response is not None:
            players.append(
                {
                    "player_id": response.player_id,
                    "source_player_code": response.player_id,
                    "pitch_avg": response.pitch_avg,
                    "velocity_avg": response.velocity_avg,
                    "pitch_opportunities": response.pitch_opportunities,
                    "velocity_opportunities": (
                        response.velocity_opportunities
                    ),
                }
            )
    return {"team_id": team.team_id, "players": players}


def _context_game(game, inputs):
    raw = dict(inputs.contexts.get(game.game_id, {}))
    first_pitch = _timestamp(game.scheduled_first_pitch, "scheduled first pitch")
    raw.setdefault("venue_id", game.venue or "unknown")
    raw.setdefault("roof_state", "unknown")
    raw["first_pitch"] = raw.get("first_pitch", first_pitch)
    evidence = {key: raw[key] for key in ("defense", "catcher") if key in raw}
    defense_estimate = _context_estimate(
        raw, evidence_key="defense", target_key="defense_estimate"
    )
    catcher_estimate = _context_estimate(
        raw,
        evidence_key="catcher",
        target_key="catcher_control_estimate",
    )
    if defense_estimate is not None:
        raw["defense_estimate"] = defense_estimate
    if catcher_estimate is not None:
        raw["catcher_control_estimate"] = catcher_estimate
    missing = [
        key
        for key, value in (
            ("park_factor", raw.get("park_factor")),
            ("weather", raw.get("weather")),
            ("defense", defense_estimate),
            ("catcher", catcher_estimate),
        )
        if value is None
    ]
    context = {key: value for key, value in raw.items() if key in {"venue_id", "roof_state", "first_pitch", "park_factor", "weather", "defense_estimate", "catcher_control_estimate", "source_timestamps", "source_hashes"}}
    return {"schema_version": "game-context.v1", "game_id": game.game_id, "away_team_id": game.away.team_id, "home_team_id": game.home.team_id, "context": context, "context_evidence": evidence, "data_quality": {"missing_context": missing}}


def _threshold_game(game, inputs):
    try:
        thresholds = dict(inputs.thresholds[game.game_id])
    except KeyError as error:
        raise ValueError(f"market thresholds unavailable: {game.game_id}") from error
    result = {"schema_version": "market-thresholds.v1", "game_id": game.game_id, "away_team_id": game.away.team_id, "home_team_id": game.home.team_id, "thresholds": thresholds}
    if inputs.market_authority is not None:
        try:
            provenance = dict(inputs.market_authority[game.game_id])
        except KeyError as error:
            raise ValueError(
                f"market authority unavailable: {game.game_id}"
            ) from error
        validate_market_authority(
            thresholds,
            provenance,
            game_id=game.game_id,
            away_team_id=game.away.team_id,
            home_team_id=game.home.team_id,
        )
        result["provenance"] = provenance
    return result


def _manifest_sources(inputs, file_hashes):
    records = _component_source_records(inputs.source_records)
    kinds = {"final": ("final", "final_snapshot", "final-snapshot.json"), "baseball-evidence": ("baseball-evidence", "baseball_evidence", "baseball-evidence.json"), "visual-response": ("visual-response", "visual_response", "visual-response.json"), "game-context": ("game-context", "game_context", "game-context.json"), "market-thresholds": ("market-thresholds", "market_thresholds", "thresholds.json")}
    sources = []
    for key, (source_id, kind, filename) in kinds.items():
        selected = records.get(key, ())
        if not selected:
            raise ValueError(f"source record unavailable: {key}")
        captured_at = max(
            record.observed_at for record in selected
        )
        sources.append({"source_id": source_id, "kind": kind, "path": filename, "game_id": None, "captured_at": captured_at.isoformat(), "sha256": file_hashes[filename]})
    return sources


def _source_provenance(record):
    return {
        "source_kind": record.source_kind,
        "path": str(record.path),
        "observed_at": record.observed_at.isoformat(),
        "statistics_through": (
            record.statistics_through.isoformat()
            if record.statistics_through is not None
            else None
        ),
        "content_hash": record.content_hash,
        "freshness_status": record.freshness_status,
    }


def _component_source_records(records):
    aliases = {
        "final": {
            "final",
            "confirmed_lineups",
            "final_lineups",
        },
        "baseball-evidence": {
            "baseball-evidence",
            "frozen_baseball_evidence",
            "statiz",
            "statiz_batters",
            "naver",
            "bullpen",
            "batting_cycle",
        },
        "visual-response": {
            "visual-response",
            "visual_batter",
            "visual_baseball",
        },
        "game-context": {
            "game-context",
            "game_context",
            "park_weather",
            "defense",
            "defense_catcher",
        },
        "market-thresholds": {
            "market-thresholds",
            "market",
        },
    }
    result = {}
    for component, kinds in aliases.items():
        selected = [
            record
            for record in records
            if record.source_kind.casefold().replace("-", "_")
            in {
                value.casefold().replace("-", "_")
                for value in kinds
            }
        ]
        result[component] = tuple(
            sorted(
                selected,
                key=lambda row: (
                    row.source_kind,
                    str(row.path),
                    row.content_hash,
                ),
            )
        )
    return result


def _context_estimate(raw, *, evidence_key, target_key):
    direct = raw.get(target_key)
    if direct is not None:
        return direct
    evidence = raw.get(evidence_key)
    if isinstance(evidence, (int, float)) and not isinstance(evidence, bool):
        return evidence
    if isinstance(evidence, dict):
        for key in (target_key, "estimate", "value"):
            value = evidence.get(key)
            if value is not None:
                return value
    return None


def _fitted_contract(fitted_bytes):
    payload = json.loads(fitted_bytes)
    return {"feature_schema_hash": payload["feature_schema_hash"], "parameter_hash": payload["parameter_hash"], "fitted_artifact_hash": _hash_bytes(fitted_bytes)}


def _frozen_input_hash(file_hashes):
    pairs = sorted((filename, value) for filename, value in file_hashes.items() if filename not in {"manifest.json", "SHA256SUMS"})
    return _hash_bytes(canonical_json_bytes(pairs))


def _hash_bytes(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _timestamp(value, label):
    if value is None or value.tzinfo is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value.isoformat()


def _starter_identity(starter, team_id):
    return {"player_id": starter.player_id, "name": starter.name, "team_id": team_id, "handedness": starter.hand}


def _lineup(team):
    return {"team_id": team.team_id, "status": "final", "final_lineup": team.final_lineup, "players": [{"slot": player.slot, "player_id": player.player_id, "name": player.name, "position": player.position, "team_id": team.team_id} for player in team.players]}
