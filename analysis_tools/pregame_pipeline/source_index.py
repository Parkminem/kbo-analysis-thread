from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta
import hashlib
import json
from pathlib import Path
import re

from .contracts import PipelineIssue, SourceDiscoveryResult, SourceRecord


SOURCE_PATTERNS = {
    "confirmed_lineups": ("data/pregame/{date}/sources/*.json",),
    "statiz_batters": ("data/pregame/{date}/sources/*.json", "cache/statiz*.json"),
    "batting_cycle": ("data/pregame/{date}/sources/*.json", "cache/team_batting_cycle_*.json"),
    "bullpen": ("data/pregame/{date}/sources/*.json", "cache/team_bullpen_*.json"),
    "market": ("data/pregame/{date}/sources/market-lines.json", "cache/market-lines/{date}.json"),
    "visual_batter": (
        "data/pregame/{date}/sources/*visual*.json",
        "data/pregame/{date}/derived/*visual*.json",
        "cache/visualbaseball/{date}/**/*.json",
    ),
    "defense_catcher": ("data/pregame/{date}/sources/*defense*.json", "cache/*defense_catcher*.json"),
    "park_weather": ("data/pregame/{date}/sources/*weather*.json", "cache/*park_weather*.json"),
}

MAX_SOURCE_BYTES = 16 * 1024 * 1024
FROZEN_SOURCE_KINDS = {
    "final_snapshot": "confirmed_lineups",
    "baseball_evidence": "frozen_baseball_evidence",
    "visual_response": "visual_batter",
    "game_context": "park_weather",
    "market_thresholds": "market",
}
FROZEN_SOURCE_SCHEMAS = {
    "final_snapshot": "kbo-pregame-snapshot.v1",
    "baseball_evidence": "baseball-evidence-bundle.v1",
    "visual_response": "visual-response-bundle.v1",
    "game_context": "game-context-bundle.v1",
    "market_thresholds": "market-thresholds-bundle.v1",
}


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
    if (
        path.name == "market-lines.json"
        and isinstance(payload.get("metadata"), dict)
        and isinstance(payload.get("games"), dict)
    ):
        return "market"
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


def _statistics_through(payload):
    for key in ("statistics_through", "through_date", "through", "as_of"):
        value = payload.get(key)
        if value in (None, ""):
            continue
        matches = re.findall(r"\d{4}-\d{2}-\d{2}", str(value))
        if matches:
            return min(date.fromisoformat(item) for item in matches)
        return _date_value(value)
    return None


def _approved_legacy_upper_bound(
    payload, path, game_date, first_pitch_cutoff
):
    if first_pitch_cutoff is None:
        return None
    if first_pitch_cutoff.utcoffset() is None:
        raise ValueError("first pitch cutoff must be timezone-aware")
    schema = str(payload.get("schema_version", ""))
    match = re.search(
        r"/cache/visualbaseball/(\d{4}-\d{2}-\d{2})/"
        r"prelineup/expected_response\.json$",
        path.as_posix(),
    )
    if (
        schema != "visual-response-expected.v3"
        or match is None
        or str(payload.get("phase", "")).upper() != "EXPECTED"
    ):
        return None
    path_date = date.fromisoformat(match.group(1))
    if str(payload.get("game_date")) != path_date.isoformat():
        return None
    upper_bound = datetime.combine(
        path_date + timedelta(days=1),
        time.min,
        tzinfo=first_pitch_cutoff.tzinfo,
    ) - timedelta(microseconds=1)
    if path_date >= game_date or upper_bound >= first_pitch_cutoff:
        return None
    return upper_bound


def _read_source_document(path):
    source_size = path.stat().st_size
    if source_size > MAX_SOURCE_BYTES:
        raise ValueError(f"source exceeds {MAX_SOURCE_BYTES} byte limit")
    raw = path.read_bytes()
    payload = json.loads(
        raw.decode("utf-8"), object_pairs_hook=_unique_object
    )
    if not isinstance(payload, dict):
        raise ValueError("source document must be a JSON object")
    return raw, payload


