"""Strict lifecycle manifests and dual-version live artifact readers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, timedelta
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any


ACCEPTANCE_SCHEMA = "repeated-error-calibration-acceptance.v1"
APPROVAL_SCHEMA = "repeated-error-calibration-approval.v1"
EVALUATOR_SCHEMA = "repeated-error-calibration-evaluator.v1"
LIVE_GAME_SCHEMAS = frozenset({"v2-live-game.v1", "v2-live-game.v2"})
LIVE_SLATE_SCHEMAS = frozenset({"v2-live-slate.v1", "v2-live-slate.v2"})
LIFECYCLE_STATES = frozenset(
    {
        "legacy_uncalibrated",
        "replay_accepted",
        "shadow_monitoring",
        "promotion_eligible",
    }
)
COMPONENTS = ("first_five", "handoff", "run_conversion")
DECISIONS = (*COMPONENTS, "combined")
DECISION_STATUSES = frozenset({"passed", "deferred", "failed"})
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_MAX_CALIBRATION_AGE_DAYS = 36_500
_ACCEPTANCE_FIELDS = frozenset(
    {
        "schema_version",
        "created_at",
        "config_sha256",
        "baseline_sha256",
        "cohort_sha256",
        "compiler_commit",
        "simulator_commit",
        "model_revision",
        "evaluator_schema_version",
        "decisions",
        "sha256",
    }
)
_EXPECTED_FIELDS = frozenset(
    {
        "artifact_sha256",
        "source_sha256",
        "config_sha256",
        "baseline_sha256",
        "cohort_sha256",
        "compiler_commit",
        "simulator_commit",
        "model_revision",
        "evaluator_schema_version",
    }
)
_DECISION_FIELDS = frozenset(
    {"status", "artifact_sha256", "metrics_sha256"}
)
_APPROVAL_FIELDS = frozenset(
    {
        "schema_version",
        "created_at",
        "acceptance_sha256",
        "approved_components",
        "approved_by",
        "sha256",
    }
)
_LIFECYCLE_FIELDS = frozenset(
    {
        "schema_version",
        "states",
        "combined_replay_decision",
        "acceptance_sha256",
        "approval_sha256",
        "acceptance_manifest",
        "approval_manifest",
        "expected_lineage",
        "promotion_eligible",
    }
)
_V2_GAME_FIELDS = frozenset(
    {
        "schema_version",
        "game_id",
        "game_date",
        "scheduled_first_pitch",
        "mode",
        "status",
        "market_status",
        "provenance",
        "calibration_lineage",
        "calibration_lifecycle",
        "calibration_evidence",
        "diagnostics",
        "baseball_hash",
        "baseball_input_hash",
        "draw_hash",
        "simulation_hash",
        "baseball_projection",
        "market_evaluation",
        "comparison",
        "priority_context",
        "quality",
        "data_quality",
        "response_detail",
    }
)
_V2_BLOCKED_GAME_FIELDS = frozenset(
    {
        "schema_version",
        "game_id",
        "game_date",
        "scheduled_first_pitch",
        "mode",
        "status",
        "market_status",
        "provenance",
        "calibration_lineage",
        "error",
    }
)
_LINEAGE_FIELDS = frozenset(
    {
        "schema_version",
        "config_sha256",
        "source_sha256",
        "artifact_sha256",
        "acceptance_sha256",
        "approval_sha256",
    }
)
_COMPACT_LIFECYCLE_FIELDS = frozenset(
    {"schema_version", "states", "combined_replay_decision"}
)
_V2_SLATE_FIELDS = frozenset(
    {
        "schema_version",
        "game_date",
        "mode",
        "artifact_root",
        "projected",
        "blocked",
        "market_partial",
        "counts",
        "games",
        "shadow",
        "slate_hash",
    }
)
_V2_SLATE_PROJECTED_ROW_FIELDS = frozenset(
    {
        "game_id",
        "status",
        "market_status",
        "prospective_eligible",
        "artifact_path",
        "artifact_hash",
        "artifact_schema_version",
        "baseball_hash",
        "draw_hash",
        "data_quality",
        "shadow",
    }
)
_V2_SLATE_BLOCKED_ROW_FIELDS = frozenset(
    {
        "game_id",
        "status",
        "market_status",
        "prospective_eligible",
        "artifact_path",
        "artifact_hash",
        "artifact_schema_version",
        "error",
        "shadow",
    }
)
_HANDOFF_RUNTIME_FIELDS = frozenset(
    {
        "status",
        "residual_mean_delta_runs",
        "residual_sigma_delta",
        "residual_upper_tail_probability",
        "residual_cluster_increment_runs",
        "confidence",
        "evidence",
        "artifact_sha256",
    }
)
_HANDOFF_EVIDENCE_FIELDS = frozenset(
    {
        "completed_innings",
        "projected_handoff_inning",
        "expected_outs_remaining",
        "tier_mixture_inning",
        "early_entry",
        "window_as_of",
        "source_as_of",
        "season_role_quality_as_of",
        "workload_window",
        "inherited_runner_window",
        "eligible_bridge_relief_count",
        "eligible_player_ids",
        "candidate_pair",
        "replacement_quality_drop",
        "inherited_runner_sample",
        "inherited_runner_fields_observed",
        "inherited_runner_rate",
        "inherited_runner_prior_source",
        "base_bridge_mean_runs",
        "base_bridge_uncertainty",
    }
)
_HANDOFF_CANDIDATE_FIELDS = frozenset(
    {
        "player_id",
        "role",
        "tier",
        "component_quality",
        "availability_probability",
        "average_entry_inning",
        "workload_pitches_previous_3_days",
        "inherited_runner_appearances_previous_30_days",
        "recent_entered_with_runners",
        "recent_inherited_runners_scored",
        "season_inherited_runners",
        "season_inherited_runners_scored",
        "inherited_runner_fields_observed",
        "inherited_runner_prior_source",
        "shrunk_inherited_runner_rate",
        "window_as_of",
        "prior_only",
    }
)
_HANDOFF_WINDOW_FIELDS = frozenset({"start", "end", "as_of"})
_HANDOFF_ROLE_TIERS = {
    "closer": "A",
    "fireman": "A",
    "high_leverage": "A",
    "primary_setup": "A",
    "setup": "A",
    "trusted_bridge": "B",
    "middle": "C",
    "long": "C",
    "bulk": "C",
    "conditional": "C",
    "mop_up": "D",
    "low_leverage": "D",
}


def canonical_json_bytes(value: Mapping[str, Any]) -> bytes:
    """Return canonical manifest bytes without the storage newline."""

    materialized = _json_value(value, "value")
    try:
        return json.dumps(
            materialized,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("value is not canonical JSON") from error


def canonical_json_hash(value: Mapping[str, Any], *, omit_sha256=False) -> str:
    payload = dict(_mapping(value, "value"))
    if omit_sha256:
        payload.pop("sha256", None)
    return "sha256:" + hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def validate_acceptance_manifest(
    snapshot: Mapping[str, Any] | bytes,
    *,
    expected: Mapping[str, Any],
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Validate one immutable acceptance manifest against current inputs."""

    manifest = _snapshot(snapshot, "acceptance manifest")
    _closed(manifest, _ACCEPTANCE_FIELDS, "acceptance manifest")
    if manifest["schema_version"] != ACCEPTANCE_SCHEMA:
        raise ValueError("acceptance schema_version is invalid")
    _verify_checksum(manifest, "acceptance manifest")
    created_at = _aware_datetime(manifest["created_at"], "acceptance created_at")
    _validate_age(
        created_at,
        scheduled_first_pitch=scheduled_first_pitch,
        max_age_days=max_age_days,
        label="acceptance manifest",
    )
    expected_value = _expected_lineage(expected)
    for field in (
        "config_sha256",
        "baseline_sha256",
        "cohort_sha256",
        "compiler_commit",
        "simulator_commit",
        "model_revision",
        "evaluator_schema_version",
    ):
        actual = manifest[field]
        if field.endswith("_sha256"):
            _hash(actual, field)
        elif field.endswith("_commit"):
            _commit_hash(actual, field)
        else:
            _text(actual, field)
        if actual != expected_value[field]:
            raise ValueError(f"acceptance {field} does not match current inputs")

    decisions = _mapping(manifest["decisions"], "acceptance decisions")
    _closed(decisions, frozenset(DECISIONS), "acceptance decisions")
    normalized = {}
    for name in DECISIONS:
        decision = _mapping(decisions[name], f"acceptance {name} decision")
        _closed(decision, _DECISION_FIELDS, f"acceptance {name} decision")
        status = decision["status"]
        if type(status) is not str or status not in DECISION_STATUSES:
            raise ValueError(f"acceptance {name} status is invalid")
        artifact_hash = _optional_hash(
            decision["artifact_sha256"], f"acceptance {name} artifact_sha256"
        )
        metrics_hash = _optional_hash(
            decision["metrics_sha256"], f"acceptance {name} metrics_sha256"
        )
        if name in COMPONENTS:
            expected_artifact = expected_value["artifact_sha256"][name]
            if artifact_hash != expected_artifact:
                raise ValueError(
                    f"acceptance {name} artifact_sha256 does not match current inputs"
                )
        if status == "passed" and (artifact_hash is None or metrics_hash is None):
            raise ValueError(
                f"acceptance {name} passing decision requires artifact and metrics hashes"
            )
        normalized[name] = {
            "status": status,
            "artifact_sha256": artifact_hash,
            "metrics_sha256": metrics_hash,
        }
    return {**manifest, "decisions": normalized}


