from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import math
from typing import Any

from analysis_tools.model_v2.sources import canonical_json_hash


REQUIRED_VELOCITY_BANDS = {"~120", "120~135", "135~150", "150+"}


@dataclass(frozen=True)
class Readiness:
    ready: bool
    required_ids: tuple[str, ...]
    raw_ready_ids: tuple[str, ...]
    approved_exclusion_ids: tuple[str, ...]
    weighted_only_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]


@dataclass(frozen=True)
class SourceWorkItem:
    source_kind: str
    player_id: str
    game_ids: tuple[str, ...]
    reason: str
    attempt: int = 0


def classify_profile(profile: Mapping[str, Any]) -> str:
    stuff = profile.get("stuffStats")
    velocity = profile.get("velocityAvg")
    if isinstance(stuff, list) and stuff and isinstance(velocity, list) and velocity:
        return "raw_ready"
    if (
        profile.get("pitch_avg") is not None
        and profile.get("velocity_avg") is not None
    ):
        return "weighted_only"
    return "missing"


def build_visual_manifest(
    players: Mapping[str, Mapping[str, Any]],
    observed_at: datetime | str,
    *,
    first_pitch: datetime | str | None = None,
    approved_exclusions: (
        Mapping[str, Any] | Iterable[Mapping[str, Any]] | None
    ) = None,
) -> dict[str, Any]:
    if not isinstance(players, Mapping):
        raise TypeError("players must be a mapping")
    observed = _aware_datetime(observed_at, label="observed_at")
    if first_pitch is not None:
        scheduled = _aware_datetime(first_pitch, label="first_pitch")
        if observed >= scheduled:
            raise ValueError("observed_at must be strictly before first pitch")

    exclusions = _approved_exclusions(approved_exclusions)
    manifest_players: dict[str, dict[str, Any]] = {}
    for player_id in sorted(players):
        _validate_player_id(player_id)
        profile = players[player_id]
        if not isinstance(profile, Mapping):
            raise TypeError(f"Visual profile for {player_id} must be a mapping")
        status = classify_profile(profile)
        if status == "raw_ready":
            _validate_raw_profile(player_id, profile)
        elif status == "weighted_only":
            _validate_avg(profile["pitch_avg"], label=f"{player_id}.pitch_avg")
            _validate_avg(
                profile["velocity_avg"],
                label=f"{player_id}.velocity_avg",
            )

        row = deepcopy(dict(profile))
        row["player_id"] = player_id
        row["observed_at"] = observed.isoformat()
        row["content_hash"] = canonical_json_hash(dict(profile))
        if status != "raw_ready" and player_id in exclusions:
            row["status"] = "approved_exclusion"
            row["approved_exclusion_reason"] = exclusions.pop(player_id)
        else:
            row["status"] = status
            exclusions.pop(player_id, None)
        manifest_players[player_id] = row

    for player_id in sorted(exclusions):
        manifest_players[player_id] = {
            "player_id": player_id,
            "observed_at": observed.isoformat(),
            "status": "approved_exclusion",
            "approved_exclusion_reason": exclusions[player_id],
        }

    return {
        "schema_version": "visual-manifest.v1",
        "observed_at": observed.isoformat(),
        "players": manifest_players,
    }


def assess_visual_readiness(
    manifest: Mapping[str, Any],
    required_player_ids: Iterable[str],
) -> Readiness:
    if not isinstance(manifest, Mapping):
        raise TypeError("manifest must be a mapping")
    players = manifest.get("players")
    if not isinstance(players, Mapping):
        raise ValueError("visual manifest players must be a mapping")
    required = _player_id_set(required_player_ids, label="required_player_ids")

    raw_ready = []
    approved = []
    weighted_only = []
    missing = []
    for player_id in sorted(required):
        row = players.get(player_id)
        status = row.get("status") if isinstance(row, Mapping) else "missing"
        if status == "raw_ready":
            raw_ready.append(player_id)
        elif status == "approved_exclusion":
            approved.append(player_id)
        elif status == "weighted_only":
            weighted_only.append(player_id)
        else:
            missing.append(player_id)

    return Readiness(
        ready=not weighted_only and not missing,
        required_ids=tuple(sorted(required)),
        raw_ready_ids=tuple(raw_ready),
        approved_exclusion_ids=tuple(approved),
        weighted_only_ids=tuple(weighted_only),
        missing_ids=tuple(missing),
    )


