"""Machine-readable, human-readable, and independent audit validation reports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import csv
import io
import json
import math
from pathlib import Path
from typing import Any

from analysis_tools.model_v2.backfill import BackfillError, BackfillSummary, load_manifest
from analysis_tools.model_v2.evaluate import v1_first_five_under_monitor
from analysis_tools.model_v2.first_five_monitor import (
    first_five_total_monitor,
    validate_first_five_monitor_row,
)
from analysis_tools.model_v2.features import canonical_recency_label
from analysis_tools.model_v2.schemas import AuditArtifact, PostgameArtifact, PregameArtifact
from analysis_tools.model_v2.sources import canonical_json_hash


@dataclass(frozen=True)
class ReportPaths:
    summary_json: Path
    summary_markdown: Path
    games_csv: Path
    causes_csv: Path


_SHORT_WINDOWS = ("3day", "7day")
_REPORTING_WINDOWS = (*_SHORT_WINDOWS, "30day")
_SHORT_WINDOW_SIGNAL_KEYS = frozenset(
    {
        "team_id",
        "windows",
        "samples",
        "opponent_hand_confirmation",
        "suppressed",
        "narrative_confidence",
    }
)
_WINDOW_KEYS = frozenset({"direction", "confirmation_passed"})
_SAMPLE_KEYS = frozenset(
    {
        "minimum_plate_appearances",
        "3day",
        "7day",
        "30day",
        "opponent_hand_30day",
    }
)
_OPPONENT_CONFIRMATION_KEYS = frozenset(
    {"window", "direction", "confirmation_passed"}
)
_DIRECTIONS = frozenset({"cold", "hot", "flat", "mixed", "unavailable"})


def short_window_signal(
    batting_cycle: Mapping[str, Any],
    *,
    minimum_plate_appearances: int,
) -> dict[str, Any] | None:
    """Build report-only evidence for a short-window batting decline."""

    if not isinstance(batting_cycle, Mapping):
        raise TypeError("batting_cycle must be a mapping")
    if type(minimum_plate_appearances) is not int or minimum_plate_appearances <= 0:
        raise ValueError("minimum_plate_appearances must be a positive integer")
    overall = batting_cycle.get("overall", batting_cycle)
    if not isinstance(overall, Mapping):
        return None
    evidence = {
        name: _short_window_evidence(
            overall,
            name,
            minimum_plate_appearances,
        )
        for name in _REPORTING_WINDOWS
    }
    signal_windows = [
        name
        for name in _SHORT_WINDOWS
        if evidence[name]["direction"] == "cold"
    ]
    if not signal_windows:
        return None

    opposing = _first_report_mapping(
        batting_cycle,
        "opposing_hand",
        "opponent_hand",
        "hand_split",
        "split",
    )
    opponent = _short_window_evidence(
        opposing,
        "30day",
        minimum_plate_appearances,
    )
    opponent_confirmation = {
        "window": "30day",
        "direction": opponent["direction"],
        "confirmation_passed": opponent["confirmation_passed"],
    }
    confirmed = (
        any(evidence[name]["confirmation_passed"] for name in signal_windows)
        and evidence["30day"]["confirmation_passed"]
        and opponent_confirmation["confirmation_passed"]
    )
    return normalize_short_window_signal(
        {
            "team_id": str(batting_cycle.get("team_id") or "unknown"),
            "windows": {
                name: {
                    "direction": evidence[name]["direction"],
                    "confirmation_passed": evidence[name][
                        "confirmation_passed"
                    ],
                }
                for name in _REPORTING_WINDOWS
            },
            "samples": {
                "minimum_plate_appearances": minimum_plate_appearances,
                **{
                    name: evidence[name]["plate_appearances"]
                    for name in _REPORTING_WINDOWS
                },
                "opponent_hand_30day": opponent["plate_appearances"],
            },
            "opponent_hand_confirmation": opponent_confirmation,
            "suppressed": not confirmed,
            "narrative_confidence": "lower_only",
        }
    )


def normalize_short_window_signal(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize one report-only short-window signal."""

    signal = _exact_report_mapping(
        value, _SHORT_WINDOW_SIGNAL_KEYS, "short_window_signal"
    )
    team_id = signal["team_id"]
    if type(team_id) is not str or not team_id:
        raise ValueError("short_window_signal team_id must be a nonempty string")

    raw_windows = _exact_report_mapping(
        signal["windows"], frozenset(_REPORTING_WINDOWS), "windows"
    )
    windows = {}
    for name in _REPORTING_WINDOWS:
        row = _exact_report_mapping(raw_windows[name], _WINDOW_KEYS, name)
        direction = _report_direction(row["direction"], f"{name} direction")
        confirmation = _exact_bool(
            row["confirmation_passed"], f"{name} confirmation_passed"
        )
        windows[name] = {
            "direction": direction,
            "confirmation_passed": confirmation,
        }

    raw_samples = _exact_report_mapping(
        signal["samples"], _SAMPLE_KEYS, "samples"
    )
    samples = {
        name: _report_sample(
            raw_samples[name],
            name,
            positive=name == "minimum_plate_appearances",
        )
        for name in (
            "minimum_plate_appearances",
            *_REPORTING_WINDOWS,
            "opponent_hand_30day",
        )
    }
    floor = samples["minimum_plate_appearances"]
    for name, row in windows.items():
        expected = row["direction"] == "cold" and samples[name] >= floor
        if row["confirmation_passed"] is not expected:
            raise ValueError(f"{name} confirmation is inconsistent")
    if not any(windows[name]["direction"] == "cold" for name in _SHORT_WINDOWS):
        raise ValueError("short_window_signal requires a cold 3day or 7day window")

    raw_opponent = _exact_report_mapping(
        signal["opponent_hand_confirmation"],
        _OPPONENT_CONFIRMATION_KEYS,
        "opponent_hand_confirmation",
    )
    if raw_opponent["window"] != "30day":
        raise ValueError("opponent-hand confirmation window must be 30day")
    opponent = {
        "window": "30day",
        "direction": _report_direction(
            raw_opponent["direction"], "opponent-hand direction"
        ),
        "confirmation_passed": _exact_bool(
            raw_opponent["confirmation_passed"],
            "opponent-hand confirmation_passed",
        ),
    }
    expected_opponent = (
        opponent["direction"] == "cold"
        and samples["opponent_hand_30day"] >= floor
    )
    if opponent["confirmation_passed"] is not expected_opponent:
        raise ValueError("opponent-hand confirmation is inconsistent")

    expected_suppressed = not (
        any(windows[name]["confirmation_passed"] for name in _SHORT_WINDOWS)
        and windows["30day"]["confirmation_passed"]
        and opponent["confirmation_passed"]
    )
    suppressed = _exact_bool(signal["suppressed"], "suppressed")
    if suppressed is not expected_suppressed:
        raise ValueError("short_window_signal suppressed is inconsistent")
    if signal["narrative_confidence"] != "lower_only":
        raise ValueError("short_window_signal narrative confidence is invalid")
    return {
        "team_id": team_id,
        "windows": windows,
        "samples": samples,
        "opponent_hand_confirmation": opponent,
        "suppressed": suppressed,
        "narrative_confidence": "lower_only",
    }


