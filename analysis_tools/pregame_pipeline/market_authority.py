from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import math
import re
from typing import Any


MARKET_THRESHOLD_FIELDS = frozenset(
    {
        "full_game_total",
        "first_five_total",
        "full_game_handicap",
        "side",
    }
)
_FIELD_SOURCES = {
    "full_game_total": "betman",
    "first_five_total": "betman",
    "full_game_handicap": "oddsportal",
    "side": "oddsportal",
}
_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
_SUPPORTED_HANDICAPS = frozenset({-1.5, 1.5})


def validate_market_authority(
    thresholds: Mapping[str, Any],
    provenance: Mapping[str, Any],
    *,
    game_id: str,
    away_team_id: str,
    home_team_id: str,
) -> None:
    if not isinstance(thresholds, Mapping) or set(thresholds) != set(
        MARKET_THRESHOLD_FIELDS
    ):
        raise ValueError("market threshold fields are invalid")
    teams = {away_team_id, home_team_id}
    for field in ("full_game_total", "first_five_total"):
        value = thresholds[field]
        if (
            type(value) not in (int, float)
            or type(value) is bool
            or not math.isfinite(float(value))
            or float(value) <= 0
        ):
            raise ValueError(f"market threshold {field} is invalid")

    handicap = thresholds["full_game_handicap"]
    if not isinstance(handicap, Mapping) or set(handicap) != {
        "team_id",
        "line",
    }:
        raise ValueError("market full_game_handicap fields are invalid")
    side = thresholds["side"]
    if not isinstance(side, Mapping) or set(side) != {"team_id"}:
        raise ValueError("market side fields are invalid")
    if handicap["team_id"] not in teams or side["team_id"] not in teams:
        raise ValueError(f"market threshold team_id mismatch: {game_id}")
    line = handicap["line"]
    if (
        type(line) not in (int, float)
        or type(line) is bool
        or float(line) not in _SUPPORTED_HANDICAPS
    ):
        raise ValueError(
            "only exact -1.5 or +1.5 handicaps are supported"
        )
    if side["team_id"] != handicap["team_id"]:
        raise ValueError(
            "side and handicap priorities cannot select opposite teams"
        )

    if not isinstance(provenance, Mapping) or set(provenance) != {
        "fetched_at",
        "prices_excluded_from_model",
        "fields",
        "sources",
    }:
        raise ValueError("market authority provenance fields are invalid")
    if provenance["prices_excluded_from_model"] is not True:
        raise ValueError("market prices must be excluded from model inputs")
    fields = provenance["fields"]
    sources = provenance["sources"]
    if not isinstance(fields, Mapping) or set(fields) != set(
        MARKET_THRESHOLD_FIELDS
    ):
        raise ValueError("market authority field set is invalid")
    if not isinstance(sources, Mapping) or set(sources) != {
        "betman",
        "oddsportal",
    }:
        raise ValueError("market authority source set is invalid")

    source_times = []
    for source_kind in ("betman", "oddsportal"):
        row = sources[source_kind]
        if not isinstance(row, Mapping) or set(row) != {
            "fetched_at",
            "content_hash",
        }:
            raise ValueError("market authority source fields are invalid")
        source_times.append(
            _aware_datetime(
                row["fetched_at"],
                "market authority fetched_at is invalid",
            )
        )
        if not _valid_hash(row["content_hash"]):
            raise ValueError("market authority source hash is invalid")
    fetched_at = _aware_datetime(
        provenance["fetched_at"],
        "market authority fetched_at is invalid",
    )
    if fetched_at != max(source_times):
        raise ValueError("market authority fetched_at is inconsistent")

    for field, expected_source in _FIELD_SOURCES.items():
        row = fields[field]
        if not isinstance(row, Mapping) or set(row) != {
            "source_kind",
            "content_hash",
        }:
            raise ValueError("market authority field record is invalid")
        if row["source_kind"] != expected_source:
            raise ValueError(
                f"market authority source mismatch: {field}"
            )
        if not _valid_hash(row["content_hash"]):
            raise ValueError("market authority field hash is invalid")
        if row["content_hash"] != sources[expected_source]["content_hash"]:
            raise ValueError(f"market authority hash mismatch: {field}")


def _aware_datetime(value, message):
    if type(value) is not str:
        raise ValueError(message)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(message) from error
    if parsed.utcoffset() is None:
        raise ValueError(message)
    return parsed


def _valid_hash(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


__all__ = ["MARKET_THRESHOLD_FIELDS", "validate_market_authority"]
