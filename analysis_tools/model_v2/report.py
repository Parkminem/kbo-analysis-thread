"""Machine-readable, human-readable, and independent audit validation reports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import csv
import io
import json
from pathlib import Path
from typing import Any

from analysis_tools.model_v2.backfill import BackfillError, BackfillSummary, load_manifest
from analysis_tools.model_v2.evaluate import v1_first_five_under_monitor
from analysis_tools.model_v2.first_five_monitor import (
    first_five_total_monitor,
    validate_first_five_monitor_row,
)
from analysis_tools.model_v2.schemas import AuditArtifact, PostgameArtifact, PregameArtifact
from analysis_tools.model_v2.sources import canonical_json_hash


@dataclass(frozen=True)
class ReportPaths:
    summary_json: Path
    summary_markdown: Path
    games_csv: Path
    causes_csv: Path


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