def _discover_prior_day_legacy_expected_response(
    repo_root, game_date, first_pitch_cutoff
):
    root = Path(repo_root) / "cache" / "visualbaseball"
    try:
        dated_roots = tuple(
            sorted(root.iterdir(), key=lambda path: path.name)
        )
    except OSError:
        return None, ()
    candidates = []
    issues = []
    for dated_root in dated_roots:
        path = dated_root / "prelineup" / "expected_response.json"
        if not path.is_file():
            continue
        try:
            path_date = date.fromisoformat(dated_root.name)
            if path_date.isoformat() != dated_root.name:
                raise ValueError(
                    "expected-response directory must use a canonical ISO date"
                )
        except ValueError:
            issues.append(
                _discovery_issue(
                    path,
                    "expected-response directory must use a canonical ISO date",
                )
            )
            continue
        if path_date >= game_date:
            continue
        try:
            raw, payload = _read_source_document(path)
            if not payload:
                raise ValueError(
                    "legacy expected-response source must be a nonempty object"
                )
            if payload.get("schema_version") != "visual-response-expected.v3":
                raise ValueError("legacy expected-response schema mismatch")
            if payload.get("phase") != "EXPECTED":
                raise ValueError("legacy expected-response phase mismatch")
            if payload.get("game_date") != path_date.isoformat():
                raise ValueError("legacy expected-response game_date mismatch")
            observed_at, provenance_status = _observed_at(
                payload, path, game_date, first_pitch_cutoff
            )
            candidates.append(
                (
                    path_date,
                    SourceRecord(
                        source_kind="visual_batter",
                        path=path,
                        observed_at=observed_at,
                        statistics_through=_statistics_through(payload),
                        content_hash=(
                            "sha256:" + hashlib.sha256(raw).hexdigest()
                        ),
                        freshness_status=provenance_status,
                    ),
                )
            )
        except json.JSONDecodeError:
            issues.append(_discovery_issue(path, "invalid JSON"))
        except UnicodeDecodeError:
            issues.append(_discovery_issue(path, "invalid UTF-8"))
        except OSError:
            issues.append(_discovery_issue(path, "source could not be read"))
        except ValueError as exc:
            issues.append(_discovery_issue(path, str(exc)))
    if not candidates:
        return None, tuple(issues)
    selected = max(candidates, key=lambda candidate: candidate[0])[1]
    return selected, tuple(issues)


def _observed_at(payload, path, game_date, first_pitch_cutoff):
    for key in ("observed_at", "captured_at", "generated_at", "fetched_at"):
        if payload.get(key):
            observed = datetime.fromisoformat(str(payload[key]))
            if observed.utcoffset() is None:
                raise ValueError(f"{key} must be timezone-aware")
            return observed, "unverified"
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        for key in (
            "observed_at",
            "captured_at",
            "generated_at",
            "fetched_at",
        ):
            if metadata.get(key):
                observed = datetime.fromisoformat(str(metadata[key]))
                if observed.utcoffset() is None:
                    raise ValueError(
                        f"metadata.{key} must be timezone-aware"
                    )
                return observed, "unverified"
    approved_upper_bound = _approved_legacy_upper_bound(
        payload, path, game_date, first_pitch_cutoff
    )
    if approved_upper_bound is not None:
        return approved_upper_bound, "bounded_legacy"
    raise ValueError("source observed_at metadata is required")


def _discovery_issue(path, reason):
    return PipelineIssue(
        stage="source_discovery",
        reason=f"{path.as_posix()}: {reason}",
        retry="use alternate source",
        quality_impact="partial source availability",
    )


