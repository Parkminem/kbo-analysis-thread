from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
import hashlib
import json
from pathlib import Path

from .contracts import PipelineIssue, SourceDiscoveryResult, SourceRecord


SOURCE_PATTERNS = {
    "confirmed_lineups": ("data/pregame/{date}/sources/*.json",),
    "statiz_batters": ("data/pregame/{date}/sources/*.json", "cache/statiz*.json"),
    "batting_cycle": ("data/pregame/{date}/sources/*.json", "cache/team_batting_cycle_*.json"),
    "bullpen": ("data/pregame/{date}/sources/*.json", "cache/team_bullpen_*.json"),
    "market": ("data/pregame/{date}/sources/market-lines.json", "cache/market-lines/{date}.json"),
    "visual_batter": ("data/pregame/{date}/sources/*visual*.json", "cache/visualbaseball/{date}/**/*.json"),
    "defense_catcher": ("data/pregame/{date}/sources/*defense*.json", "cache/*defense_catcher*.json"),
    "park_weather": ("data/pregame/{date}/sources/*weather*.json", "cache/*park_weather*.json"),
}

MAX_SOURCE_BYTES = 16 * 1024 * 1024


def normalize_optional_number(value, *, cast):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return cast(value)


def select_fresh_source(records, *, kind, cutoff, minimum_statistics_through=None):
    candidates = [
        record for record in records
        if record.source_kind == kind
        and record.observed_at < cutoff
        and (kind != "market" or record.observed_at.date() == cutoff.date())
        and (
            minimum_statistics_through is None
            or record.statistics_through is not None
            and record.statistics_through >= minimum_statistics_through
        )
    ]
    if not candidates:
        raise LookupError(f"fresh source unavailable: {kind}")
    selected = max(candidates, key=lambda record: (
        record.statistics_through or date.min,
        record.observed_at,
        record.content_hash,
    ))
    return replace(selected, freshness_status="fresh")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _source_kind(payload, path):
    explicit = payload.get("source_kind")
    if explicit:
        return str(explicit)
    schema = str(payload.get("schema_version", ""))
    if "market" in schema or {"betman", "oddsportal"} & set(payload):
        return "market"
    if "visual" in schema or "visualbaseball" in path.as_posix():
        return "visual_batter"
    if "cycle" in schema or "teams" in payload and "cycle" in path.name:
        return "batting_cycle"
    if "bullpen" in schema or "teams" in payload and "bullpen" in path.name:
        return "bullpen"
    if "defense" in schema or "catcher" in schema:
        return "defense_catcher"
    if "park" in schema or "weather" in schema:
        return "park_weather"
    if "lineup" in schema or "games" in payload and "lineup" in path.name:
        return "confirmed_lineups"
    if "statiz" in path.name and "rows" in payload:
        return "statiz_batters"
    raise ValueError(f"source kind unavailable: {path}")


def _date_value(value):
    if value in (None, ""):
        return None
    text = str(value)
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return date.fromisoformat(text[:10])


def _observed_at(payload):
    for key in ("observed_at", "captured_at", "generated_at", "fetched_at"):
        if payload.get(key):
            observed = datetime.fromisoformat(str(payload[key]))
            if observed.utcoffset() is None:
                raise ValueError(f"{key} must be timezone-aware")
            return observed
    raise ValueError("source observed_at metadata is required")


def _discovery_issue(path, reason):
    return PipelineIssue(
        stage="source_discovery",
        reason=f"{path.as_posix()}: {reason}",
        retry="use alternate source",
        quality_impact="partial source availability",
    )


def discover_sources_with_issues(repo_root, game_date):
    records = []
    issues = []
    paths = set()
    for patterns in SOURCE_PATTERNS.values():
        for pattern in patterns:
            paths.update(repo_root.glob(pattern.format(date=game_date.isoformat())))
    for path in sorted(paths):
        if not path.is_file():
            continue
        try:
            source_size = path.stat().st_size
            if source_size > MAX_SOURCE_BYTES:
                issues.append(_discovery_issue(
                    path, f"source exceeds {MAX_SOURCE_BYTES} byte limit"
                ))
                continue
            raw = path.read_bytes()
            payload = json.loads(
                raw.decode("utf-8"), object_pairs_hook=_unique_object
            )
            if not isinstance(payload, dict):
                raise ValueError("source document must be a JSON object")
            kind = _source_kind(payload, path)
            through = _date_value(
                payload.get("statistics_through", payload.get("through_date"))
            )
            records.append(SourceRecord(
                source_kind=kind,
                path=path,
                observed_at=_observed_at(payload),
                statistics_through=through,
                content_hash="sha256:" + hashlib.sha256(raw).hexdigest(),
                freshness_status="unverified",
            ))
        except json.JSONDecodeError:
            issues.append(_discovery_issue(path, "invalid JSON"))
        except UnicodeDecodeError:
            issues.append(_discovery_issue(path, "invalid UTF-8"))
        except OSError:
            issues.append(_discovery_issue(path, "source could not be read"))
        except ValueError as exc:
            issues.append(_discovery_issue(path, str(exc)))
    return SourceDiscoveryResult(
        records=tuple(sorted(
            records,
            key=lambda row: (row.source_kind, row.observed_at, row.content_hash),
        )),
        issues=tuple(issues),
    )


def discover_sources(repo_root, game_date):
    return discover_sources_with_issues(repo_root, game_date).records