def validate_approval_manifest(
    snapshot: Mapping[str, Any] | bytes,
    *,
    acceptance_sha256: str,
    acceptance_created_at: datetime | str,
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Validate separate explicit user approval naming an acceptance hash."""

    approval = _snapshot(snapshot, "approval manifest")
    _closed(approval, _APPROVAL_FIELDS, "approval manifest")
    if approval["schema_version"] != APPROVAL_SCHEMA:
        raise ValueError("approval schema_version is invalid")
    _verify_checksum(approval, "approval manifest")
    created_at = _aware_datetime(approval["created_at"], "approval created_at")
    accepted_at = _aware_datetime(
        acceptance_created_at, "acceptance created_at"
    )
    _validate_age(
        created_at,
        scheduled_first_pitch=scheduled_first_pitch,
        max_age_days=max_age_days,
        label="approval manifest",
    )
    if created_at < accepted_at:
        raise ValueError("approval manifest cannot predate acceptance")
    expected_acceptance = _hash(
        acceptance_sha256, "approval expected acceptance_sha256"
    )
    actual_acceptance = _hash(
        approval["acceptance_sha256"], "approval acceptance_sha256"
    )
    if actual_acceptance != expected_acceptance:
        raise ValueError("approval acceptance_sha256 does not match acceptance")
    raw_components = approval["approved_components"]
    if type(raw_components) is not list or raw_components != ["first_five"]:
        raise ValueError("approval approved_components is invalid")
    if approval["approved_by"] != "explicit-user-approval":
        raise ValueError("approval approved_by is invalid")
    return approval


def resolve_calibration_lifecycle(
    *,
    acceptance: Mapping[str, Any] | bytes | None,
    approval: Mapping[str, Any] | bytes | None,
    expected: Mapping[str, Any],
    promotion_eligible: Mapping[str, bool] | None = None,
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Derive component lifecycle states; caller input cannot request a state."""

    expected_value = _expected_lineage(expected)
    accepted = None
    if acceptance is not None:
        accepted = validate_acceptance_manifest(
            acceptance,
            expected=expected_value,
            scheduled_first_pitch=scheduled_first_pitch,
            max_age_days=max_age_days,
        )
    approved = None
    if approval is not None:
        if accepted is None:
            raise ValueError("approval manifest requires an acceptance manifest")
        approved = validate_approval_manifest(
            approval,
            acceptance_sha256=accepted["sha256"],
            acceptance_created_at=accepted["created_at"],
            scheduled_first_pitch=scheduled_first_pitch,
            max_age_days=max_age_days,
        )
    promotion = {name: False for name in COMPONENTS}
    if promotion_eligible is not None:
        supplied = _mapping(promotion_eligible, "promotion eligibility")
        unknown = set(supplied) - set(COMPONENTS)
        if unknown:
            raise ValueError("promotion eligibility contains unknown components")
        for name, value in supplied.items():
            if type(value) is not bool:
                raise ValueError("promotion eligibility values must be boolean")
            promotion[name] = value

    states = {name: "legacy_uncalibrated" for name in COMPONENTS}
    if accepted is not None:
        for name in COMPONENTS:
            if accepted["decisions"][name]["status"] == "passed":
                states[name] = "replay_accepted"
    if approved is not None:
        for name in approved["approved_components"]:
            if states[name] != "replay_accepted":
                raise ValueError(f"approval {name} is not replay accepted")
            states[name] = "shadow_monitoring"
    for name in COMPONENTS:
        if promotion[name]:
            if states[name] != "shadow_monitoring":
                raise ValueError(f"promotion {name} is not in shadow monitoring")
            states[name] = "promotion_eligible"

    return {
        "schema_version": "v2-calibration-lifecycle-proof.v1",
        "states": states,
        "combined_replay_decision": (
            "deferred"
            if accepted is None
            else accepted["decisions"]["combined"]["status"]
        ),
        "acceptance_sha256": None if accepted is None else accepted["sha256"],
        "approval_sha256": None if approved is None else approved["sha256"],
        "acceptance_manifest": deepcopy(accepted),
        "approval_manifest": deepcopy(approved),
        "expected_lineage": deepcopy(expected_value),
        "promotion_eligible": promotion,
    }


def validate_lifecycle_proof(
    value: Mapping[str, Any],
    *,
    expected: Mapping[str, Any],
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Re-derive a serialized lifecycle proof and reject requested-state forgery."""

    if scheduled_first_pitch is None:
        raise ValueError(
            "lifecycle validation requires authoritative temporal policy"
        )
    _validate_max_age_days(max_age_days, required=True)

    proof = _mapping(value, "calibration lifecycle proof")
    _closed(proof, _LIFECYCLE_FIELDS, "calibration lifecycle proof")
    if proof["schema_version"] != "v2-calibration-lifecycle-proof.v1":
        raise ValueError("calibration lifecycle proof schema_version is invalid")
    embedded_expected = _expected_lineage(proof["expected_lineage"])
    authoritative_expected = _expected_lineage(expected)
    _require_current_expected_lineage(
        embedded_expected, authoritative_expected
    )
    promotion = _mapping(proof["promotion_eligible"], "promotion eligibility")
    _closed(promotion, frozenset(COMPONENTS), "promotion eligibility")
    # Promotion is owned by the external 100-game policy and is never accepted
    # merely from a serialized live context.
    if any(value is not False for value in promotion.values()):
        raise ValueError("serialized promotion eligibility is not authoritative")
    derived = resolve_calibration_lifecycle(
        acceptance=proof["acceptance_manifest"],
        approval=proof["approval_manifest"],
        expected=authoritative_expected,
        promotion_eligible=promotion,
        scheduled_first_pitch=scheduled_first_pitch,
        max_age_days=max_age_days,
    )
    if proof != derived:
        raise ValueError("calibration lifecycle proof does not match its manifests")
    return derived


def normalize_live_game_artifact(
    value: Mapping[str, Any],
    *,
    expected_lineage: Mapping[str, Any] | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Normalize v1/v2 live games while retaining the source schema."""

    artifact = _mapping(value, "live game artifact")
    schema = artifact.get("schema_version")
    if schema not in LIVE_GAME_SCHEMAS:
        raise ValueError("live game schema_version is unsupported")
    if schema == "v2-live-game.v2":
        artifact = _mapping(
            _json_value(artifact, "v2 live game"), "v2 live game"
        )
        _validate_v2_game(
            artifact,
            expected_lineage=expected_lineage,
            max_age_days=max_age_days,
        )
    return {**artifact, "source_schema_version": schema}


def normalize_live_slate_artifact(value: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize v1/v2 live slates while retaining the source schema."""

    slate = _mapping(value, "live slate artifact")
    schema = slate.get("schema_version")
    if schema not in LIVE_SLATE_SCHEMAS:
        raise ValueError("live slate schema_version is unsupported")
    if schema == "v2-live-slate.v2":
        slate = _mapping(
            _json_value(slate, "v2 live slate"), "v2 live slate"
        )
        persisted = dict(slate)
        persisted.pop("slate_path", None)
        _closed(persisted, _V2_SLATE_FIELDS, "v2 live slate")
        _verify_live_checksum(persisted, "slate_hash", "v2 live slate")
        game_date = _iso_date(persisted["game_date"], "v2 live slate game_date")
        if persisted["mode"] not in {"prospective", "replay"}:
            raise ValueError("v2 live slate mode is invalid")
        artifact_root = _text(
            persisted["artifact_root"], "v2 live slate artifact_root"
        )
        root_path = Path(artifact_root)
        if not root_path.is_absolute() or str(root_path) != artifact_root:
            raise ValueError("v2 live slate artifact_root must be canonical absolute")
        _mapping(persisted["shadow"], "v2 live slate shadow")
        rows = _mapping(persisted["games"], "v2 live slate games")
        counts = _mapping(persisted["counts"], "v2 live slate counts")
        _closed(
            counts,
            frozenset({"projected", "blocked", "market_partial"}),
            "v2 live slate counts",
        )
        for name in ("projected", "blocked", "market_partial"):
            if (
                type(counts[name]) is not int
                or counts[name] < 0
                or type(persisted[name]) is not int
            ):
                raise ValueError(f"v2 live slate {name} must be a nonnegative integer")
            if persisted[name] != counts[name]:
                raise ValueError(f"v2 live slate {name} count is inconsistent")
        projected = blocked = market_partial = 0
        for key, row in rows.items():
            _text(key, "v2 live slate game key")
            bound = _mapping(row, f"v2 live slate game {key}")
            status = bound.get("status")
            if status == "projected":
                _closed(
                    bound,
                    _V2_SLATE_PROJECTED_ROW_FIELDS,
                    f"v2 live slate game {key}",
                )
                projected += 1
                if type(bound.get("prospective_eligible")) is not bool:
                    raise ValueError("v2 slate game prospective_eligible is invalid")
                _mapping(bound.get("data_quality"), "v2 slate game data_quality")
                if (
                    type(bound.get("market_status")) is not str
                    or bound["market_status"]
                    not in {"available", "partial", "unavailable"}
                ):
                    raise ValueError("v2 slate game market status is invalid")
                if bound["market_status"] != "available":
                    market_partial += 1
            elif status == "blocked":
                blocked += 1
                _closed(
                    bound,
                    _V2_SLATE_BLOCKED_ROW_FIELDS,
                    f"v2 live slate game {key}",
                )
                if (
                    type(bound.get("market_status")) is not str
                    or bound["market_status"] != "not_evaluated"
                ):
                    raise ValueError("v2 slate blocked game market status is invalid")
                if bound.get("prospective_eligible") is not False:
                    raise ValueError("v2 slate blocked game eligibility is invalid")
                _mapping(bound.get("error"), "v2 slate blocked game error")
            else:
                raise ValueError("v2 slate game status is invalid")
            if bound.get("game_id") != key:
                raise ValueError("v2 slate game key and game_id do not match")
            _mapping(bound.get("shadow"), "v2 slate game shadow")
            artifact_path = _text(
                bound.get("artifact_path"), "v2 slate artifact_path"
            )
            expected_path = root_path / game_date / f"{key}.json"
            if Path(artifact_path) != expected_path or str(expected_path) != artifact_path:
                raise ValueError("v2 slate game artifact path binding is invalid")
            if bound.get("artifact_schema_version") != "v2-live-game.v2":
                raise ValueError("v2 slate game schema binding is invalid")
            _hash(bound.get("artifact_hash"), "v2 slate artifact hash binding")
            if status == "projected":
                _hash(bound.get("baseball_hash"), "v2 slate baseball_hash")
                _hash(bound.get("draw_hash"), "v2 slate draw_hash")
        if (projected, blocked, market_partial) != (
            counts["projected"],
            counts["blocked"],
            counts["market_partial"],
        ):
            raise ValueError("v2 live slate game rows do not match counts")
    return {**slate, "source_schema_version": schema}


def compact_lifecycle(
    proof: Mapping[str, Any],
    *,
    expected: Mapping[str, Any],
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> dict[str, Any]:
    """Return the exact audit projection stored in each v2 game artifact."""

    validated = validate_lifecycle_proof(
        proof,
        expected=expected,
        scheduled_first_pitch=scheduled_first_pitch,
        max_age_days=max_age_days,
    )
    return {
        "schema_version": "v2-calibration-lifecycle.v1",
        "states": deepcopy(validated["states"]),
        "combined_replay_decision": validated["combined_replay_decision"],
    }


def lifecycle_allows_first_five_shadow(
    value: Mapping[str, Any] | None,
    *,
    expected: Mapping[str, Any],
    scheduled_first_pitch: datetime | str | None = None,
    max_age_days: int | None = None,
) -> bool:
    if value is None:
        return False
    return (
        validate_lifecycle_proof(
            value,
            expected=expected,
            scheduled_first_pitch=scheduled_first_pitch,
            max_age_days=max_age_days,
        )["states"]["first_five"]
        in {"shadow_monitoring", "promotion_eligible"}
    )


def _validate_v2_game(
    artifact: Mapping[str, Any],
    *,
    expected_lineage: Mapping[str, Any] | None,
    max_age_days: int | None,
) -> None:
    status = artifact.get("status")
    expected = _V2_GAME_FIELDS if status == "projected" else _V2_BLOCKED_GAME_FIELDS
    _closed(artifact, expected, "v2 live game")
    if status not in {"projected", "blocked"}:
        raise ValueError("v2 live game status is invalid")
    authoritative_expected = None
    if status == "projected":
        if expected_lineage is None:
            raise ValueError(
                "v2 projected game requires authoritative current expected lineage"
            )
        _validate_max_age_days(max_age_days, required=True)
        authoritative_expected = _expected_lineage(expected_lineage)
    _text(artifact["game_id"], "v2 live game game_id")
    try:
        datetime.strptime(artifact["game_date"], "%Y-%m-%d")
    except (TypeError, ValueError) as error:
        raise ValueError("v2 live game game_date must be an ISO date") from error
    if artifact["mode"] not in {"prospective", "replay"}:
        raise ValueError("v2 live game mode is invalid")
    if status == "blocked":
        if artifact["scheduled_first_pitch"] is not None:
            _aware_datetime(
                artifact["scheduled_first_pitch"],
                "v2 blocked game scheduled_first_pitch",
            )
        pitch = None
    else:
        pitch = _aware_datetime(
            artifact["scheduled_first_pitch"],
            "v2 live game scheduled_first_pitch",
        )
    provenance = _mapping(artifact["provenance"], "v2 live game provenance")
    provenance_fields = {
        "manifest_hash",
        "config_hash",
        "feature_schema_hash",
        "parameter_hash",
        "fitted_artifact_hash",
        "fitted_artifact_revision",
        "source_hashes",
        "source_timestamps",
    }
    if status == "projected":
        provenance_fields.add("fitted")
    _closed(
        provenance,
        frozenset(provenance_fields),
        "v2 live game provenance",
    )
    for field in (
        "manifest_hash",
        "config_hash",
        "feature_schema_hash",
        "parameter_hash",
        "fitted_artifact_hash",
        "fitted_artifact_revision",
    ):
        _hash(provenance[field], f"provenance {field}")
    config_hash = _hash(provenance.get("config_hash"), "provenance config_hash")
    source_hashes = _hash_list(
        provenance.get("source_hashes"), "provenance source_hashes"
    )
    if pitch is not None:
        if source_hashes != authoritative_expected["source_sha256"]:
            raise ValueError(
                "v2 provenance source hashes do not match current inputs"
            )
        _validate_evidence_timestamps(
            provenance.get("source_timestamps"),
            pitch,
            expected_source_hashes=authoritative_expected["source_sha256"],
        )
    elif provenance.get("source_timestamps") != {}:
        raise ValueError("v2 blocked game source_timestamps must be empty")
    lineage = _mapping(
        artifact["calibration_lineage"], "v2 calibration lineage"
    )
    _closed(lineage, _LINEAGE_FIELDS, "v2 calibration lineage")
    if lineage["schema_version"] != "v2-calibration-lineage.v1":
        raise ValueError("v2 calibration lineage schema_version is invalid")
    if _hash(lineage["config_sha256"], "lineage config_sha256") != config_hash:
        raise ValueError("v2 calibration lineage config hash mismatch")
    if _hash_list(lineage["source_sha256"], "lineage source_sha256") != source_hashes:
        raise ValueError("v2 calibration lineage source hashes are incomplete")
    artifacts = _mapping(
        lineage["artifact_sha256"], "lineage artifact_sha256"
    )
    _closed(artifacts, frozenset(COMPONENTS), "lineage artifact_sha256")
    for name in COMPONENTS:
        _optional_hash(artifacts[name], f"lineage {name} artifact_sha256")
    _optional_hash(lineage["acceptance_sha256"], "lineage acceptance_sha256")
    _optional_hash(lineage["approval_sha256"], "lineage approval_sha256")
    if status == "blocked":
        return
    lifecycle = _mapping(
        artifact["calibration_lifecycle"], "v2 calibration lifecycle"
    )
    _closed(lifecycle, _COMPACT_LIFECYCLE_FIELDS, "v2 calibration lifecycle")
    if lifecycle["schema_version"] != "v2-calibration-lifecycle.v1":
        raise ValueError("v2 calibration lifecycle schema_version is invalid")
    states = _mapping(lifecycle["states"], "v2 calibration lifecycle states")
    _closed(states, frozenset(COMPONENTS), "v2 calibration lifecycle states")
    if any(type(state) is not str or state not in LIFECYCLE_STATES for state in states.values()):
        raise ValueError("v2 calibration lifecycle state is invalid")
    if lifecycle["combined_replay_decision"] not in DECISION_STATUSES:
        raise ValueError("v2 combined replay decision is invalid")
    priority_context = _mapping(
        artifact["priority_context"], "v2 priority context"
    )
    proof = validate_lifecycle_proof(
        priority_context.get("calibration_lifecycle"),
        expected=expected_lineage,
        scheduled_first_pitch=pitch,
        max_age_days=max_age_days,
    )
    expected_lifecycle = {
        "schema_version": "v2-calibration-lifecycle.v1",
        "states": proof["states"],
        "combined_replay_decision": proof["combined_replay_decision"],
    }
    if lifecycle != expected_lifecycle:
        raise ValueError("v2 calibration lifecycle does not match its proof")
    if lineage["acceptance_sha256"] != proof["acceptance_sha256"]:
        raise ValueError("v2 calibration acceptance lineage mismatch")
    if lineage["approval_sha256"] != proof["approval_sha256"]:
        raise ValueError("v2 calibration approval lineage mismatch")
    if lineage["config_sha256"] != proof["expected_lineage"]["config_sha256"]:
        raise ValueError("v2 calibration proof config lineage mismatch")
    expected_artifacts = proof["expected_lineage"]["artifact_sha256"]
    for name in COMPONENTS:
        effective_hash = artifacts[name]
        if states[name] == "legacy_uncalibrated":
            if effective_hash is not None:
                raise ValueError(f"v2 {name} legacy lineage must be absent")
        elif effective_hash != expected_artifacts[name]:
            raise ValueError(f"v2 {name} effective artifact lineage mismatch")
    evidence = _mapping(
        artifact["calibration_evidence"], "v2 calibration evidence"
    )
    _closed(evidence, frozenset(COMPONENTS), "v2 calibration evidence")
    _validate_first_five_runtime(evidence["first_five"], artifacts["first_five"])
    handoff = _mapping(evidence["handoff"], "v2 handoff evidence")
    _closed(handoff, frozenset({"home", "away"}), "v2 handoff evidence")
    for side in ("home", "away"):
        _validate_handoff_runtime(
            handoff[side], artifacts["handoff"], pitch=pitch
        )
    from .run_conversion_support import (  # lazy to keep evaluator imports acyclic
        RunConversionSupportError,
        normalize_run_conversion_gate,
    )

    try:
        gate = normalize_run_conversion_gate(evidence["run_conversion"])
    except RunConversionSupportError as error:
        raise ValueError(f"v2 run-conversion evidence is invalid: {error}") from error
    if states["run_conversion"] == "legacy_uncalibrated" and gate["status"] != "artifact_unavailable":
        raise ValueError("v2 run-conversion evidence contradicts lifecycle")
    if states["run_conversion"] != "legacy_uncalibrated" and gate["status"] != "available":
        raise ValueError("v2 run-conversion evidence contradicts lifecycle")
    for field in (
        "baseball_hash",
        "baseball_input_hash",
        "draw_hash",
        "simulation_hash",
    ):
        _hash(artifact[field], f"v2 live game {field}")
    if artifact["simulation_hash"] != artifact["baseball_hash"]:
        raise ValueError("v2 live game simulation hash is inconsistent")
    actual_baseball_hash = _live_value_hash(artifact["baseball_projection"])
    if artifact["baseball_hash"] != actual_baseball_hash:
        raise ValueError("v2 live game baseball projection checksum mismatch")
    _mapping(artifact["diagnostics"], "v2 live game diagnostics")


def _validate_handoff_runtime(value: Any, artifact_hash: Any, *, pitch) -> None:
    runtime = _mapping(value, "v2 handoff runtime evidence")
    _closed(runtime, _HANDOFF_RUNTIME_FIELDS, "v2 handoff runtime evidence")
    if runtime["status"] != "calibrated":
        raise ValueError("v2 handoff runtime status is invalid")
    if _hash(runtime["artifact_sha256"], "v2 handoff artifact_sha256") != artifact_hash:
        raise ValueError("v2 handoff artifact hash mismatch")
    from .handoff_residual import HANDOFF_RUNTIME_PARAMETER_LIMITS

    mean = _number(runtime["residual_mean_delta_runs"], "handoff residual mean")
    sigma = _number(runtime["residual_sigma_delta"], "handoff residual sigma")
    tail = _number(
        runtime["residual_upper_tail_probability"], "handoff upper-tail probability"
    )
    increment = _number(
        runtime["residual_cluster_increment_runs"], "handoff cluster increment"
    )
    confidence = _number(runtime["confidence"], "handoff confidence")
    values = {
        "residual_mean_delta_runs": mean,
        "residual_sigma_delta": sigma,
        "residual_upper_tail_probability": tail,
        "residual_cluster_increment_runs": increment,
    }
    for name, numeric in values.items():
        lower, upper = HANDOFF_RUNTIME_PARAMETER_LIMITS[name]
        if not lower <= numeric <= upper:
            raise ValueError(f"handoff {name} is outside its runtime domain")
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("handoff probabilities must be between zero and one")
    _validate_handoff_source_evidence(runtime["evidence"], pitch=pitch)


def _validate_handoff_source_evidence(value: Any, *, pitch: datetime) -> None:
    evidence = _mapping(value, "v2 handoff source evidence")
    expected = _HANDOFF_EVIDENCE_FIELDS
    source_backed = "team_id" in evidence
    if source_backed:
        expected = expected | {"team_id"}
    _closed(evidence, expected, "v2 handoff source evidence")

    completed = _count(evidence["completed_innings"], "handoff completed_innings")
    projected = _count(
        evidence["projected_handoff_inning"],
        "handoff projected_handoff_inning",
    )
    remaining = _number(
        evidence["expected_outs_remaining"],
        "handoff expected_outs_remaining",
    )
    mixture = _count(
        evidence["tier_mixture_inning"], "handoff tier_mixture_inning"
    )
    early = evidence["early_entry"]
    if not 0 <= completed <= 9:
        raise ValueError("handoff completed_innings is outside its domain")
    if not 1 <= projected <= 9 or mixture != max(5, projected):
        raise ValueError("handoff projected inning fields are inconsistent")
    if not 0.0 <= remaining <= 3.0:
        raise ValueError("handoff expected_outs_remaining is outside its domain")
    if type(early) is not bool or early != (projected < 5):
        raise ValueError("handoff early_entry is inconsistent")

    window_as_of = _handoff_datetime(
        evidence["window_as_of"], "handoff window_as_of"
    )
    if window_as_of != pitch:
        raise ValueError("handoff window_as_of must equal first pitch")
    _validate_handoff_window(
        evidence["workload_window"], pitch=pitch, days=3, label="workload"
    )
    _validate_handoff_window(
        evidence["inherited_runner_window"],
        pitch=pitch,
        days=30,
        label="inherited-runner",
    )

    source_as_of = _optional_handoff_datetime(
        evidence["source_as_of"], "handoff source_as_of"
    )
    role_as_of = _optional_handoff_datetime(
        evidence["season_role_quality_as_of"],
        "handoff season_role_quality_as_of",
    )
    if source_backed:
        _text(evidence["team_id"], "handoff team_id")
        if source_as_of is None or role_as_of is None:
            raise ValueError("source-backed handoff timestamps are incomplete")
        if source_as_of >= pitch or role_as_of != source_as_of:
            raise ValueError("source-backed handoff timestamps are inconsistent")
    elif source_as_of is not None or role_as_of is not None:
        raise ValueError("prior-only handoff source timestamps must be null")

    eligible_count = _count(
        evidence["eligible_bridge_relief_count"],
        "handoff eligible_bridge_relief_count",
    )
    if eligible_count > 100:
        raise ValueError("handoff eligible reliever count exceeds its domain")
    eligible_ids = evidence["eligible_player_ids"]
    if (
        type(eligible_ids) is not list
        or len(eligible_ids) != eligible_count
    ):
        raise ValueError("handoff eligible_player_ids are inconsistent")
    for player_id in eligible_ids:
        _text(player_id, "handoff eligible player_id")
    if len(set(eligible_ids)) != len(eligible_ids):
        raise ValueError("handoff eligible_player_ids are inconsistent")

    pair = evidence["candidate_pair"]
    if type(pair) is not list or len(pair) != 2:
        raise ValueError("handoff candidate_pair must contain two candidates")
    candidates = [
        _validate_handoff_candidate(candidate, pitch=pitch)
        for candidate in pair
    ]
    selected_ids = [
        candidate["player_id"]
        for candidate in candidates
        if not candidate["prior_only"]
    ]
    if len(selected_ids) != len(set(selected_ids)) or any(
        player_id not in eligible_ids for player_id in selected_ids
    ):
        raise ValueError("handoff candidate_pair player IDs are inconsistent")
    replacement = _number(
        evidence["replacement_quality_drop"],
        "handoff replacement_quality_drop",
    )
    sample = _count(
        evidence["inherited_runner_sample"], "handoff inherited_runner_sample"
    )
    observed = evidence["inherited_runner_fields_observed"]
    rate = _number(evidence["inherited_runner_rate"], "handoff inherited_runner_rate")
    prior_source = _text(
        evidence["inherited_runner_prior_source"],
        "handoff inherited_runner_prior_source",
    )
    if not 0.0 <= replacement <= 1.0 or not 0.0 <= rate <= 1.0:
        raise ValueError("handoff source evidence rate is outside its domain")
    if type(observed) is not bool:
        raise ValueError("handoff inherited_runner_fields_observed must be boolean")
    expected_observed = any(
        candidate["observed"]
        for candidate in candidates
        if not candidate["prior_only"]
    )
    expected_sample = sum(
        candidate["recent_entered"] or 0
        for candidate in candidates
        if not candidate["prior_only"] and candidate["observed"]
    )
    if observed != expected_observed or sample != expected_sample:
        raise ValueError("handoff inherited-runner summary is inconsistent")
    if prior_source not in {"training_league", "candidate_pair_shrunk"}:
        raise ValueError("handoff inherited_runner_prior_source is invalid")
    bridge_mean = _number(
        evidence["base_bridge_mean_runs"], "handoff base_bridge_mean_runs"
    )
    bridge_uncertainty = _probability(
        evidence["base_bridge_uncertainty"],
        "handoff base_bridge_uncertainty",
    )
    if not 0.0 <= bridge_mean <= 30.0:
        raise ValueError("handoff base_bridge_mean_runs is outside its domain")


def _validate_handoff_candidate(value: Any, *, pitch: datetime) -> dict[str, Any]:
    candidate = _mapping(value, "v2 handoff candidate evidence")
    _closed(candidate, _HANDOFF_CANDIDATE_FIELDS, "v2 handoff candidate evidence")
    prior_only = candidate["prior_only"]
    observed = candidate["inherited_runner_fields_observed"]
    if type(prior_only) is not bool or type(observed) is not bool:
        raise ValueError("handoff candidate flags must be boolean")
    quality = _probability(candidate["component_quality"], "handoff component_quality")
    availability = _probability(
        candidate["availability_probability"],
        "handoff availability_probability",
    )
    shrunk_rate = _probability(
        candidate["shrunk_inherited_runner_rate"],
        "handoff shrunk_inherited_runner_rate",
    )
    workload = _count(
        candidate["workload_pitches_previous_3_days"],
        "handoff workload pitches",
    )
    appearances = _count(
        candidate["inherited_runner_appearances_previous_30_days"],
        "handoff inherited-runner appearances",
    )
    if workload > 100_000_000 or appearances > 100:
        raise ValueError("handoff candidate count exceeds its domain")

    if prior_only:
        for field in (
            "player_id",
            "role",
            "tier",
            "average_entry_inning",
            "recent_entered_with_runners",
            "recent_inherited_runners_scored",
            "season_inherited_runners",
            "season_inherited_runners_scored",
            "window_as_of",
        ):
            if candidate[field] is not None:
                raise ValueError(f"prior-only handoff {field} must be null")
        if observed or candidate["inherited_runner_prior_source"] != "training_league":
            raise ValueError("prior-only handoff inherited-runner evidence is invalid")
        if workload != 0 or appearances != 0:
            raise ValueError("prior-only handoff counts must be zero")
        recent_entered = None
    else:
        player_id = _text(candidate["player_id"], "handoff candidate player_id")
        role = _text(candidate["role"], f"handoff candidate {player_id} role")
        tier = _text(candidate["tier"], f"handoff candidate {player_id} tier")
        if _HANDOFF_ROLE_TIERS.get(role) != tier:
            raise ValueError("handoff candidate role and tier are inconsistent")
        entry = _number(
            candidate["average_entry_inning"],
            "handoff candidate average_entry_inning",
        )
        if not 1.0 <= entry <= 9.0:
            raise ValueError("handoff candidate entry inning is outside its domain")
        if _handoff_datetime(candidate["window_as_of"], "handoff candidate window_as_of") != pitch:
            raise ValueError("handoff candidate window_as_of must equal first pitch")
        recent_entered = _optional_count(
            candidate["recent_entered_with_runners"],
            "handoff recent_entered_with_runners",
        )
        recent_scored = _optional_count(
            candidate["recent_inherited_runners_scored"],
            "handoff recent_inherited_runners_scored",
        )
        season_entered = _optional_count(
            candidate["season_inherited_runners"],
            "handoff season_inherited_runners",
        )
        season_scored = _optional_count(
            candidate["season_inherited_runners_scored"],
            "handoff season_inherited_runners_scored",
        )
        counts = (recent_entered, recent_scored, season_entered, season_scored)
        if observed:
            if any(item is None for item in counts):
                raise ValueError("observed handoff inherited-runner counts are incomplete")
            if recent_scored > recent_entered or season_scored > season_entered:
                raise ValueError("handoff inherited-runner counts are incoherent")
        elif any(item is not None for item in counts):
            raise ValueError("unobserved handoff inherited-runner counts must be null")
        if candidate["inherited_runner_prior_source"] not in {
            "season_to_date",
            "training_league_no_season_exposure",
            "training_league",
        }:
            raise ValueError("handoff candidate prior source is invalid")
    return {
        "player_id": candidate["player_id"],
        "prior_only": prior_only,
        "quality": quality,
        "availability": availability,
        "shrunk_rate": shrunk_rate,
        "observed": observed,
        "recent_entered": recent_entered,
    }


def _validate_handoff_window(value: Any, *, pitch, days, label) -> None:
    window = _mapping(value, f"handoff {label} window")
    _closed(window, _HANDOFF_WINDOW_FIELDS, f"handoff {label} window")
    try:
        start = date.fromisoformat(window["start"])
        end = date.fromisoformat(window["end"])
    except (TypeError, ValueError) as error:
        raise ValueError(f"handoff {label} window dates are invalid") from error
    if (
        start != pitch.date() - timedelta(days=days)
        or end != pitch.date() - timedelta(days=1)
        or _handoff_datetime(window["as_of"], f"handoff {label} window as_of")
        != pitch
    ):
        raise ValueError(f"handoff {label} window is inconsistent")


def _validate_first_five_runtime(value: Any, artifact_hash: Any) -> None:
    runtime = _mapping(value, "v2 first-five calibration evidence")
    status = runtime.get("status")
    if status == "legacy_uncalibrated":
        _closed(
            runtime,
            frozenset(
                {
                    "schema_version",
                    "status",
                    "artifact_sha256",
                    "effective_share",
                    "source_quality_reason",
                }
            ),
            "v2 first-five legacy evidence",
        )
        if runtime["artifact_sha256"] is not None or artifact_hash is not None:
            raise ValueError("v2 first-five legacy artifact hash is invalid")
        share = _number(runtime["effective_share"], "first-five effective_share")
        if share != 5.0 / 9.0:
            raise ValueError("legacy first-five effective_share is invalid")
        if runtime["source_quality_reason"] != "first_five_calibration_artifact_unavailable":
            raise ValueError("v2 first-five legacy reason is invalid")
    elif status == "calibrated":
        _closed(
            runtime,
            frozenset(
                {
                    "schema_version",
                    "status",
                    "artifact_sha256",
                    "effective_share",
                    "calibration_confidence",
                    "bootstrap_standard_error",
                    "source_quality_reason",
                }
            ),
            "v2 first-five calibrated evidence",
        )
        if _hash(runtime["artifact_sha256"], "first-five artifact_sha256") != artifact_hash:
            raise ValueError("v2 first-five artifact hash mismatch")
        shares = _mapping(runtime["effective_share"], "first-five effective_share")
        _closed(shares, frozenset({"home", "away"}), "first-five effective_share")
        for side in ("home", "away"):
            share = _number(shares[side], f"first-five {side} effective_share")
            if not 0.0 <= share <= 1.0:
                raise ValueError("first-five effective_share must be a probability")
        confidence = _number(
            runtime["calibration_confidence"], "first-five calibration_confidence"
        )
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("first-five calibration_confidence must be a probability")
        if _number(runtime["bootstrap_standard_error"], "first-five bootstrap_standard_error") < 0:
            raise ValueError("first-five bootstrap_standard_error must be nonnegative")
        if runtime["source_quality_reason"] is not None:
            raise ValueError("calibrated first-five evidence cannot have a failure reason")
    else:
        raise ValueError("v2 first-five calibration status is invalid")
    if runtime.get("schema_version") != "first-five-calibration-runtime.v1":
        raise ValueError("v2 first-five runtime schema_version is invalid")


def _validate_evidence_timestamps(
    value: Any,
    pitch: datetime,
    *,
    expected_source_hashes: list[str],
) -> None:
    timestamps = _mapping(value, "v2 source_timestamps")
    _closed(
        timestamps,
        frozenset({"manifest", "sources", "snapshot", "components"}),
        "v2 source_timestamps",
    )
    manifest = _mapping(timestamps["manifest"], "v2 manifest timestamp")
    _closed(
        manifest,
        frozenset({"generated_at"}),
        "v2 manifest timestamp",
    )
    sources = _mapping(timestamps["sources"], "v2 source timestamps")
    if not sources:
        raise ValueError("v2 source timestamps must be nonempty")
    if sorted(sources) != expected_source_hashes:
        raise ValueError("v2 source timestamp hashes do not match current inputs")
    for source_hash, details in sources.items():
        _hash(source_hash, "v2 source timestamp hash")
        source = _mapping(details, f"v2 source timestamp {source_hash}")
        _closed(
            source,
            frozenset({"captured_at"}),
            f"v2 source timestamp {source_hash}",
        )

    def visit(item: Any, path: str) -> None:
        if isinstance(item, Mapping):
            for key, nested in item.items():
                if type(key) is not str:
                    raise ValueError("v2 evidence timestamp keys must be strings")
                visit(nested, f"{path}.{key}")
        elif isinstance(item, Sequence) and not isinstance(item, (str, bytes, bytearray)):
            for index, nested in enumerate(item):
                visit(nested, f"{path}[{index}]")
        elif item is not None:
            timestamp = _aware_datetime(item, path)
            if timestamp >= pitch:
                raise ValueError("v2 evidence timestamp must be before first pitch")

    visit(timestamps, "source_timestamps")


def _expected_lineage(value: Mapping[str, Any]) -> dict[str, Any]:
    expected = _mapping(value, "expected lineage")
    _closed(expected, _EXPECTED_FIELDS, "expected lineage")
    artifacts = _mapping(expected["artifact_sha256"], "expected artifact_sha256")
    _closed(artifacts, frozenset(COMPONENTS), "expected artifact_sha256")
    normalized_artifacts = {
        name: _optional_hash(artifacts[name], f"expected {name} artifact_sha256")
        for name in COMPONENTS
    }
    return {
        "artifact_sha256": normalized_artifacts,
        "source_sha256": _hash_list(
            expected["source_sha256"], "expected source_sha256"
        ),
        "config_sha256": _hash(expected["config_sha256"], "expected config_sha256"),
        "baseline_sha256": _hash(expected["baseline_sha256"], "expected baseline_sha256"),
        "cohort_sha256": _hash(expected["cohort_sha256"], "expected cohort_sha256"),
        "compiler_commit": _commit_hash(expected["compiler_commit"], "expected compiler_commit"),
        "simulator_commit": _commit_hash(expected["simulator_commit"], "expected simulator_commit"),
        "model_revision": _text(expected["model_revision"], "expected model_revision"),
        "evaluator_schema_version": _text(
            expected["evaluator_schema_version"], "expected evaluator_schema_version"
        ),
    }


def _require_current_expected_lineage(embedded, authoritative):
    for field in (
        "config_sha256",
        "baseline_sha256",
        "cohort_sha256",
        "compiler_commit",
        "simulator_commit",
        "model_revision",
        "evaluator_schema_version",
    ):
        if embedded[field] != authoritative[field]:
            raise ValueError(
                f"lifecycle expected {field} does not match current inputs"
            )
    for name in COMPONENTS:
        if (
            embedded["artifact_sha256"][name]
            != authoritative["artifact_sha256"][name]
        ):
            raise ValueError(
                f"lifecycle expected {name} artifact_sha256 does not match current inputs"
            )
    if embedded["source_sha256"] != authoritative["source_sha256"]:
        raise ValueError(
            "lifecycle expected source_sha256 does not match current inputs"
        )


def _validate_age(created_at, *, scheduled_first_pitch, max_age_days, label):
    if scheduled_first_pitch is None:
        if max_age_days is not None:
            raise ValueError("max_age_days requires scheduled_first_pitch")
        return
    pitch = _aware_datetime(scheduled_first_pitch, "scheduled first pitch")
    age = pitch - created_at
    if age <= timedelta(0):
        raise ValueError(f"{label} is future-dated or post-first-pitch")
    if max_age_days is not None:
        _validate_max_age_days(max_age_days)
        if age > timedelta(days=max_age_days):
            raise ValueError(f"{label} is stale")


def _validate_max_age_days(value, *, required=False):
    if value is None and not required:
        return
    if (
        type(value) is not int
        or value < 0
        or value > _MAX_CALIBRATION_AGE_DAYS
    ):
        raise ValueError(
            "max_age_days must be an integer between 0 and 36500"
        )


def _verify_checksum(value: Mapping[str, Any], label: str) -> None:
    claimed = _hash(value.get("sha256"), f"{label} sha256")
    actual = canonical_json_hash(value, omit_sha256=True)
    if claimed != actual:
        raise ValueError(f"{label} checksum mismatch")


def _verify_live_checksum(value: Mapping[str, Any], field: str, label: str) -> None:
    claimed = _hash(value.get(field), f"{label} {field}")
    payload = dict(value)
    payload.pop(field, None)
    encoded = canonical_json_bytes(payload) + b"\n"
    actual = "sha256:" + hashlib.sha256(encoded).hexdigest()
    if claimed != actual:
        raise ValueError(f"{label} checksum mismatch")


def _live_value_hash(value: Any) -> str:
    encoded = canonical_json_bytes(value) + b"\n"
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _snapshot(value: Mapping[str, Any] | bytes, label: str) -> dict[str, Any]:
    if type(value) is bytes:
        try:
            decoded = json.loads(
                value,
                object_pairs_hook=_strict_object,
                parse_constant=_reject_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ValueError(f"{label} is invalid JSON") from error
        return dict(_mapping(decoded, label))
    return dict(_mapping(_json_value(value, label), label))


def _strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"non-finite JSON number: {value}")


def _json_value(value: Any, label: str) -> Any:
    if isinstance(value, Mapping):
        result = {}
        try:
            items = list(value.items())
        except Exception as error:
            raise ValueError(f"{label} cannot be materialized") from error
        for key, item in items:
            if type(key) is not str:
                raise ValueError(f"{label} keys must be strings")
            if key in result:
                raise ValueError(f"{label} contains duplicate keys")
            result[key] = _json_value(item, f"{label}.{key}")
        return result
    if isinstance(value, (list, tuple)):
        return [_json_value(item, label) for item in value]
    if type(value) is float and not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    if value is None or type(value) in {str, int, float, bool}:
        return value
    raise ValueError(f"{label} contains unsupported {type(value).__name__}")


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    try:
        return dict(value)
    except Exception as error:
        raise ValueError(f"{label} cannot be materialized") from error


def _closed(value: Mapping[str, Any], expected: frozenset[str], label: str) -> None:
    actual = set(value)
    if actual != expected:
        unknown = sorted(actual - expected)
        missing = sorted(expected - actual)
        detail = []
        if unknown:
            detail.append("unknown=" + ",".join(unknown))
        if missing:
            detail.append("missing=" + ",".join(missing))
        raise ValueError(f"{label} fields are invalid ({'; '.join(detail)})")


def _text(value: Any, label: str) -> str:
    if type(value) is not str or not value or value.strip() != value:
        raise ValueError(f"{label} must be canonical non-empty text")
    return value


def _hash(value: Any, label: str) -> str:
    if type(value) is not str or _SHA256.fullmatch(value) is None:
        raise ValueError(f"{label} must be a canonical sha256")
    return value


def _optional_hash(value: Any, label: str) -> str | None:
    return None if value is None else _hash(value, label)


def _hash_list(value: Any, label: str) -> list[str]:
    if (
        type(value) is not list
        or not value
        or value != sorted(set(value))
    ):
        raise ValueError(f"{label} must be a sorted nonempty unique list")
    return [_hash(item, label) for item in value]


def _commit_hash(value: Any, label: str) -> str:
    if type(value) is not str or _COMMIT.fullmatch(value) is None:
        raise ValueError(f"{label} must be a full Git commit")
    return value


def _number(value: Any, label: str) -> float:
    if type(value) not in {int, float}:
        raise ValueError(f"{label} must be numeric")
    try:
        result = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(f"{label} is outside its numeric domain") from error
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite")
    return result


def _probability(value: Any, label: str) -> float:
    result = _number(value, label)
    if not 0.0 <= result <= 1.0:
        raise ValueError(f"{label} must be between zero and one")
    return result


def _count(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a nonnegative integer")
    return value


def _optional_count(value: Any, label: str) -> int | None:
    return None if value is None else _count(value, label)


def _handoff_datetime(value: Any, label: str) -> datetime:
    result = _aware_datetime(value, label)
    if result.utcoffset() != timedelta(hours=9):
        raise ValueError(f"{label} must use KST")
    return result


def _optional_handoff_datetime(value: Any, label: str) -> datetime | None:
    return None if value is None else _handoff_datetime(value, label)


def _iso_date(value: Any, label: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{label} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{label} must be an ISO date") from error
    if parsed.isoformat() != value:
        raise ValueError(f"{label} must be an ISO date")
    return value


def _aware_datetime(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif type(value) is str:
        try:
            result = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"{label} must be an ISO datetime") from error
    else:
        raise ValueError(f"{label} must be an ISO datetime")
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return result


__all__ = [
    "ACCEPTANCE_SCHEMA",
    "APPROVAL_SCHEMA",
    "COMPONENTS",
    "EVALUATOR_SCHEMA",
    "LIFECYCLE_STATES",
    "canonical_json_bytes",
    "canonical_json_hash",
    "compact_lifecycle",
    "lifecycle_allows_first_five_shadow",
    "normalize_live_game_artifact",
    "normalize_live_slate_artifact",
    "resolve_calibration_lifecycle",
    "validate_acceptance_manifest",
    "validate_approval_manifest",
    "validate_lifecycle_proof",
]