def short_window_signals_by_game(
    games,
    batting_cycles,
    *,
    minimum_plate_appearances,
):
    """Build game-keyed signals from authenticated game and cycle evidence."""

    cycles = _report_mapping(batting_cycles, "batting_cycles")
    routes = {}
    seen_games = set()
    for game_id, game in _report_game_rows(games):
        if game_id in seen_games:
            raise ValueError("short-window game IDs must be unique")
        seen_games.add(game_id)
        away_team_id = game.get("away_team_id")
        home_team_id = game.get("home_team_id")
        if away_team_id == home_team_id:
            raise ValueError("short-window home and away teams must differ")
        rows = []
        for field in ("away_team_id", "home_team_id"):
            team_id = game.get(field)
            if type(team_id) is not str or not team_id:
                raise ValueError(f"short-window game {field} is invalid")
            raw_cycle = cycles.get(team_id)
            if raw_cycle is None:
                continue
            cycle = _report_mapping(raw_cycle, f"batting cycle {team_id}")
            cycle_team_id = cycle.get("team_id", team_id)
            if cycle_team_id != team_id:
                raise ValueError("batting cycle team identity mismatch")
            signal = short_window_signal(
                {**cycle, "team_id": team_id},
                minimum_plate_appearances=minimum_plate_appearances,
            )
            if signal is not None:
                rows.append(signal)
        if rows:
            routes[game_id] = rows
    return routes


