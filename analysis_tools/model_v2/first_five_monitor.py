"""Immutable first-five total monitor rows and denominator-aware aggregates."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any

from analysis_tools.model_v2.schemas import (
    JSON_MAX_DEPTH,
    JSON_MAX_NODES,
    PostgameArtifact,
)
from analysis_tools.model_v2.secure_read import (
    SecureReadError,
    TreeReadLimits,
    read_pinned_tree,
)
from analysis_tools.model_v2.snapshots import (
    ArtifactConflictError,
    ArtifactCorruptionError,
    ArtifactRevisionMismatchError,
    ArtifactSelectionCorruptionError,
    UnsafeArtifactPathError,
    read_latest_artifact,
)
from analysis_tools.model_v2.training_store import (
    TrainingStoreError,
    open_root_handle,
)


class FirstFiveMonitorError(ValueError):
    """A first-five monitor artifact does not satisfy its strict contract."""


_ROW_FIELDS = frozenset(
    {
        "schema_version",
        "game_id",
        "game_date",
        "model",
        "pregame_artifact_sha256",
        "market_line",
        "over_probability",
        "under_probability",
        "push_probability",
        "selected_direction",
        "predicted_first_five_total",
        "predicted_full_game_total",
        "actual_first_five_total",
        "actual_full_game_total",
        "official_result_sha256",
    }
)
_V1_MONITOR_FIELDS = frozenset(
    {
        "market_line",
        "over_probability",
        "under_probability",
        "push_probability",
        "predicted_first_five_total",
        "predicted_full_game_total",
    }
)
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_STABLE_ID = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._:-]*[A-Za-z0-9])?")
_NESTED_BUNDLE_MEMBER = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json"
)
_PROBABILITY_TOLERANCE = 2e-6
_MAX_BUILD_BYTES = 64 * 1024 * 1024
_MAX_PUBLICATION_MARKER_BYTES = 64 * 1024
_MAX_PUBLICATION_CHECKSUM_BYTES = 8 * 1024 * 1024
_MAX_PUBLICATION_MEMBER_BYTES = 32 * 1024 * 1024
_MAX_PUBLICATION_TOTAL_BYTES = 256 * 1024 * 1024
_MAX_PUBLICATION_MEMBERS = 4096
_MAX_PUBLICATION_DEPTH = 16
_MAX_TIMESTAMP_DEPTH = JSON_MAX_DEPTH
_MAX_TIMESTAMP_NODES = JSON_MAX_NODES
_V2_TIMESTAMP_AREAS = frozenset(
    {"manifest", "sources", "snapshot", "components"}
)
_V2_MANIFEST_TIMESTAMP_FIELDS = frozenset({"generated_at"})
_V2_SOURCE_TIMESTAMP_FIELDS = frozenset({"captured_at"})
_BUILD_FIELDS = frozenset(
    {
        "schema_version",
        "candidate_n",
        "eligible_n",
        "excluded_n",
        "reasons",
        "exclusions",
        "rows",
    }
)
_EXCLUSION_FIELDS = frozenset({"game_id", "game_date", "model", "reason"})


def validate_first_five_monitor_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and copy one exact ``first-five-monitor-row.v1`` object."""

    if not isinstance(row, Mapping) or set(row) != _ROW_FIELDS:
        raise FirstFiveMonitorError("first-five monitor row fields are invalid")
    value = dict(row)
    if value["schema_version"] != "first-five-monitor-row.v1":
        raise FirstFiveMonitorError("first-five monitor row schema is unsupported")
    if type(value["model"]) is not str or value["model"] not in {"v1", "v2"}:
        raise FirstFiveMonitorError("first-five monitor model is unsupported")
    _validate_game_identity(value["game_id"], value["game_date"])
    for field in ("pregame_artifact_sha256", "official_result_sha256"):
        if type(value[field]) is not str or _SHA256.fullmatch(value[field]) is None:
            raise FirstFiveMonitorError(f"{field} must be a canonical SHA-256")

    for field in (
        "predicted_first_five_total",
        "predicted_full_game_total",
        "actual_first_five_total",
        "actual_full_game_total",
    ):
        _finite_nonnegative(value[field], field)
    if float(value["predicted_first_five_total"]) > float(
        value["predicted_full_game_total"]
    ):
        raise FirstFiveMonitorError(
            "predicted first-five total cannot exceed predicted full-game total"
        )
    if float(value["actual_first_five_total"]) > float(
        value["actual_full_game_total"]
    ):
        raise FirstFiveMonitorError(
            "actual first-five total cannot exceed actual full-game total"
        )

    market_fields = (
        "market_line",
        "over_probability",
        "under_probability",
        "push_probability",
    )
    market_values = tuple(value[field] for field in market_fields)
    if all(item is None for item in market_values):
        if value["selected_direction"] is not None:
            raise FirstFiveMonitorError("missing market line cannot select a direction")
        return value
    if any(item is None for item in market_values):
        raise FirstFiveMonitorError("market line and probabilities must be all set or all null")

    _finite_nonnegative(value["market_line"], "market_line")
    probabilities = tuple(value[field] for field in market_fields[1:])
    for field, probability in zip(market_fields[1:], probabilities):
        number = _strict_number(probability, field)
        if not 0.0 <= number <= 1.0:
            raise FirstFiveMonitorError(f"{field} must be between zero and one")
    if abs(sum(float(item) for item in probabilities) - 1.0) > _PROBABILITY_TOLERANCE:
        raise FirstFiveMonitorError("market probabilities must sum to one")

    expected = _selected_direction(
        float(value["over_probability"]), float(value["under_probability"])
    )
    if value["selected_direction"] != expected:
        raise FirstFiveMonitorError("selected direction contradicts market probabilities")
    return value