def build_visual_work_queue(
    *,
    final_player_ids: Iterable[str] = (),
    added_player_ids: Iterable[str] = (),
    starter_changed: bool = False,
    raw_ready_ids: Iterable[str] = (),
    expected_player_ids: Iterable[str] = (),
    candidate_player_ids: Iterable[str] = (),
) -> tuple[SourceWorkItem, ...]:
    expected = _player_id_set(
        expected_player_ids,
        label="expected_player_ids",
    )
    candidates = _player_id_set(
        candidate_player_ids,
        label="candidate_player_ids",
    )
    if expected or candidates:
        needed = expected | candidates
    elif starter_changed:
        needed = _player_id_set(
            final_player_ids,
            label="final_player_ids",
        )
    else:
        needed = _player_id_set(
            added_player_ids,
            label="added_player_ids",
        )
    ready = _player_id_set(raw_ready_ids, label="raw_ready_ids")
    return tuple(
        SourceWorkItem(
            source_kind="visual_batter",
            player_id=player_id,
            game_ids=(),
            reason="raw_profile_missing",
        )
        for player_id in sorted(needed - ready)
    )


def _validate_raw_profile(
    expected_player_id: str,
    profile: Mapping[str, Any],
) -> None:
    if profile.get("player_id") != expected_player_id:
        raise ValueError(f"Visual player identity mismatch: {expected_player_id}")
    _validate_response_rows(
        profile["stuffStats"],
        label_key="stuff",
        opportunities_key="total",
        response_name="pitch",
        player_id=expected_player_id,
    )
    velocity_labels = _validate_response_rows(
        profile["velocityAvg"],
        label_key="label",
        opportunities_key="abs",
        response_name="velocity",
        player_id=expected_player_id,
    )
    if set(velocity_labels) != REQUIRED_VELOCITY_BANDS:
        raise ValueError(
            f"{expected_player_id} velocity responses must contain "
            "all required velocity bands"
        )


def _validate_response_rows(
    rows: list[Any],
    *,
    label_key: str,
    opportunities_key: str,
    response_name: str,
    player_id: str,
) -> tuple[str, ...]:
    seen: set[str] = set()
    labels = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError(f"{player_id} {response_name} response must be an object")
        label = row.get(label_key)
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"{player_id} {response_name} response label is invalid")
        label = label.strip()
        if label in seen:
            duplicate = (
                "duplicate pitch label"
                if response_name == "pitch"
                else "duplicate velocity band"
            )
            raise ValueError(f"{player_id} has {duplicate}: {label}")
        _validate_avg(
            row.get("avg"),
            label=f"{player_id}.{response_name}.{label}.avg",
        )
        opportunities = row.get(opportunities_key)
        if type(opportunities) is not int or opportunities < 0:
            raise ValueError(
                f"{player_id}.{response_name}.{label} opportunities "
                "must be a nonnegative integer"
            )
        seen.add(label)
        labels.append(label)
    return tuple(labels)


def _validate_avg(value: Any, *, label: str) -> None:
    if (
        type(value) not in (int, float)
        or type(value) is bool
        or not math.isfinite(float(value))
    ):
        raise ValueError(f"{label} must be a finite AVG")
    if not 0 <= float(value) <= 1:
        raise ValueError(f"{label} must be between 0 and 1")


def _aware_datetime(value: datetime | str, *, label: str) -> datetime:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"{label} must be a valid ISO timestamp") from error
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError(f"{label} must be a datetime or ISO timestamp")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return parsed


def _approved_exclusions(
    value: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None,
) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        rows = value.items()
    else:
        rows = []
        for item in value:
            if not isinstance(item, Mapping):
                raise TypeError("approved exclusion must be a mapping")
            rows.append((item.get("player_id"), item.get("reason")))

    result: dict[str, str] = {}
    for player_id, raw_reason in rows:
        _validate_player_id(player_id)
        reason = (
            raw_reason.get("reason")
            if isinstance(raw_reason, Mapping)
            else raw_reason
        )
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(
                f"approved exclusion reason is required for {player_id}"
            )
        normalized_reason = reason.strip()
        if (
            player_id in result
            and result[player_id] != normalized_reason
        ):
            raise ValueError(f"conflicting approved exclusions for {player_id}")
        result[player_id] = normalized_reason
    return result


def _player_id_set(values: Iterable[str], *, label: str) -> set[str]:
    if isinstance(values, str):
        raise TypeError(f"{label} must be an iterable of player IDs")
    result = set(values)
    for player_id in result:
        _validate_player_id(player_id)
    return result


def _validate_player_id(player_id: Any) -> None:
    if not isinstance(player_id, str) or not player_id.strip():
        raise ValueError("player ID must be a non-empty string")


__all__ = [
    "REQUIRED_VELOCITY_BANDS",
    "Readiness",
    "SourceWorkItem",
    "assess_visual_readiness",
    "build_visual_manifest",
    "build_visual_work_queue",
    "classify_profile",
]