def short_window_signal_summary(signal: Mapping[str, Any]) -> str:
    """Render the compact audit text shared by both report paths."""

    signal = normalize_short_window_signal(signal)
    windows = signal["windows"]
    sample_summary = ", ".join(
        (
            f"{name}={signal['samples'][name]} PA "
            f"(confirmed={str(windows[name]['confirmation_passed']).lower()})"
        )
        for name in _REPORTING_WINDOWS
    )
    opponent = signal["opponent_hand_confirmation"]
    signal_names = "/".join(
        name for name in _SHORT_WINDOWS if windows[name]["direction"] == "cold"
    )
    return (
        f"{signal['team_id']}: short_window_signal=cold({signal_names}); "
        f"floor={signal['samples']['minimum_plate_appearances']} PA; "
        f"windows={sample_summary}; "
        f"opponent_hand={signal['samples']['opponent_hand_30day']} PA "
        f"(confirmed={str(opponent['confirmation_passed']).lower()}); "
        f"suppressed={str(signal['suppressed']).lower()}; "
        f"narrative_confidence={signal['narrative_confidence']}"
    )


def _short_window_evidence(scope, name, minimum_plate_appearances):
    season = _report_cycle_rates(
        scope.get("season") if isinstance(scope, Mapping) else None
    )
    row = _report_cycle_window(scope, name)
    rates = _report_cycle_rates(row)
    plate_appearances = _report_cycle_opportunities(row)
    direction = _report_cycle_direction(season, rates)
    meets_floor = plate_appearances >= minimum_plate_appearances
    return {
        "plate_appearances": plate_appearances,
        "direction": direction,
        "confirmation_passed": direction == "cold" and meets_floor,
    }


def _exact_report_mapping(value, expected_keys, label):
    row = _report_mapping(value, label)
    if set(row) != set(expected_keys):
        raise ValueError(f"{label} keys must be exact")
    return row


def _report_mapping(value, label):
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping")
    try:
        keys = tuple(value)
    except (LookupError, RuntimeError, TypeError, ValueError) as error:
        raise ValueError(f"{label} could not be materialized") from error
    if any(type(key) is not str for key in keys):
        raise ValueError(f"{label} keys must be exact strings")
    if len(keys) != len(set(keys)):
        raise ValueError(f"{label} keys must be unique")
    try:
        return {key: value[key] for key in keys}
    except (LookupError, RuntimeError, TypeError, ValueError) as error:
        raise ValueError(f"{label} could not be materialized") from error


def _report_direction(value, label):
    if type(value) is not str or value not in _DIRECTIONS:
        raise ValueError(f"{label} is invalid")
    return value


def _exact_bool(value, label):
    if type(value) is not bool:
        raise ValueError(f"{label} must be a boolean")
    return value


def _report_sample(value, label, *, positive=False):
    minimum = 1 if positive else 0
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} sample must be an exact integer")
    return value


def _report_game_rows(games):
    if isinstance(games, Mapping):
        values = tuple(games.items())
    elif isinstance(games, Sequence) and not isinstance(
        games, (str, bytes, bytearray)
    ):
        values = tuple(games)
    else:
        raise ValueError("short-window games must be a mapping or sequence")
    rows = []
    for value in values:
        if (
            isinstance(value, Sequence)
            and not isinstance(value, (str, bytes, bytearray))
            and len(value) == 2
            and type(value[0]) is str
            and isinstance(value[1], Mapping)
        ):
            game_id, raw_game = value
        elif isinstance(value, Mapping):
            raw_game = value
            game_id = raw_game.get("game_id")
        else:
            raise ValueError("short-window game row is invalid")
        if type(game_id) is not str or not game_id:
            raise ValueError("short-window game_id is invalid")
        game = _report_mapping(raw_game, f"short-window game {game_id}")
        if game.get("game_id", game_id) != game_id:
            raise ValueError("short-window game identity mismatch")
        rows.append((game_id, game))
    return tuple(rows)


