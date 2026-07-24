"""Materialize one authoritative V1 slate as validated per-game captures."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
import fcntl
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

from analysis_tools.model_v2.v1_shadow import (
    V1_CAPTURE_SCHEMA_VERSION,
    canonical_json_hash,
    write_v1_capture,
)
from analysis_tools.pregame_pipeline.v1_adapter import validate_v1_binding


_SLATE_SCHEMA = "v1-pregame-slate.v1"
_SLATE_FIELDS = {
    "schema_version",
    "game_date",
    "frozen_input_hash",
    "generated_at",
    "games",
}
_GAME_FIELDS = {
    "game_id",
    "side",
    "run_line",
    "first_five",
    "totals",
    "explicit_score",
    "priority_scores",
    "narrative",
}
_HASH = re.compile(r"sha256:[0-9a-f]{64}")
_SAFE_GAME_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
_WINNING_PRODUCTS = {
    "first_five",
    "first_five_side",
    "full_game_side",
    "moneyline",
    "run_line",
    "side",
}


def validate_v1_slate(payload, binding):
    if not isinstance(payload, Mapping):
        raise ValueError("V1 slate must be an object")
    _validate_finite_json(payload)
    if payload.get("schema_version") != _SLATE_SCHEMA:
        raise ValueError("unsupported V1 slate schema")
    _require_exact_fields(payload, _SLATE_FIELDS, "V1 slate")
    if not isinstance(binding, Mapping) or not binding:
        raise ValueError("V1 binding must be a non-empty mapping")
    games = payload["games"]
    if not isinstance(games, list):
        raise ValueError("V1 slate games must be a list")
    game_ids = [
        row.get("game_id") if isinstance(row, Mapping) else None
        for row in games
    ]
    if (
        any(not isinstance(game_id, str) for game_id in game_ids)
        or len(game_ids) != len(set(game_ids))
        or set(game_ids) != set(binding)
    ):
        raise ValueError("V1 slate game set mismatch")
    game_date = _game_date(payload.get("game_date"))
    frozen_input_hash = _hash_value(
        payload.get("frozen_input_hash"), "frozen input hash"
    )
    generated_at = _kst_timestamp(
        payload.get("generated_at"), "V1 slate generated_at"
    )
    for row, game_id in zip(games, game_ids, strict=True):
        _safe_game_id(game_id)
        identity = _binding_identity(binding[game_id], game_id)
        first_pitch = _kst_timestamp(
            identity["scheduled_first_pitch"],
            f"{game_id}: scheduled first pitch",
        )
        if first_pitch.date() != game_date:
            raise ValueError("V1 slate game date mismatch")
        if generated_at >= first_pitch:
            raise ValueError(
                f"{game_id}: V1 slate must be generated before first pitch"
            )
        if identity["frozen_input_hash"] != frozen_input_hash:
            raise ValueError(f"{game_id}: frozen input hash mismatch")
        _validate_game(row, identity)
    return payload


def materialize_v1_captures(payload, binding, output):
    slate = validate_v1_slate(payload, binding)
    root = Path(output)
    artifacts = []
    for row in sorted(slate["games"], key=lambda item: item["game_id"]):
        game_id = row["game_id"]
        identity = _binding_identity(binding[game_id], game_id)
        artifact = _capture(row, slate, identity)
        validate_v1_binding(
            artifact,
            game_identity=identity,
            frozen_input_hash=identity["frozen_input_hash"],
        )
        artifacts.append(artifact)
    _publish_capture_root(root, artifacts)
    return root


def _validate_game(row, identity):
    if not isinstance(row, Mapping):
        raise ValueError("V1 slate game must be an object")
    _require_exact_fields(row, _GAME_FIELDS, "V1 slate game")
    teams = (identity["away_team_id"], identity["home_team_id"])
    side = _team_selection(row.get("side"), teams)
    first_five = _team_selection(row.get("first_five"), teams)
    run_line = row.get("run_line")
    if not isinstance(run_line, Mapping):
        raise ValueError("V1 run line must be an object")
    _require_exact_fields(run_line, {"team_id", "line"}, "V1 run line")
    run_line_team = _team_selection(run_line.get("team_id"), teams)
    line = run_line.get("line")
    if type(line) not in (int, float) or float(line) not in {-1.5, 1.5}:
        raise ValueError("V1 run line must be exactly +/-1.5")
    if side != run_line_team:
        raise ValueError("side and run-line direction conflict")
    totals = row.get("totals")
    if not isinstance(totals, Mapping):
        raise ValueError("V1 totals must be an object")
    _require_exact_fields(
        totals, {"full_game", "first_five"}, "V1 totals"
    )
    if any(value not in {"over", "under"} for value in totals.values()):
        raise ValueError("V1 total selection must be over or under")
    score = row.get("explicit_score")
    if (
        not isinstance(score, list)
        or len(score) != 2
        or any(type(value) is not int or value < 0 for value in score)
    ):
        raise ValueError("V1 explicit score must contain two non-negative runs")
    priorities = row.get("priority_scores")
    if not isinstance(priorities, list):
        raise ValueError("V1 priority scores must be a list")
    products = set()
    winning_teams = set()
    for priority in priorities:
        if not isinstance(priority, Mapping):
            raise ValueError("V1 priority must be an object")
        _require_exact_fields(
            priority,
            {"product", "selection", "score"},
            "V1 priority",
        )
        product = _nonempty_text(
            priority.get("product"), "V1 priority product"
        ).casefold()
        product = product.strip()
        if product in products:
            raise ValueError("duplicate priority product")
        products.add(product)
        selection = _nonempty_text(
            priority.get("selection"), "V1 priority selection"
        )
        priority_score = priority.get("score")
        if (
            type(priority_score) not in (int, float)
            or not math.isfinite(float(priority_score))
            or not 0 <= priority_score <= 100
        ):
            raise ValueError("priority score must be from 0 through 100")
        selected_team = _priority_team(selection, teams)
        if product in _WINNING_PRODUCTS:
            if selected_team is None:
                raise ValueError("V1 team identity mismatch")
            expected_team = (
                run_line_team
                if product == "run_line"
                else first_five
                if product in {"first_five", "first_five_side"}
                else side
            )
            if selected_team != expected_team:
                raise ValueError("opposite winning sides in priority")
        if selected_team is not None:
            winning_teams.add(selected_team)
    if len(winning_teams) > 1:
        raise ValueError("opposite winning sides in priority")
    _nonempty_text(row.get("narrative"), "V1 narrative")


def _binding_identity(value, game_id):
    if not isinstance(value, Mapping):
        raise ValueError(f"{game_id}: V1 binding must be an object")
    if value.get("game_id") != game_id:
        raise ValueError(f"{game_id}: V1 binding game ID mismatch")
    identity = dict(value)
    away = _nonempty_text(
        identity.get("away_team_id"), "canonical V1 game identity"
    )
    home = _nonempty_text(
        identity.get("home_team_id"), "canonical V1 game identity"
    )
    if away == home:
        raise ValueError("canonical V1 game identity is incomplete")
    for key, label in (
        ("frozen_input_hash", "frozen input hash"),
        ("v1_freeze_hash", "V1 freeze hash"),
        ("threshold_snapshot_hash", "threshold snapshot hash"),
        ("artifact_store_revision", "artifact-store revision"),
    ):
        identity[key] = _hash_value(identity.get(key), label)
    _nonempty_text(
        identity.get("scheduled_first_pitch"),
        "canonical V1 game identity",
    )
    return identity


def _capture(row, slate, identity):
    categorical = {
        key: value
        for key, value in row.items()
        if key not in {"game_id", "narrative"}
    }
    artifact = {
        "schema_version": V1_CAPTURE_SCHEMA_VERSION,
        "game_id": row["game_id"],
        "away_team_id": identity["away_team_id"],
        "home_team_id": identity["home_team_id"],
        "scheduled_first_pitch": identity["scheduled_first_pitch"],
        "generated_at": slate["generated_at"],
        "artifact_store": {
            "revision": identity["artifact_store_revision"],
            "stored_at": slate["generated_at"],
        },
        "v1_freeze_hash": identity["v1_freeze_hash"],
        "threshold_snapshot_hash": identity["threshold_snapshot_hash"],
        "categorical": categorical,
        "numeric": {
            "win_probability": None,
            "starter_ip": None,
            "run_interval": None,
            "score": None,
        },
        "narrative": {
            "text": row["narrative"],
            "source_claims": [
                priority["selection"] for priority in row["priority_scores"]
            ],
            "source_hash": slate["frozen_input_hash"],
        },
    }
    artifact["artifact_hash"] = canonical_json_hash(artifact)
    return artifact


def _publish_capture_root(root, artifacts):
    if os.path.lexists(root):
        raise FileExistsError(f"V1 capture root already exists: {root}")
    root.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f".{root.name}.", dir=root.parent)
    )
    published = False
    try:
        for artifact in artifacts:
            write_v1_capture(
                staging / f"{artifact['game_id']}.json", artifact
            )
        parent_fd = os.open(
            root.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        )
        try:
            fcntl.flock(parent_fd, fcntl.LOCK_EX)
            if os.path.lexists(root):
                raise FileExistsError(
                    f"V1 capture root already exists: {root}"
                )
            os.rename(staging, root)
            published = True
            os.fsync(parent_fd)
        finally:
            fcntl.flock(parent_fd, fcntl.LOCK_UN)
            os.close(parent_fd)
    finally:
        if not published:
            shutil.rmtree(staging, ignore_errors=True)


def _validate_finite_json(value):
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("V1 slate must contain finite JSON")
            _validate_finite_json(item)
    elif type(value) is list:
        for item in value:
            _validate_finite_json(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("V1 slate must contain finite JSON")
    elif type(value) not in {str, int, float, bool, type(None)}:
        raise ValueError("V1 slate must contain finite JSON")


def _require_exact_fields(value, expected, label):
    if set(value) != set(expected):
        raise ValueError(f"{label} fields mismatch")


def _safe_game_id(value):
    if not _SAFE_GAME_ID.fullmatch(value):
        raise ValueError("unsafe V1 game ID")
    return value


def _hash_value(value, label):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ValueError(f"{label} must be a sha256 hash")
    return value


def _game_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ValueError("V1 slate game date is invalid") from error


def _kst_timestamp(value, label):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} must be a KST timestamp") from error
    if parsed.utcoffset() != timedelta(hours=9):
        raise ValueError(f"{label} must be a KST timestamp")
    return parsed


def _nonempty_text(value, label):
    if not isinstance(value, str) or not value.strip():
        if label == "canonical V1 game identity":
            raise ValueError("canonical V1 game identity is incomplete")
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def _team_selection(value, teams):
    selection = _nonempty_text(value, "V1 team selection")
    if selection not in teams:
        raise ValueError("V1 team identity mismatch")
    return selection


def _priority_team(selection, teams):
    matches = []
    for team in teams:
        if selection == team or selection.startswith(
            (f"{team} ", f"{team}+", f"{team}-")
        ):
            matches.append(team)
    if len(matches) > 1:
        raise ValueError("V1 team identity mismatch")
    return matches[0] if matches else None


__all__ = ["materialize_v1_captures", "validate_v1_slate"]