def discover_sources_with_issues(
    repo_root, game_date, *, first_pitch_cutoff=None
):
    records = []
    issues = []
    paths = set()
    for patterns in SOURCE_PATTERNS.values():
        for pattern in patterns:
            paths.update(repo_root.glob(pattern.format(date=game_date.isoformat())))
    legacy_record, legacy_issues = (
        _discover_prior_day_legacy_expected_response(
            repo_root, game_date, first_pitch_cutoff
        )
    )
    if legacy_record is not None:
        records.append(legacy_record)
    issues.extend(legacy_issues)
    for path in sorted(paths):
        if not path.is_file():
            continue
        try:
            raw, payload = _read_source_document(path)
            kind = _source_kind(payload, path)
            through = _statistics_through(payload)
            observed_at, provenance_status = _observed_at(
                payload, path, game_date, first_pitch_cutoff
            )
            records.append(SourceRecord(
                source_kind=kind,
                path=path,
                observed_at=observed_at,
                statistics_through=through,
                content_hash="sha256:" + hashlib.sha256(raw).hexdigest(),
                freshness_status=provenance_status,
            ))
        except json.JSONDecodeError:
            issues.append(_discovery_issue(path, "invalid JSON"))
        except UnicodeDecodeError:
            issues.append(_discovery_issue(path, "invalid UTF-8"))
        except OSError:
            issues.append(_discovery_issue(path, "source could not be read"))
        except ValueError as exc:
            issues.append(_discovery_issue(path, str(exc)))
    frozen_records, frozen_issues = _discover_frozen_sources(
        repo_root,
        game_date,
        first_pitch_cutoff=first_pitch_cutoff,
    )
    records.extend(frozen_records)
    issues.extend(frozen_issues)
    return SourceDiscoveryResult(
        tuple(sorted(
            records,
            key=lambda row: (row.source_kind, row.observed_at, row.content_hash),
        )),
        tuple(issues),
    )


def discover_sources(repo_root, game_date, *, first_pitch_cutoff=None):
    return discover_sources_with_issues(
        repo_root,
        game_date,
        first_pitch_cutoff=first_pitch_cutoff,
    )


def _discover_frozen_sources(
    repo_root, game_date, *, first_pitch_cutoff=None
):
    manifest_path = (
        Path(repo_root)
        / "data"
        / "pregame"
        / game_date.isoformat()
        / "v2-input"
        / "manifest.json"
    )
    if not manifest_path.is_file():
        return (), ()
    records = []
    issues = []
    try:
        if manifest_path.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError(
                f"source exceeds {MAX_SOURCE_BYTES} byte limit"
            )
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object,
        )
        if not isinstance(manifest, dict):
            raise ValueError("frozen manifest must be a JSON object")
        if manifest.get("schema_version") != "live-source-manifest.v1":
            raise ValueError("frozen manifest schema mismatch")
        if str(manifest.get("game_date")) != game_date.isoformat():
            raise ValueError("frozen manifest game_date mismatch")
        if str(manifest.get("phase", "")).upper() != "FINAL":
            raise ValueError("frozen manifest phase must be FINAL")
        generated_at = datetime.fromisoformat(
            str(manifest.get("generated_at"))
        )
        if generated_at.utcoffset() is None:
            raise ValueError(
                "frozen manifest generated_at must be timezone-aware"
            )
        sources = manifest.get("sources")
        if not isinstance(sources, list):
            raise ValueError("frozen manifest sources must be a list")
        if (
            first_pitch_cutoff is not None
            and first_pitch_cutoff.utcoffset() is None
        ):
            raise ValueError("first pitch cutoff must be timezone-aware")
        seen = set()
        frozen = []
        for entry in sources:
            try:
                record, payload, declared_kind = _frozen_source_record(
                    manifest_path,
                    entry,
                    game_date,
                    manifest_phase=str(manifest.get("phase", "")),
                )
                identity = (record.source_kind, record.path)
                if identity in seen:
                    raise ValueError(
                        f"duplicate frozen source: {record.path.name}"
                    )
                seen.add(identity)
                frozen.append((record, payload, declared_kind))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                issues.append(_discovery_issue(manifest_path, str(exc)))
        first_pitches = _frozen_first_pitches(frozen)
        if first_pitch_cutoff is None:
            if not first_pitches:
                raise ValueError(
                    "frozen discovery requires a valid nonempty final "
                    "snapshot with timezone-aware first pitches"
                )
            cutoff = min(first_pitches)
        else:
            cutoff = first_pitch_cutoff
        if generated_at >= cutoff:
            raise ValueError(
                "frozen manifest generated_at must be strictly before "
                "first pitch"
            )
        for record, _payload, _declared_kind in frozen:
            if record.observed_at >= cutoff:
                issues.append(
                    _discovery_issue(
                        manifest_path,
                        "frozen source captured_at must be strictly "
                        f"before first pitch: {record.path.name}",
                    )
                )
                continue
            records.append(record)
    except json.JSONDecodeError:
        issues.append(_discovery_issue(manifest_path, "invalid JSON"))
    except UnicodeDecodeError:
        issues.append(_discovery_issue(manifest_path, "invalid UTF-8"))
    except OSError:
        issues.append(
            _discovery_issue(manifest_path, "source could not be read")
        )
    except ValueError as exc:
        records = []
        issues.append(_discovery_issue(manifest_path, str(exc)))
    return tuple(records), tuple(issues)