def _report_cycle_window(scope, name):
    if not isinstance(scope, Mapping):
        return {}
    raw_windows = scope.get("windows")
    if raw_windows is None:
        raw_windows = {
            key: value
            for key, value in scope.items()
            if key != "season" and isinstance(value, Mapping)
        }
    windows = _report_mapping(raw_windows, "batting cycle windows")
    canonical = {}
    for label, value in windows.items():
        if not isinstance(value, Mapping):
            raise ValueError(
                "batting cycle window entries must be named mappings"
            )
        canonical_label = canonical_recency_label(label)
        if canonical_label in canonical:
            raise ValueError("batting cycle window labels must be unique")
        canonical[canonical_label] = value
    return canonical.get(name, {})


def _report_cycle_rates(value):
    if not isinstance(value, Mapping):
        return None
    rates = []
    for metric in ("traffic", "damage"):
        nested = value.get(metric)
        source = nested if isinstance(nested, Mapping) else value
        raw = next(
            (
                source[key]
                for key in (f"{metric}_rate", "rate", "avg", "observed")
                if key in source
            ),
            None,
        )
        if type(raw) not in (int, float):
            return None
        rate = float(raw)
        if not math.isfinite(rate) or not 0.0 <= rate <= 1.0:
            return None
        rates.append(rate)
    return tuple(rates)


def _report_cycle_opportunities(value):
    if not isinstance(value, Mapping):
        return 0
    samples = []
    for metric in ("traffic", "damage"):
        nested = value.get(metric)
        source = nested if isinstance(nested, Mapping) else value
        raw = next(
            (
                source[key]
                for key in ("plate_appearances", "opportunities", "pa", "n", "sample")
                if key in source
            ),
            None,
        )
        if type(raw) is not int or raw < 0:
            return 0
        samples.append(raw)
    return min(samples)


def _report_cycle_direction(season, current):
    if season is None or current is None:
        return "unavailable"
    changes = tuple(value - baseline for value, baseline in zip(current, season))
    if all(change < 0.0 for change in changes):
        return "cold"
    if all(change > 0.0 for change in changes):
        return "hot"
    if all(change == 0.0 for change in changes):
        return "flat"
    return "mixed"


def _first_report_mapping(value, *keys):
    if not isinstance(value, Mapping):
        return {}
    for key in keys:
        candidate = value.get(key)
        if isinstance(candidate, Mapping):
            return candidate
    return {}