def build_first_five_monitor_rows(
    final_root: str | Path,
    postgame_root: str | Path,
) -> dict[str, Any]:
    """Build monitor rows from one immutable final publication and official results."""

    final_root = Path(final_root)
    postgame_root = Path(postgame_root)
    files, checksums, publication_root_identity = _read_monitor_publication(
        final_root
    )
    snapshot_bytes, _snapshot_hash, snapshot_reason = _verified_file(
        files,
        "final-snapshot.json",
        checksums,
        missing_reason="final_snapshot_missing",
    )
    if snapshot_reason is not None:
        raise FirstFiveMonitorError(snapshot_reason)
    snapshot = _json_object(snapshot_bytes, "final snapshot")
    schedules = _schedules(snapshot, final_root)
    marker = _final_marker(files["FINALIZED"], snapshot, final_root)
    published_at = _validate_publication_binding(
        files,
        snapshot,
        final_root,
        marker=marker,
        publication_root_identity=publication_root_identity,
    )

    rows: list[dict[str, Any]] = []
    exclusions: list[dict[str, str]] = []
    reasons: Counter[str] = Counter()
    for schedule in schedules:
        common_reason = None
        if published_at >= schedule["scheduled_first_pitch"]:
            common_reason = "post_first_pitch_artifact"
        postgame = None
        official_hash = None
        if common_reason is None:
            postgame, official_hash, common_reason = _official_result(
                postgame_root, schedule
            )

        for model in ("v1", "v2"):
            if common_reason is not None:
                reasons[common_reason] += 1
                exclusions.append(_exclusion(schedule, model, common_reason))
                continue
            assert postgame is not None and official_hash is not None
            row, reason = _model_row(
                model,
                files,
                checksums,
                schedule,
                postgame,
                official_hash,
            )
            if reason is not None:
                reasons[reason] += 1
                exclusions.append(_exclusion(schedule, model, reason))
            else:
                assert row is not None
                rows.append(row)

    candidate_n = len(schedules) * 2
    return {
        "schema_version": "first-five-monitor-build.v1",
        "candidate_n": candidate_n,
        "eligible_n": len(rows),
        "excluded_n": candidate_n - len(rows),
        "reasons": dict(sorted(reasons.items())),
        "exclusions": exclusions,
        "rows": rows,
    }


def first_five_total_monitor(
    rows: Sequence[Mapping[str, Any]] | Mapping[str, Any],
) -> dict[str, Any]:
    """Aggregate first-five score and market diagnostics by model and direction."""

    validated, source_build = _validated_monitor_input(rows)
    groups: dict[str, dict[str, dict[str, Any]]] = {}
    for model in ("v1", "v2"):
        model_rows = [row for row in validated if row["model"] == model]
        groups[model] = {}
        for direction in ("over", "under", "all"):
            group_rows = (
                model_rows
                if direction == "all"
                else [
                    row
                    for row in model_rows
                    if row["selected_direction"] == direction
                ]
            )
            groups[model][direction] = _monitor_group(
                model_rows, group_rows, direction
            )
    result = {
        "schema_version": "first_five_total_monitor.v1",
        "groups": groups,
    }
    if source_build is not None:
        result["source_build"] = source_build
    return result