def _frozen_source_record(
    manifest_path, entry, game_date, *, manifest_phase
):
    if not isinstance(entry, dict):
        raise ValueError("frozen source entry must be an object")
    declared_kind = str(entry.get("kind"))
    kind = FROZEN_SOURCE_KINDS.get(declared_kind)
    if kind is None:
        raise ValueError(f"unsupported frozen source kind: {entry.get('kind')}")
    relative = entry.get("path")
    if not isinstance(relative, str) or not relative:
        raise ValueError("frozen source path is required")
    relative_path = Path(relative)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise ValueError(f"frozen source path escapes bundle: {relative}")
    bundle_root = manifest_path.parent.resolve(strict=True)
    source_path = (bundle_root / relative_path).resolve(strict=True)
    if not source_path.is_relative_to(bundle_root) or not source_path.is_file():
        raise ValueError(f"frozen source path escapes bundle: {relative}")
    raw = source_path.read_bytes()
    if len(raw) > MAX_SOURCE_BYTES:
        raise ValueError(
            f"frozen source exceeds {MAX_SOURCE_BYTES} byte limit: {relative}"
        )
    payload = json.loads(
        raw.decode("utf-8"), object_pairs_hook=_unique_object
    )
    if not isinstance(payload, dict):
        raise ValueError(
            f"frozen source document must be an object: {relative}"
        )
    if not payload:
        raise ValueError(f"frozen source must not be empty: {relative}")
    expected_schema = FROZEN_SOURCE_SCHEMAS[declared_kind]
    if payload.get("schema_version") != expected_schema:
        raise ValueError(f"frozen source schema mismatch: {relative}")
    if str(payload.get("game_date")) != game_date.isoformat():
        raise ValueError(f"frozen source game_date mismatch: {relative}")
    if (
        declared_kind == "final_snapshot"
        or payload.get("phase") is not None
    ) and str(payload.get("phase", "")).upper() != manifest_phase.upper():
        raise ValueError(f"frozen source phase mismatch: {relative}")
    if not isinstance(payload.get("games"), list):
        raise ValueError(f"frozen source games must be a list: {relative}")
    if declared_kind == "final_snapshot":
        _snapshot_first_pitches(payload)
    expected_hash = entry.get("sha256")
    if not isinstance(expected_hash, str) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", expected_hash
    ):
        raise ValueError(f"invalid frozen source hash: {relative}")
    actual_hash = "sha256:" + hashlib.sha256(raw).hexdigest()
    if actual_hash != expected_hash:
        raise ValueError(f"frozen source hash mismatch: {relative}")
    captured_at = datetime.fromisoformat(str(entry.get("captured_at")))
    if captured_at.utcoffset() is None:
        raise ValueError(
            f"frozen source captured_at must be timezone-aware: {relative}"
        )
    return (
        SourceRecord(
            source_kind=kind,
            path=source_path,
            observed_at=captured_at,
            statistics_through=None,
            content_hash=actual_hash,
            freshness_status="unverified",
        ),
        payload,
        declared_kind,
    )


def _frozen_first_pitches(frozen):
    first_pitches = []
    for _record, payload, declared_kind in frozen:
        if declared_kind != "final_snapshot":
            continue
        first_pitches.extend(_snapshot_first_pitches(payload))
    return tuple(first_pitches)


def _snapshot_first_pitches(payload):
    games = payload["games"]
    if not games:
        raise ValueError(
            "frozen discovery requires a valid nonempty final snapshot "
            "with timezone-aware first pitches"
        )
    first_pitches = []
    for game in games:
        if not isinstance(game, dict):
            raise ValueError("frozen final snapshot game must be an object")
        raw = game.get("scheduled_first_pitch")
        if not raw:
            raise ValueError("frozen final snapshot first pitch is required")
        first_pitch = datetime.fromisoformat(str(raw))
        if first_pitch.utcoffset() is None:
            raise ValueError(
                "frozen discovery requires a valid nonempty final snapshot "
                "with timezone-aware first pitches"
            )
        first_pitches.append(first_pitch)
    return tuple(first_pitches)