def write_audit_reports(
    summary: BackfillSummary | Mapping[str, Any],
    output_dir: str | Path,
    *,
    first_five_monitor_rows: (
        Sequence[Mapping[str, Any]] | Mapping[str, Any] | None
    ) = None,
) -> ReportPaths:
    """Write all four Task 11 reports from hash/path-only backfill data."""

    data = summary.to_dict() if isinstance(summary, BackfillSummary) else dict(summary)
    monitor_rows = (
        data.get("first_five_monitor_rows", ())
        if first_five_monitor_rows is None
        else first_five_monitor_rows
    )
    data["first_five_total_monitor"] = first_five_total_monitor(monitor_rows)
    compatibility_input = (
        monitor_rows.get("rows", ())
        if isinstance(monitor_rows, Mapping)
        else monitor_rows
    )
    compatibility_rows = (
        compatibility_input
        if first_five_monitor_rows is not None
        or "first_five_monitor_rows" in data
        else None
    )
    data["v1_first_five_under_monitor"] = _v1_first_five_under_monitor(
        data, compatibility_rows
    )
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    summary_json = output_dir / "audit-summary.json"
    summary_markdown = output_dir / "audit-summary.md"
    games_csv = output_dir / "audit-games.csv"
    causes_csv = output_dir / "audit-causes.csv"
    summary_json.write_text(
        json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    summary_markdown.write_text(_markdown(data), encoding="utf-8")
    _write_csv(games_csv, _games_rows(data))
    _write_csv(causes_csv, _cause_rows(data))
    return ReportPaths(summary_json, summary_markdown, games_csv, causes_csv)


def audit_consistency_errors(
    records: Sequence[tuple[PregameArtifact, PostgameArtifact, AuditArtifact]],
) -> tuple[str, ...]:
    """Compare identical evidence signatures without invoking the grader."""

    groups: dict[str, list[tuple[PregameArtifact, PostgameArtifact, AuditArtifact]]] = {}
    for record in records:
        pregame, postgame, audit = record
        signature = _evidence_signature(pregame, postgame)
        groups.setdefault(canonical_json_hash(signature), []).append(record)
    errors: list[str] = []
    fields = (
        "component_scores",
        "script_grade",
        "primary_cause",
        "secondary_tags",
    )
    for group in groups.values():
        if len(group) < 2:
            continue
        baseline = group[0][2]
        for _, _, current in group[1:]:
            for field in fields:
                expected = _audit_field(baseline, field)
                actual = _audit_field(current, field)
                if expected != actual:
                    errors.append(
                        f"consistency discrepancy: {baseline.game_id} vs {current.game_id} "
                        f"at {field}: {expected!r} != {actual!r}"
                    )
    return tuple(errors)


def validate_audit(
    manifest: str | Path,
    artifact_root: str | Path,
    *,
    expected_count: int = 73,
) -> tuple[str, ...]:
    """Validate manifest coverage, canonical audit artifacts, and consistency."""

    candidates = load_manifest(manifest, expected_count=expected_count)
    root = Path(artifact_root)
    records: list[tuple[PregameArtifact, PostgameArtifact, AuditArtifact]] = []
    errors: list[str] = []
    for candidate in candidates:
        audit_path = root / "audits" / candidate.game_date.isoformat() / f"{candidate.game_id}.json"
        if not audit_path.is_file():
            errors.append(f"missing audit artifact: {candidate.game_id}")
            continue
        try:
            audit = AuditArtifact.model_validate_json(audit_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            errors.append(f"invalid audit artifact {candidate.game_id}: {error}")
            continue
        if audit.game_id != candidate.game_id:
            errors.append(f"audit game ID mismatch: {candidate.game_id}")
            continue
        pregame_path = root / "pregame" / candidate.game_date.isoformat() / f"{candidate.game_id}.json"
        postgame_path = root / "postgame" / candidate.game_date.isoformat() / f"{candidate.game_id}.json"
        if pregame_path.is_file() and postgame_path.is_file():
            try:
                pregame = PregameArtifact.model_validate_json(pregame_path.read_text(encoding="utf-8"))
                postgame = PostgameArtifact.model_validate_json(postgame_path.read_text(encoding="utf-8"))
                records.append((pregame, postgame, audit))
            except (OSError, ValueError) as error:
                errors.append(f"invalid paired artifacts {candidate.game_id}: {error}")
    errors.extend(audit_consistency_errors(records))
    return tuple(errors)


def _evidence_signature(pregame: PregameArtifact, postgame: PostgameArtifact) -> dict[str, Any]:
    claims = pregame.features.get("audit_claims", {})
    explicit = claims if isinstance(claims, Mapping) else {}
    final = postgame.final_score
    first_five = postgame.first_five_score
    return {
        "explicit_claim_categories": {
            key: _normalize_json(explicit[key])
            for key in sorted(explicit)
            if explicit[key] is not None
        },
        "scorer_eligibility": {
            "phase": pregame.phase.value,
            "generated_before_first_pitch": pregame.generated_at < pregame.scheduled_first_pitch,
            "hashed_pregame_source": any(snapshot.sha256 is not None for snapshot in pregame.source_snapshots),
        },
        "postgame_outcome_bands": {
            "margin": _margin_band(final.home - final.away) if final is not None else "missing",
            "total": _total_band(final.home + final.away) if final is not None else "missing",
            "first_five_margin": _margin_band(first_five.home - first_five.away) if first_five is not None else "missing",
            "starter_runs": _band_pair(
                (line.team_id, line.runs) for line in postgame.starter_lines
            ),
            "reliever_runs": _band_pair(
                (line.team_id, line.runs) for line in postgame.reliever_lines
            ),
        },
        "evidence_quality_flags": {
            "pregame": tuple(sorted(flag.code for flag in pregame.data_quality_flags)),
            "postgame": tuple(sorted(postgame.exclusion_reasons)),
        },
    }


def _audit_field(audit: AuditArtifact, field: str) -> Any:
    if field == "component_scores":
        return tuple(
            (component.name.value, component.score, component.weight, component.scorable)
            for component in audit.component_scores
        )
    if field == "script_grade":
        return audit.script_grade.value
    if field == "primary_cause":
        return None if audit.primary_cause is None else audit.primary_cause.value
    return tuple(audit.secondary_tags)


def _markdown(data: Mapping[str, Any]) -> str:
    grades = data.get("grade_counts", {})
    unscorable = data.get("unscorable_components", {})
    monitor_envelope = data.get("first_five_total_monitor", {})
    authoritative_monitor = (
        monitor_envelope.get("groups", {})
        if isinstance(monitor_envelope, Mapping)
        else {}
    )
    monitor = data.get("v1_first_five_under_monitor", {})
    lines = [
        "# KBO Model V2 Audit Summary",
        "",
        f"candidate games: {data.get('candidate_games', 0)}",
        f"scored games: {data.get('scored_games', 0)}",
        f"excluded games: {data.get('excluded_games', 0)}",
        f"A games: {grades.get('A', 0)}",
        f"B games: {grades.get('B', 0)}",
        f"C games: {grades.get('C', 0)}",
        "",
        "## Authoritative First-Five Total Monitor",
        "",
    ]
    source_build = (
        monitor_envelope.get("source_build")
        if isinstance(monitor_envelope, Mapping)
        else None
    )
    if isinstance(source_build, Mapping):
        lines.extend(
            [
                (
                    "Source build: "
                    f"{source_build.get('candidate_n', 0)} candidates, "
                    f"{source_build.get('eligible_n', 0)} eligible, "
                    f"{source_build.get('excluded_n', 0)} excluded"
                ),
                "Source exclusion reasons: "
                + _monitor_reasons(source_build.get("reasons")),
                "",
            ]
        )
        exclusions = source_build.get("exclusions")
        if isinstance(exclusions, Sequence) and exclusions:
            lines.extend(
                f"- {row['game_date']} {row['game_id']} {str(row['model']).upper()}: "
                f"{row['reason']}"
                for row in exclusions
                if isinstance(row, Mapping)
            )
            lines.append("")
    lines.extend(
        [
            (
            "| Model | Direction | Sample | Direction share | Hit rate | "
            "Mean predicted F5 | Mean actual F5 | Signed error | MAE | "
            "Predicted F5/full | Actual F5/full | Brier |"
            ),
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    metric_names = (
        "sample_size",
        "direction_share",
        "hit_rate",
        "mean_predicted_first_five_total",
        "mean_actual_first_five_total",
        "signed_error",
        "mae",
        "predicted_first_five_to_full_share",
        "actual_first_five_to_full_share",
        "brier",
    )
    for model in ("v1", "v2"):
        model_summary = (
            authoritative_monitor.get(model, {})
            if isinstance(authoritative_monitor, Mapping)
            else {}
        )
        for direction in ("over", "under", "all"):
            group = (
                model_summary.get(direction, {})
                if isinstance(model_summary, Mapping)
                else {}
            )
            cells = [_monitor_metric_cell(group, name) for name in metric_names]
            lines.append(
                f"| {model.upper()} | {direction} | "
                + " | ".join(cells)
                + " |"
            )
    lines.extend(
        [
            "",
            "## Deprecated Compatibility Monitor",
            "",
            (
                "Deprecated compatibility only - V1 first-five under monitor: "
                f"{monitor.get('eligible_n', 0)}/"
                f"{monitor.get('minimum_sample_size', 30)} eligible"
            ),
            "",
            "## Unscorable Components",
            "",
        ]
    )
    lines.extend(f"- {name}: {count}" for name, count in sorted(unscorable.items()))
    lines.extend(("", "## Games", "", "| game_id | status | grade | score | exclusions |", "| --- | --- | --- | ---: | --- |"))
    for game in data.get("games", ()):
        lines.append(
            f"| {game['game_id']} | {game['status']} | {game.get('script_grade') or '-'} "
            f"| {game.get('script_score') if game.get('script_score') is not None else '-'} "
            f"| {', '.join(game.get('exclusion_reasons', ())) or '-'} |"
        )
    return "\n".join(lines) + "\n"


def _monitor_metric_cell(group: object, metric_name: str) -> str:
    metric = group.get(metric_name) if isinstance(group, Mapping) else None
    if not isinstance(metric, Mapping):
        return "-"
    value = metric.get("value")
    rendered = (
        f"{'-' if value is None else value} "
        f"(n={metric.get('eligible_n', 0)}, excluded={metric.get('excluded_n', 0)})"
    )
    reasons = metric.get("reasons")
    if isinstance(reasons, Mapping) and reasons:
        rendered += "; " + ", ".join(
            f"{reason}:{count}" for reason, count in reasons.items()
        )
    return rendered


def _monitor_reasons(value: object) -> str:
    if not isinstance(value, Mapping) or not value:
        return "none"
    return ", ".join(f"{reason}={count}" for reason, count in value.items())


def _v1_first_five_under_monitor(
    data: Mapping[str, Any],
    monitor_rows: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    if monitor_rows is not None:
        records = []
        for raw in monitor_rows:
            row = validate_first_five_monitor_row(raw)
            if row["model"] != "v1" or row["selected_direction"] != "under":
                continue
            if row["market_line"] is None:
                continue
            actual = float(row["actual_first_five_total"])
            line = float(row["market_line"])
            if actual == line:
                continue
            records.append(
                {
                    "game_id": row["game_id"],
                    "result": "WIN" if actual < line else "LOSS",
                }
            )
        monitor = v1_first_five_under_monitor(
            record["result"] == "WIN" for record in records
        )
        monitor["games"] = records
        monitor["unavailable_audits"] = 0
        return monitor

    records = []
    unavailable_audits = 0
    for game in data.get("games", ()):
        paths = game.get("artifact_paths", {}) if isinstance(game, Mapping) else {}
        audit_path = paths.get("audit") if isinstance(paths, Mapping) else None
        if not isinstance(audit_path, str) or not audit_path:
            unavailable_audits += 1
            continue
        try:
            audit = AuditArtifact.model_validate_json(
                Path(audit_path).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            unavailable_audits += 1
            continue
        for result in audit.market_results:
            if result.market_id != "first-five-total-under":
                continue
            if result.evidence.get("source_model") != "V1":
                continue
            if result.result in {"WIN", "LOSS"}:
                records.append(
                    {
                        "game_id": audit.game_id,
                        "result": result.result,
                    }
                )

    monitor = v1_first_five_under_monitor(
        record["result"] == "WIN" for record in records
    )
    monitor["games"] = records
    monitor["unavailable_audits"] = unavailable_audits
    return monitor


def _games_rows(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "game_id": game["game_id"],
            "status": game["status"],
            "script_grade": game.get("script_grade"),
            "script_score": game.get("script_score"),
            "primary_cause": game.get("primary_cause"),
            "secondary_tags": "|".join(game.get("secondary_tags", ())),
            "exclusion_reasons": "|".join(game.get("exclusion_reasons", ())),
            "pregame_revision": game.get("pregame_revision"),
            "postgame_revision": game.get("postgame_revision"),
            "audit_revision": game.get("audit_revision"),
        }
        for game in data.get("games", ())
    ]


def _cause_rows(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "game_id": game["game_id"],
            "primary_cause": game.get("primary_cause"),
            "secondary_tags": "|".join(game.get("secondary_tags", ())),
            "script_grade": game.get("script_grade"),
            "script_score": game.get("script_score"),
        }
        for game in data.get("games", ())
        if game.get("status") == "SCORED"
    ]


def _write_csv(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    fields = list(rows[0]) if rows else ["game_id"]
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    path.write_text(buffer.getvalue(), encoding="utf-8")


def _band_pair(rows):
    return tuple(sorted((team_id, _total_band(runs)) for team_id, runs in rows))


def _margin_band(margin: int) -> str:
    return "close" if abs(margin) < 3 else "separation"


def _total_band(total: int) -> str:
    return "low" if total < 7 else "neutral" if total <= 10 else "high"


def _normalize_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _normalize_json(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_normalize_json(item) for item in value]
    if hasattr(value, "value"):
        return value.value
    return value


__all__ = [
    "ReportPaths",
    "audit_consistency_errors",
    "validate_audit",
    "write_audit_reports",
]