def validate_first_five_monitor_build(
    build: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate and copy one strict monitor build envelope."""

    rows, source_build = _validated_build_envelope(build)
    assert source_build is not None
    return {
        "schema_version": source_build["schema_version"],
        "candidate_n": source_build["candidate_n"],
        "eligible_n": source_build["eligible_n"],
        "excluded_n": source_build["excluded_n"],
        "reasons": source_build["reasons"],
        "exclusions": source_build["exclusions"],
        "rows": rows,
    }


def load_first_five_monitor_build(path: str | Path) -> dict[str, Any]:
    """Load one bounded strict-JSON monitor build envelope."""

    source = Path(path)
    flags = os.O_RDONLY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(source, flags)
    except OSError as error:
        raise FirstFiveMonitorError(
            "first-five monitor build cannot be opened safely"
        ) from error
    try:
        raw = _read_monitor_build_fd(fd)
    finally:
        os.close(fd)
    return validate_first_five_monitor_build(
        _json_object(raw, "first-five monitor build")
    )


def _read_monitor_build_fd(fd: int) -> bytes:
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise FirstFiveMonitorError(
                "first-five monitor build must be a single-link regular file"
            )
        if before.st_size > _MAX_BUILD_BYTES:
            raise FirstFiveMonitorError(
                "first-five monitor build exceeds size limit"
            )
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, min(65_536, _MAX_BUILD_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > _MAX_BUILD_BYTES:
                raise FirstFiveMonitorError(
                    "first-five monitor build exceeds size limit"
                )
        after = os.fstat(fd)
    except FirstFiveMonitorError:
        raise
    except OSError as error:
        raise FirstFiveMonitorError(
            "first-five monitor build cannot be read"
        ) from error
    raw = b"".join(chunks)
    if len(raw) != before.st_size or (
        _monitor_file_signature(before) != _monitor_file_signature(after)
    ):
        raise FirstFiveMonitorError(
            "first-five monitor build changed while being read"
        )
    return raw


def _monitor_file_signature(
    file_stat: os.stat_result,
) -> tuple[int, int, int, int, int, int, int]:
    return (
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_mode,
        file_stat.st_nlink,
        file_stat.st_size,
        file_stat.st_mtime_ns,
        file_stat.st_ctime_ns,
    )


def _validated_monitor_input(rows):
    if isinstance(rows, Mapping):
        return _validated_build_envelope(rows)
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)):
        raise FirstFiveMonitorError(
            "first-five monitor input must be rows or a build envelope"
        )
    validated = [validate_first_five_monitor_row(row) for row in rows]
    _reject_duplicate_candidate_rows(validated)
    return validated, None


def _validated_build_envelope(build):
    if set(build) != _BUILD_FIELDS:
        raise FirstFiveMonitorError("first-five monitor build fields are invalid")
    if build.get("schema_version") != "first-five-monitor-build.v1":
        raise FirstFiveMonitorError("first-five monitor build schema is unsupported")

    counts = {}
    for field in ("candidate_n", "eligible_n", "excluded_n"):
        value = build.get(field)
        if type(value) is not int or value < 0:
            raise FirstFiveMonitorError(f"first-five monitor build {field} is invalid")
        counts[field] = value
    if counts["candidate_n"] != counts["eligible_n"] + counts["excluded_n"]:
        raise FirstFiveMonitorError("first-five monitor build counts are inconsistent")

    raw_rows = build.get("rows")
    if not isinstance(raw_rows, Sequence) or isinstance(
        raw_rows, (str, bytes, bytearray)
    ):
        raise FirstFiveMonitorError("first-five monitor build rows are invalid")
    validated = [validate_first_five_monitor_row(row) for row in raw_rows]
    _reject_duplicate_candidate_rows(validated)
    if len(validated) != counts["eligible_n"]:
        raise FirstFiveMonitorError("first-five monitor build eligible count is invalid")

    raw_exclusions = build.get("exclusions")
    if not isinstance(raw_exclusions, Sequence) or isinstance(
        raw_exclusions, (str, bytes, bytearray)
    ):
        raise FirstFiveMonitorError("first-five monitor build exclusions are invalid")
    exclusions = [_validated_exclusion(row) for row in raw_exclusions]
    if len(exclusions) != counts["excluded_n"]:
        raise FirstFiveMonitorError("first-five monitor build excluded count is invalid")

    eligible_keys = {
        (row["game_date"], row["game_id"], row["model"]) for row in validated
    }
    excluded_keys = {
        (row["game_date"], row["game_id"], row["model"]) for row in exclusions
    }
    if len(excluded_keys) != len(exclusions) or eligible_keys & excluded_keys:
        raise FirstFiveMonitorError(
            "first-five monitor build candidate attribution is duplicated"
        )
    if len(eligible_keys | excluded_keys) != counts["candidate_n"]:
        raise FirstFiveMonitorError(
            "first-five monitor build candidate attribution is incomplete"
        )
    candidates_by_game: dict[tuple[str, str], set[str]] = {}
    for game_date, game_id, model in eligible_keys | excluded_keys:
        candidates_by_game.setdefault((game_date, game_id), set()).add(model)
    if any(models != {"v1", "v2"} for models in candidates_by_game.values()):
        raise FirstFiveMonitorError(
            "first-five monitor build candidate attribution must contain "
            "exactly one V1 and one V2 candidate per game"
        )

    eligible_by_game: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in validated:
        eligible_by_game.setdefault(
            (row["game_date"], row["game_id"]), []
        ).append(row)
    for game_rows in eligible_by_game.values():
        if len(game_rows) != 2:
            continue
        official_outcomes = {
            (
                row["official_result_sha256"],
                float(row["actual_first_five_total"]),
                float(row["actual_full_game_total"]),
            )
            for row in game_rows
        }
        if len(official_outcomes) != 1:
            raise FirstFiveMonitorError(
                "same-game monitor rows must share one official outcome"
            )

    raw_reasons = build.get("reasons")
    if not isinstance(raw_reasons, Mapping):
        raise FirstFiveMonitorError("first-five monitor build reasons are invalid")
    reasons = {}
    for reason, count in raw_reasons.items():
        _reason_code(reason)
        if type(count) is not int or count <= 0:
            raise FirstFiveMonitorError("first-five monitor build reason count is invalid")
        reasons[reason] = count
    expected_reasons = dict(sorted(Counter(row["reason"] for row in exclusions).items()))
    if dict(sorted(reasons.items())) != expected_reasons:
        raise FirstFiveMonitorError("first-five monitor build reasons are inconsistent")

    source_build = {
        "schema_version": build["schema_version"],
        **counts,
        "reasons": expected_reasons,
        "exclusions": exclusions,
    }
    return validated, source_build


def _validated_exclusion(row):
    if not isinstance(row, Mapping) or set(row) != _EXCLUSION_FIELDS:
        raise FirstFiveMonitorError("first-five monitor exclusion fields are invalid")
    value = dict(row)
    _validate_game_identity(value["game_id"], value["game_date"])
    if type(value["model"]) is not str or value["model"] not in {"v1", "v2"}:
        raise FirstFiveMonitorError("first-five monitor exclusion model is invalid")
    _reason_code(value["reason"])
    return value


def _reason_code(value):
    if type(value) is not str or _STABLE_ID.fullmatch(value) is None:
        raise FirstFiveMonitorError("first-five monitor exclusion reason is invalid")


def _reject_duplicate_candidate_rows(rows):
    keys = [(row["game_date"], row["game_id"], row["model"]) for row in rows]
    if len(keys) != len(set(keys)):
        raise FirstFiveMonitorError("duplicate first-five monitor candidate row")


def _exclusion(schedule, model, reason):
    return {
        "game_id": schedule["game_id"],
        "game_date": schedule["game_date"],
        "model": model,
        "reason": reason,
    }


def _monitor_group(model_rows, rows, direction):
    selected = [row for row in model_rows if row["selected_direction"] is not None]
    direction_reasons = Counter(
        _direction_exclusion_reason(row)
        for row in model_rows
        if row["selected_direction"] is None
    )
    direction_n = (
        len(selected)
        if direction == "all"
        else sum(row["selected_direction"] == direction for row in selected)
    )
    direction_value = direction_n / len(selected) if selected else None

    hit_values = []
    brier_values = []
    market_reasons: Counter[str] = Counter()
    for row in rows:
        exclusion = _market_metric_exclusion(row)
        if exclusion is not None:
            market_reasons[exclusion] += 1
            continue
        selected_direction = row["selected_direction"]
        actual = float(row["actual_first_five_total"])
        line = float(row["market_line"])
        hit = actual > line if selected_direction == "over" else actual < line
        hit_values.append(float(hit))
        probability = float(row[f"{selected_direction}_probability"])
        brier_values.append((probability - float(hit)) ** 2)

    predicted_shares = []
    predicted_share_reasons: Counter[str] = Counter()
    actual_shares = []
    actual_share_reasons: Counter[str] = Counter()
    for row in rows:
        predicted_full = float(row["predicted_full_game_total"])
        if predicted_full > 0.0:
            predicted_shares.append(
                float(row["predicted_first_five_total"]) / predicted_full
            )
        else:
            predicted_share_reasons["zero_predicted_full_game_total"] += 1
        actual_full = float(row["actual_full_game_total"])
        if actual_full > 0.0:
            actual_shares.append(float(row["actual_first_five_total"]) / actual_full)
        else:
            actual_share_reasons["zero_actual_full_game_total"] += 1

    predicted = [float(row["predicted_first_five_total"]) for row in rows]
    actual = [float(row["actual_first_five_total"]) for row in rows]
    errors = [one - two for one, two in zip(predicted, actual)]
    return {
        "sample_size": _metric(float(len(rows)), len(rows), 0),
        "direction_share": _metric(
            direction_value,
            len(selected),
            len(model_rows) - len(selected),
            direction_reasons,
        ),
        "hit_rate": _metric(
            _mean(hit_values), len(hit_values), len(rows) - len(hit_values), market_reasons
        ),
        "mean_predicted_first_five_total": _metric(
            _mean(predicted), len(predicted), 0
        ),
        "mean_actual_first_five_total": _metric(_mean(actual), len(actual), 0),
        "signed_error": _metric(_mean(errors), len(errors), 0),
        "mae": _metric(
            _mean([abs(value) for value in errors]), len(errors), 0
        ),
        "predicted_first_five_to_full_share": _metric(
            _mean(predicted_shares),
            len(predicted_shares),
            len(rows) - len(predicted_shares),
            predicted_share_reasons,
        ),
        "actual_first_five_to_full_share": _metric(
            _mean(actual_shares),
            len(actual_shares),
            len(rows) - len(actual_shares),
            actual_share_reasons,
        ),
        "brier": _metric(
            _mean(brier_values),
            len(brier_values),
            len(rows) - len(brier_values),
            market_reasons,
        ),
    }


def _model_row(model, files, checksums, schedule, postgame, official_hash):
    relative = (
        f"sources/v1/{schedule['game_id']}.json"
        if model == "v1"
        else (
            f"derived/v2-output/{schedule['game_date']}/"
            f"{schedule['game_id']}.json"
        )
    )
    raw, source_hash, reason = _verified_file(
        files,
        relative,
        checksums,
        missing_reason=f"{model}_artifact_missing",
    )
    if reason is not None:
        return None, reason
    try:
        artifact = _json_object(raw, f"{model} artifact")
    except FirstFiveMonitorError:
        return None, f"{model}_artifact_invalid"
    identity_reason = _artifact_identity_reason(artifact, schedule, model)
    if identity_reason is not None:
        return None, identity_reason
    try:
        market, predicted_first, predicted_full = (
            _v1_values(artifact) if model == "v1" else _v2_values(artifact)
        )
    except _CandidateError as error:
        return None, error.reason

    line, over, under, push = market
    row = {
        "schema_version": "first-five-monitor-row.v1",
        "game_id": schedule["game_id"],
        "game_date": schedule["game_date"],
        "model": model,
        "pregame_artifact_sha256": source_hash,
        "market_line": line,
        "over_probability": over,
        "under_probability": under,
        "push_probability": push,
        "selected_direction": (
            None if line is None else _selected_direction(float(over), float(under))
        ),
        "predicted_first_five_total": predicted_first,
        "predicted_full_game_total": predicted_full,
        "actual_first_five_total": (
            postgame.first_five_score.home + postgame.first_five_score.away
        ),
        "actual_full_game_total": postgame.final_score.home + postgame.final_score.away,
        "official_result_sha256": official_hash,
    }
    try:
        return validate_first_five_monitor_row(row), None
    except FirstFiveMonitorError:
        return None, f"{model}_monitor_fields_invalid"


def _v1_values(artifact):
    direct_present = "first_five_monitor" in artifact
    numeric = artifact.get("numeric")
    nested_present = isinstance(numeric, Mapping) and "first_five_monitor" in numeric
    if not direct_present and not nested_present:
        raise _CandidateError("v1_required_fields_missing")
    if direct_present and nested_present:
        raise _CandidateError("v1_required_fields_invalid")
    monitor = (
        artifact["first_five_monitor"]
        if direct_present
        else numeric["first_five_monitor"]
    )
    if not isinstance(monitor, Mapping):
        raise _CandidateError("v1_required_fields_invalid")
    if not _V1_MONITOR_FIELDS.issubset(monitor):
        raise _CandidateError("v1_required_fields_missing")
    if set(monitor) != _V1_MONITOR_FIELDS:
        raise _CandidateError("v1_required_fields_invalid")
    values = tuple(monitor[field] for field in (
        "market_line",
        "over_probability",
        "under_probability",
        "push_probability",
        "predicted_first_five_total",
        "predicted_full_game_total",
    ))
    if any(not _is_finite_nonnegative(value) for value in values):
        raise _CandidateError("v1_required_fields_invalid")
    probabilities = values[1:4]
    if (
        any(float(value) > 1.0 for value in probabilities)
        or abs(sum(float(value) for value in probabilities) - 1.0)
        > _PROBABILITY_TOLERANCE
    ):
        raise _CandidateError("v1_required_fields_invalid")
    return values[:4], values[4], values[5]


def _v2_values(artifact):
    baseball = artifact.get("baseball_projection")
    score_summary = baseball.get("score_summary") if isinstance(baseball, Mapping) else None
    first = score_summary.get("first_five_total") if isinstance(score_summary, Mapping) else None
    full = score_summary.get("full_game_total") if isinstance(score_summary, Mapping) else None
    if not isinstance(first, Mapping) or not isinstance(full, Mapping):
        raise _CandidateError("v2_required_fields_missing")
    predicted_first = first.get("mean")
    predicted_full = full.get("mean")
    if not _is_finite_nonnegative(predicted_first) or not _is_finite_nonnegative(predicted_full):
        raise _CandidateError("nonfinite_projection")

    market_evaluation = artifact.get("market_evaluation")
    products = (
        market_evaluation.get("products")
        if isinstance(market_evaluation, Mapping)
        else None
    )
    product = products.get("first_five_total") if isinstance(products, Mapping) else None
    if product is None or (isinstance(product, Mapping) and product.get("available") is False):
        market = (None, None, None, None)
    else:
        if not isinstance(product, Mapping) or product.get("available") is not True:
            raise _CandidateError("v2_market_fields_invalid")
        probabilities = product.get("probabilities")
        if not isinstance(probabilities, Mapping) or set(probabilities) != {
            "over", "under", "push"
        }:
            raise _CandidateError("v2_market_fields_invalid")
        market = (
            product.get("line"),
            probabilities["over"],
            probabilities["under"],
            probabilities["push"],
        )
        if any(not _is_finite_nonnegative(value) for value in market):
            raise _CandidateError("v2_market_fields_invalid")
        if (
            any(float(value) > 1.0 for value in market[1:])
            or abs(sum(float(value) for value in market[1:]) - 1.0)
            > _PROBABILITY_TOLERANCE
        ):
            raise _CandidateError("v2_market_fields_invalid")
    return market, predicted_first, predicted_full


def _artifact_identity_reason(artifact, schedule, model):
    if artifact.get("game_id") != schedule["game_id"]:
        return "identity_mismatch"
    if model == "v1":
        if (
            "game_date" in artifact
            and artifact.get("game_date") != schedule["game_date"]
        ):
            return "identity_mismatch"
        timing_reason = _artifact_timing_reason(artifact, schedule)
        if timing_reason is not None:
            return timing_reason
        if (
            artifact.get("away_team_id") != schedule["away_team_id"]
            or artifact.get("home_team_id") != schedule["home_team_id"]
        ):
            return "identity_mismatch"
        return None

    if artifact.get("game_date") != schedule["game_date"]:
        return "identity_mismatch"
    timing_reason = _v2_artifact_timing_reason(artifact, schedule)
    if timing_reason is not None:
        return timing_reason

    baseball = artifact.get("baseball_projection")
    if not isinstance(baseball, Mapping):
        return "v2_required_fields_missing"
    for segment_name in ("full_game", "first_five"):
        segment = baseball.get(segment_name)
        if not isinstance(segment, Mapping):
            return "v2_required_fields_missing"
        if (
            segment.get("away_team") != schedule["away_team_id"]
            or segment.get("home_team") != schedule["home_team_id"]
        ):
            return "identity_mismatch"
    return None


def _artifact_timing_reason(artifact, schedule):
    if "scheduled_first_pitch" not in artifact:
        return "source_scheduled_first_pitch_missing"
    if artifact.get("scheduled_first_pitch") != schedule["scheduled_first_pitch_raw"]:
        return "source_scheduled_first_pitch_mismatch"

    timestamp_fields = tuple(
        field for field in ("generated_at", "stored_at") if field in artifact
    )
    if not timestamp_fields:
        return "source_timestamp_missing"
    try:
        source_timestamps = tuple(
            _aware_datetime(artifact[field], field) for field in timestamp_fields
        )
    except FirstFiveMonitorError:
        return "source_timestamp_invalid"
    if any(timestamp >= schedule["scheduled_first_pitch"] for timestamp in source_timestamps):
        return "post_first_pitch_source"
    return None


def _v2_artifact_timing_reason(artifact, schedule):
    try:
        return _v2_artifact_timing_reason_impl(artifact, schedule)
    except RecursionError:
        return "source_timestamp_invalid"


def _v2_artifact_timing_reason_impl(artifact, schedule):
    if "scheduled_first_pitch" not in artifact:
        return "source_scheduled_first_pitch_missing"
    if artifact.get("scheduled_first_pitch") != schedule["scheduled_first_pitch_raw"]:
        return "source_scheduled_first_pitch_mismatch"

    provenance = artifact.get("provenance")
    if not isinstance(provenance, Mapping):
        return "source_timestamp_missing"
    timestamps = provenance.get("source_timestamps")
    if not isinstance(timestamps, Mapping):
        return "source_timestamp_missing"
    if not _V2_TIMESTAMP_AREAS.issubset(timestamps):
        return "source_timestamp_missing"
    if set(timestamps) != _V2_TIMESTAMP_AREAS:
        return "source_timestamp_invalid"

    manifest = timestamps.get("manifest")
    sources = timestamps.get("sources")
    snapshot = timestamps.get("snapshot")
    components = timestamps.get("components")
    source_hashes = provenance.get("source_hashes")
    top_level_timestamp_fields = tuple(
        field for field in ("generated_at", "stored_at") if field in artifact
    )
    if (
        not isinstance(manifest, Mapping)
        or not isinstance(sources, Mapping)
        or not sources
        or not isinstance(snapshot, Mapping)
        or not isinstance(components, Mapping)
        or any(artifact[field] is None for field in top_level_timestamp_fields)
    ):
        return "source_timestamp_missing"
    if set(manifest) - _V2_MANIFEST_TIMESTAMP_FIELDS:
        return "source_timestamp_invalid"
    if manifest.get("generated_at") is None:
        return "source_timestamp_missing"
    if source_hashes is None:
        return "source_timestamp_missing"
    if type(source_hashes) is not list:
        return "source_timestamp_invalid"
    if not source_hashes:
        return "source_timestamp_missing"
    if any(not isinstance(details, Mapping) for details in sources.values()):
        return "source_timestamp_missing"
    if any(
        set(details) - _V2_SOURCE_TIMESTAMP_FIELDS
        for details in sources.values()
    ):
        return "source_timestamp_invalid"
    if any(details.get("captured_at") is None for details in sources.values()):
        return "source_timestamp_missing"
    if (
        any(
            type(value) is not str or _SHA256.fullmatch(value) is None
            for value in source_hashes
        )
        or source_hashes != sorted(set(source_hashes))
        or any(
            type(value) is not str or _SHA256.fullmatch(value) is None
            for value in sources
        )
    ):
        return "source_timestamp_invalid"
    if set(sources) != set(source_hashes):
        return "source_timestamp_missing"

    timestamp_roots = [
        (artifact[field], False)
        for field in top_level_timestamp_fields
    ]
    timestamp_roots.extend(
        (
            (manifest, False),
            (sources, False),
            (snapshot, True),
            (components, True),
        )
    )
    for details in components.values():
        if not isinstance(details, Mapping) or not details:
            return "source_timestamp_missing"
    raw_timestamps, traversal_reason = _bounded_timestamp_leaves(
        timestamp_roots
    )
    if traversal_reason is not None:
        return traversal_reason
    assert raw_timestamps is not None
    try:
        parsed = tuple(
            _aware_datetime(value, "v2 source timestamp")
            for value in raw_timestamps
        )
    except FirstFiveMonitorError:
        return "source_timestamp_invalid"
    if any(value >= schedule["scheduled_first_pitch"] for value in parsed):
        return "post_first_pitch_source"
    return None


def _bounded_timestamp_leaves(roots):
    stack = [
        (value, 0, allow_empty)
        for value, allow_empty in reversed(roots)
    ]
    seen_containers = set()
    leaves = []
    node_count = 0
    try:
        while stack:
            value, depth, allow_empty = stack.pop()
            if depth > _MAX_TIMESTAMP_DEPTH:
                return None, "source_timestamp_invalid"
            node_count += 1
            if node_count > _MAX_TIMESTAMP_NODES:
                return None, "source_timestamp_invalid"

            is_mapping = isinstance(value, Mapping)
            is_sequence = isinstance(value, Sequence) and not isinstance(
                value, (str, bytes, bytearray)
            )
            if is_mapping or is_sequence:
                identity = id(value)
                if identity in seen_containers:
                    return None, "source_timestamp_invalid"
                seen_containers.add(identity)
                nested_values = (
                    tuple(value.values()) if is_mapping else tuple(value)
                )
                if not nested_values:
                    if allow_empty:
                        continue
                    return None, "source_timestamp_missing"
                stack.extend(
                    (nested, depth + 1, False)
                    for nested in reversed(nested_values)
                )
            elif value is None:
                return None, "source_timestamp_missing"
            else:
                leaves.append(value)
    except RecursionError:
        return None, "source_timestamp_invalid"
    return leaves, None


def _official_result(postgame_root, schedule):
    try:
        artifact, record = read_latest_artifact(
            _artifact_store_root(postgame_root, schedule["game_date"]),
            "postgame",
            schedule["game_id"],
            game_date=_iso_date(schedule["game_date"]),
        )
    except ArtifactRevisionMismatchError:
        return None, None, "official_result_hash_mismatch"
    except ArtifactSelectionCorruptionError:
        return None, None, "official_result_corrupt"
    except FileNotFoundError:
        return None, None, "official_result_missing"
    except (UnsafeArtifactPathError, ArtifactConflictError):
        return None, None, "official_result_immutable_read_failed"
    except ArtifactCorruptionError:
        return None, None, "official_result_manifest_invalid"
    if not isinstance(artifact, PostgameArtifact):
        return None, None, "official_result_invalid"
    postgame = artifact
    if postgame.game_id != schedule["game_id"] or (
        postgame.away_team.team_id != schedule["away_team_id"]
        or postgame.home_team.team_id != schedule["home_team_id"]
    ):
        return None, None, "identity_mismatch"
    if getattr(postgame.official_status, "value", postgame.official_status) != "FINAL":
        return None, None, "official_result_not_final"
    innings = {line.inning: line for line in postgame.inning_scores}
    if (
        postgame.final_score is None
        or postgame.first_five_score is None
        or any(
            inning not in innings or innings[inning].home is None
            for inning in range(1, 6)
        )
    ):
        return None, None, "missing_official_innings"
    return postgame, record.revision, None


def _artifact_store_root(postgame_root, game_date):
    path = Path(postgame_root).absolute()
    if path.name == game_date and path.parent.name == "postgame":
        return path.parent.parent
    return path


def _schedules(snapshot, final_root):
    if snapshot.get("schema_version") != "kbo-pregame-snapshot.v1":
        raise FirstFiveMonitorError("final snapshot schema is unsupported")
    game_date = snapshot.get("game_date")
    _iso_date(game_date)
    if final_root.parent.name != game_date:
        raise FirstFiveMonitorError("final snapshot date does not match its path")
    games = snapshot.get("games")
    if not isinstance(games, Sequence) or isinstance(games, (str, bytes, bytearray)):
        raise FirstFiveMonitorError("final snapshot games must be a sequence")
    schedules = []
    seen = set()
    for game in games:
        if not isinstance(game, Mapping):
            raise FirstFiveMonitorError("final snapshot game must be an object")
        if game.get("game_date") != game_date:
            raise FirstFiveMonitorError("schedule game date is inconsistent")
        game_id = game.get("game_id")
        _validate_game_identity(game_id, game_date)
        if game_id in seen:
            raise FirstFiveMonitorError("schedule game IDs must be unique")
        seen.add(game_id)
        away = _stable_text(game.get("away_team_id"), "away_team_id")
        home = _stable_text(game.get("home_team_id"), "home_team_id")
        if away == home:
            raise FirstFiveMonitorError("schedule teams must differ")
        first_pitch_raw = game.get("scheduled_first_pitch")
        first_pitch = _aware_datetime(first_pitch_raw, "scheduled_first_pitch")
        if first_pitch.date().isoformat() != game_date:
            raise FirstFiveMonitorError("scheduled first pitch date is inconsistent")
        schedules.append(
            {
                "game_id": game_id,
                "game_date": game_date,
                "away_team_id": away,
                "home_team_id": home,
                "scheduled_first_pitch": first_pitch,
                "scheduled_first_pitch_raw": first_pitch_raw,
            }
        )
    return schedules


def _publication_snapshot_hook(stage, root, relative):
    """Deterministic test hook at immutable publication read boundaries."""


def _publication_member_limit(relative):
    if relative == "FINALIZED":
        return _MAX_PUBLICATION_MARKER_BYTES
    if relative.endswith("SHA256SUMS"):
        return _MAX_PUBLICATION_CHECKSUM_BYTES
    return _MAX_PUBLICATION_MEMBER_BYTES


def _read_monitor_publication(final_root):
    try:
        snapshot = read_pinned_tree(
            final_root,
            limits=TreeReadLimits(
                max_file_bytes=_MAX_PUBLICATION_MEMBER_BYTES,
                max_total_bytes=_MAX_PUBLICATION_TOTAL_BYTES,
                max_members=_MAX_PUBLICATION_MEMBERS,
                max_depth=_MAX_PUBLICATION_DEPTH,
            ),
            label="pregame publication",
            file_limit=_publication_member_limit,
            hook=_publication_snapshot_hook,
        )
    except SecureReadError as error:
        raise FirstFiveMonitorError("publication_checksums_invalid") from error
    files = dict(snapshot.files)
    if "FINALIZED" not in files or "SHA256SUMS" not in files:
        raise FirstFiveMonitorError("publication_checksums_invalid")
    try:
        checksums = _checksum_manifest(files["SHA256SUMS"])
        actual = set(files) - {"FINALIZED", "SHA256SUMS"}
        if set(checksums) != actual:
            raise FirstFiveMonitorError("checksum_manifest_invalid")
        if any(
            hashlib.sha256(files[name]).hexdigest() != digest
            for name, digest in checksums.items()
        ):
            raise FirstFiveMonitorError("pregame_bundle_hash_mismatch")
        _verify_nested_bundle_checksum(files)
    except FirstFiveMonitorError as error:
        raise FirstFiveMonitorError("publication_checksums_invalid") from error
    return files, checksums, snapshot.root_identity


def _final_marker(raw, snapshot, final_root):
    marker = _json_object(raw, "final marker")
    if set(marker) != {"schema_version", "run_id", "game_date", "published_at"}:
        raise FirstFiveMonitorError("final_marker_invalid")
    if (
        marker.get("schema_version") != "pregame-final-marker.v1"
        or type(marker.get("run_id")) is not str
        or not marker["run_id"]
        or type(marker.get("game_date")) is not str
        or marker.get("game_date") != snapshot.get("game_date")
        or final_root.parent.name != marker.get("game_date")
    ):
        raise FirstFiveMonitorError("final_marker_invalid")
    try:
        date.fromisoformat(marker["game_date"])
    except ValueError as error:
        raise FirstFiveMonitorError("final_marker_invalid") from error
    return marker


def _checksum_manifest(raw, *, allow_empty=False):
    try:
        lines = raw.decode("ascii").splitlines()
    except UnicodeError as error:
        raise FirstFiveMonitorError("checksum_manifest_invalid") from error
    checksums = {}
    for line in lines:
        try:
            digest, relative = line.split("  ", 1)
        except ValueError as error:
            raise FirstFiveMonitorError("checksum_manifest_invalid") from error
        relative_path = PurePosixPath(relative)
        if (
            len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
            or not relative
            or relative_path.is_absolute()
            or ".." in relative_path.parts
            or relative in checksums
        ):
            raise FirstFiveMonitorError("checksum_manifest_invalid")
        checksums[relative] = digest
    if not checksums and not allow_empty:
        raise FirstFiveMonitorError("checksum_manifest_invalid")
    return checksums


def _verified_file(files, relative, checksums, *, missing_reason):
    raw = files.get(relative)
    if raw is None:
        return None, None, missing_reason
    if relative not in checksums:
        return None, None, "pregame_artifact_checksum_missing"
    digest = hashlib.sha256(raw).hexdigest()
    if digest != checksums[relative]:
        return None, None, "pregame_artifact_hash_mismatch"
    return raw, "sha256:" + digest, None


def _verify_nested_bundle_checksum(files):
    marker_name = "v2-input/SHA256SUMS"
    marker = files.get(marker_name)
    if marker is None:
        return
    declared = _checksum_manifest(marker, allow_empty=True)
    if any(_NESTED_BUNDLE_MEMBER.fullmatch(name) is None for name in declared):
        raise FirstFiveMonitorError("checksum_manifest_invalid")
    actual = {
        name.removeprefix("v2-input/")
        for name in files
        if name.startswith("v2-input/")
        and name != marker_name
        and "/" not in name.removeprefix("v2-input/")
    }
    if set(declared) != actual or any(
        hashlib.sha256(files[f"v2-input/{name}"]).hexdigest() != digest
        for name, digest in declared.items()
    ):
        raise FirstFiveMonitorError("pregame_bundle_hash_mismatch")


def _validate_publication_binding(
    files,
    snapshot,
    final_root,
    *,
    marker,
    publication_root_identity,
):
    try:
        pipeline = _json_object(files["pipeline-run.json"], "published pipeline run")
        build = _json_object(
            files["PUBLICATION-BUILD.json"], "publication build marker"
        )
        game_date = date.fromisoformat(marker["game_date"])
        inputs = build.get("inputs")
        publication = pipeline.get("publication")
        expected_artifacts = {
            name: hashlib.sha256(payload).hexdigest()
            for name, payload in files.items()
            if name not in {
                "PUBLICATION-BUILD.json",
                "FINALIZED",
                "SHA256SUMS",
            }
        }
        staging_root_bound = _directory_has_identity(
            pipeline.get("staging_root"), publication_root_identity
        )
        if (
            marker.get("game_date") != snapshot.get("game_date")
            or final_root.parent.name != marker.get("game_date")
            or not isinstance(inputs, dict)
            or set(build)
            != {
                "schema_version",
                "build_key",
                "inputs",
                "artifact_checksums",
            }
            or build.get("schema_version") != "pregame-publication-build.v1"
            or inputs.get("run_id") != marker.get("run_id")
            or inputs.get("game_date") != game_date.isoformat()
            or build.get("build_key")
            != hashlib.sha256(_canonical_json_bytes(inputs)).hexdigest()
            or build.get("artifact_checksums") != expected_artifacts
            or pipeline.get("schema_version") != "pregame-pipeline-run.v1"
            or pipeline.get("status") != "complete"
            or pipeline.get("run_id") != marker.get("run_id")
            or pipeline.get("game_date") != game_date.isoformat()
            or not isinstance(publication, dict)
            or set(publication)
            != {
                "published_at",
                "immutable_root",
                "frozen_input_hash",
                "build_key",
                "build_input_hash",
                "source_tree_hash",
                "v1_capture_hashes",
                "fitted_artifact_hash",
                "config_hash",
            }
            or publication.get("published_at") != marker.get("published_at")
            or publication.get("immutable_root")
            != f"data/pregame/{game_date.isoformat()}/final"
            or publication.get("frozen_input_hash")
            != inputs.get("frozen_input_hash")
            or publication.get("build_key") != build.get("build_key")
            or publication.get("build_input_hash")
            != "sha256:" + hashlib.sha256(_canonical_json_bytes(inputs)).hexdigest()
            or publication.get("source_tree_hash")
            != inputs.get("source_tree_hash")
            or publication.get("v1_capture_hashes")
            != inputs.get("v1_capture_hashes")
            or publication.get("fitted_artifact_hash")
            != inputs.get("fitted_artifact_hash")
            or publication.get("config_hash") != inputs.get("config_hash")
            or not staging_root_bound
        ):
            raise FirstFiveMonitorError("publication_binding_invalid")
        return _aware_datetime(marker.get("published_at"), "published_at")
    except (KeyError, TypeError, UnicodeError, ValueError) as error:
        raise FirstFiveMonitorError("publication_binding_invalid") from error


def _directory_has_identity(path, expected_identity):
    if type(path) is not str or not path:
        return False
    handle = None
    try:
        handle = open_root_handle(path)
        if _directory_identity(os.fstat(handle.root_fd)) != expected_identity:
            return False
        handle.verify()
        return True
    except (OSError, TrainingStoreError):
        return False
    finally:
        if handle is not None:
            handle.close()


def _directory_identity(value):
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _canonical_json_bytes(value):
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _json_object(raw, label):
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise FirstFiveMonitorError(f"{label} contains duplicate keys")
            result[key] = value
        return result

    def reject_constant(value):
        raise FirstFiveMonitorError(f"{label} contains nonfinite JSON: {value}")

    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=object_pairs,
            parse_constant=reject_constant,
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise FirstFiveMonitorError(f"{label} is not strict JSON") from error
    if not isinstance(value, dict):
        raise FirstFiveMonitorError(f"{label} must be an object")
    return value


def _market_metric_exclusion(row):
    if row["market_line"] is None:
        return "market_line_unavailable"
    if row["selected_direction"] is None:
        return "direction_tied"
    if float(row["actual_first_five_total"]) == float(row["market_line"]):
        return "push"
    return None


def _direction_exclusion_reason(row):
    return (
        "market_line_unavailable"
        if row["market_line"] is None
        else "direction_tied"
    )


def _selected_direction(over, under):
    if over == under:
        return None
    return "over" if over > under else "under"


def _metric(value, eligible_n, excluded_n, reasons=()):
    normalized = (
        dict(sorted(reasons.items()))
        if isinstance(reasons, Mapping)
        else dict(sorted(Counter(reasons).items()))
    )
    if value is None:
        rendered_value = None
    else:
        rendered_value = float(value)
        if not math.isfinite(rendered_value):
            raise FirstFiveMonitorError("first-five monitor aggregate is nonfinite")
        rendered_value = round(rendered_value, 6)
    return {
        "value": rendered_value,
        "eligible_n": eligible_n,
        "excluded_n": excluded_n,
        "reasons": normalized,
    }


def _mean(values):
    if not values:
        return None
    try:
        value = math.fsum(values) / len(values)
    except (OverflowError, ValueError) as error:
        raise FirstFiveMonitorError(
            "first-five monitor aggregate overflow"
        ) from error
    if not math.isfinite(value):
        raise FirstFiveMonitorError("first-five monitor aggregate is nonfinite")
    return value


def _validate_game_identity(game_id, game_date):
    _stable_text(game_id, "game_id")
    _iso_date(game_date)


def _iso_date(value):
    if type(value) is not str:
        raise FirstFiveMonitorError("game_date must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise FirstFiveMonitorError("game_date must be an ISO date") from error
    if parsed.isoformat() != value:
        raise FirstFiveMonitorError("game_date must be canonical")
    return parsed


def _aware_datetime(value, label):
    if type(value) is not str:
        raise FirstFiveMonitorError(f"{label} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise FirstFiveMonitorError(f"{label} must be an ISO timestamp") from error
    if parsed.utcoffset() is None:
        raise FirstFiveMonitorError(f"{label} must include a UTC offset")
    return parsed


def _stable_text(value, label):
    if type(value) is not str or _STABLE_ID.fullmatch(value) is None:
        raise FirstFiveMonitorError(f"{label} must be a stable identifier")
    return value


def _strict_number(value, label):
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise FirstFiveMonitorError(f"{label} must be finite numeric")
    return float(value)


def _finite_nonnegative(value, label):
    number = _strict_number(value, label)
    if number < 0.0:
        raise FirstFiveMonitorError(f"{label} must be nonnegative")
    return number


def _is_finite_nonnegative(value):
    return (
        type(value) in (int, float)
        and math.isfinite(float(value))
        and float(value) >= 0.0
    )


class _CandidateError(Exception):
    def __init__(self, reason):
        self.reason = reason


__all__ = [
    "FirstFiveMonitorError",
    "build_first_five_monitor_rows",
    "first_five_total_monitor",
    "load_first_five_monitor_build",
    "validate_first_five_monitor_build",
    "validate_first_five_monitor_row",
]
