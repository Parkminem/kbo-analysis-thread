"""Deterministic orchestration for one final live V2 slate."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import subprocess
from typing import Any

from .calibration_acceptance import (
    EVALUATOR_SCHEMA,
    compact_lifecycle,
    normalize_live_game_artifact,
    normalize_live_slate_artifact,
    resolve_calibration_lifecycle,
    validate_expected_lineage_shape,
)
from .comparison import compare_v1_v2
from .config import load_config_bytes
from .identities import IdentityError
from .live_input import (
    LiveInputError,
    _read_first_five_calibration_bytes,
    compile_live_game,
)
from .live_priors import LivePriorError, load_live_prior_snapshot
from .live_sources import LiveSourceError, load_live_source_manifest_bytes
from .market import (
    MarketThresholdError,
    canonical_json_hash as threshold_snapshot_hash,
    run_projection,
)
from .run_conversion_support import (
    build_run_conversion_gate,
    load_run_conversion_support,
)
from .v1_shadow import (
    ShadowValidationError,
    canonical_json_hash as shadow_artifact_hash,
    capture_v1_artifact,
    enroll_shadow_game,
    load_shadow_start,
    validate_v1_for_comparison,
)


_GAME_ID = re.compile(
    r"^(?:[A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9._:-]{0,126}[A-Za-z0-9])$"
)
_GAME_ERRORS = (LiveSourceError, LiveInputError, IdentityError, MarketThresholdError)


class _PinnedRoot:
    __slots__ = ("fd", "identity", "label", "path")

    def __init__(self, path: Path, label: str):
        self.path = path
        self.label = label
        self.fd = -1
        lexical = os.lstat(path)
        if stat.S_ISLNK(lexical.st_mode):
            raise ValueError(f"{label} itself must not be a symlink")
        try:
            self.fd = os.open(
                path,
                os.O_RDONLY
                | os.O_DIRECTORY
                | getattr(os, "O_NOFOLLOW", 0),
            )
            opened = os.fstat(self.fd)
            self.identity = (opened.st_dev, opened.st_ino)
            if (lexical.st_dev, lexical.st_ino) != self.identity:
                raise OSError(f"{label} was replaced while pinning")
        except BaseException:
            self.close()
            raise

    def verify(self) -> None:
        if self.fd < 0:
            raise OSError(f"{self.label} descriptor is closed")
        opened = os.fstat(self.fd)
        try:
            lexical = os.lstat(self.path)
        except FileNotFoundError as error:
            raise OSError(f"{self.label} root was replaced") from error
        if (
            stat.S_ISLNK(lexical.st_mode)
            or not stat.S_ISDIR(lexical.st_mode)
            or (opened.st_dev, opened.st_ino) != self.identity
            or (lexical.st_dev, lexical.st_ino) != self.identity
        ):
            raise OSError(f"{self.label} root was replaced")

    def close(self) -> None:
        if self.fd >= 0:
            descriptor = self.fd
            self.fd = -1
            os.close(descriptor)


def validate_live_artifact_request(
    *,
    live_artifact_version,
    acceptance_manifest_path,
    approval_manifest_path,
    acceptance_expected_lineage,
) -> None:
    if live_artifact_version not in {"v1", "v2"}:
        raise ValueError("live_artifact_version must be v1 or v2")
    lifecycle_supplied = any(
        value is not None
        for value in (
            acceptance_manifest_path,
            approval_manifest_path,
            acceptance_expected_lineage,
        )
    )
    if live_artifact_version == "v1" and lifecycle_supplied:
        raise ValueError("calibration lifecycle options are only valid for v2")
    if approval_manifest_path is not None and acceptance_manifest_path is None:
        raise ValueError("an acceptance manifest is required for an approval manifest")
    if (
        acceptance_expected_lineage is not None
        and acceptance_manifest_path is None
    ):
        raise ValueError(
            "an acceptance manifest is required for acceptance expected lineage"
        )
    if (
        acceptance_manifest_path is not None
        and acceptance_expected_lineage is None
    ):
        raise ValueError(
            "acceptance expected lineage is required for an acceptance manifest"
        )
    if acceptance_expected_lineage is not None:
        validate_expected_lineage_shape(acceptance_expected_lineage)


def project_live_slate(
    manifest_path,
    fitted_path,
    config_path,
    repository_root,
    mode,
    output_root,
    report_root,
    v1_root=None,
    shadow_start_path=None,
    live_artifact_version="v1",
    acceptance_manifest_path=None,
    approval_manifest_path=None,
    acceptance_expected_lineage=None,
) -> dict[str, Any]:
    """Project every game in a final snapshot while isolating known game errors."""

    if mode not in {"prospective", "replay"}:
        raise ValueError("mode must be prospective or replay")
    validate_live_artifact_request(
        live_artifact_version=live_artifact_version,
        acceptance_manifest_path=acceptance_manifest_path,
        approval_manifest_path=approval_manifest_path,
        acceptance_expected_lineage=acceptance_expected_lineage,
    )

    try:
        config_bytes = Path(config_path).read_bytes()
    except (OSError, TypeError) as error:
        raise ValueError("cannot read configuration snapshot") from error
    config = load_config_bytes(config_bytes, source=str(config_path))
    try:
        fitted_bytes = Path(fitted_path).read_bytes()
    except (OSError, TypeError) as error:
        raise LivePriorError("cannot read fitted artifact snapshot") from error
    priors, fitted_payload = load_live_prior_snapshot(fitted_bytes, config)
    try:
        manifest_bytes = Path(manifest_path).read_bytes()
    except (OSError, TypeError) as error:
        raise LiveSourceError("cannot read live source manifest snapshot") from error
    bundle = load_live_source_manifest_bytes(manifest_bytes, repository_root)
    _verify_fitted_contract(priors, bundle.manifest.fitted_contract)
    games = _discover_games(bundle)
    acceptance_bytes = _read_optional_snapshot(
        acceptance_manifest_path, "calibration acceptance manifest"
    )
    approval_bytes = _read_optional_snapshot(
        approval_manifest_path, "calibration approval manifest"
    )

    _reject_lexical_root_symlink(output_root, "output root")
    _reject_lexical_root_symlink(report_root, "report root")
    if shadow_start_path is not None:
        _reject_lexical_root_symlink(
            Path(shadow_start_path).parent, "shadow root"
        )
    planned_roots = [
        ("output root", _planned_root(output_root, "output root")),
        ("report root", _planned_root(report_root, "report root")),
    ]
    if shadow_start_path is not None:
        planned_roots.append(
            (
                "shadow root",
                _planned_root(Path(shadow_start_path).parent, "shadow root"),
            )
        )
    if v1_root is not None:
        planned_roots.append(("V1 root", _planned_root(v1_root, "V1 root")))
    _validate_separate_roots(planned_roots)

    planned = dict(planned_roots)
    planned_output = planned["output root"]
    planned_reports = planned["report root"]
    output = _root(output_root, "output root", create=True, reject_symlink=True)
    reports = _root(report_root, "report root", create=True, reject_symlink=True)
    actual_roots = [
        ("output root", output.resolve(strict=True)),
        ("report root", reports.resolve(strict=True)),
    ]
    resolved_v1_root = None
    if v1_root is not None:
        resolved_v1_root = _root(v1_root, "V1 root")
        actual_roots.append(("V1 root", resolved_v1_root.resolve(strict=True)))
    shadow_root = None
    if shadow_start_path is not None:
        shadow_root = _root(
            Path(shadow_start_path).parent,
            "shadow root",
            reject_symlink=True,
        )
        actual_roots.append(("shadow root", shadow_root.resolve(strict=True)))
    _validate_separate_roots(actual_roots)

    pinned_roots = []
    try:
        output_store = _PinnedRoot(output, "output root")
        pinned_roots.append(output_store)
        report_store = _PinnedRoot(reports, "report root")
        pinned_roots.append(report_store)
        shadow_store = None
        if shadow_root is not None:
            shadow_store = _PinnedRoot(shadow_root, "shadow root")
            pinned_roots.append(shadow_store)
        result = _project_pinned_slate(
            manifest_bytes=manifest_bytes,
            config_bytes=config_bytes,
            config=config,
            fitted_bytes=fitted_bytes,
            fitted_payload=fitted_payload,
            priors=priors,
            bundle=bundle,
            games=games,
            mode=mode,
            output=output,
            output_store=output_store,
            resolved_v1_root=resolved_v1_root,
            shadow_start_path=shadow_start_path,
            shadow_store=shadow_store,
            live_artifact_version=live_artifact_version,
            acceptance_bytes=acceptance_bytes,
            approval_bytes=approval_bytes,
            acceptance_expected_lineage=acceptance_expected_lineage,
        )
        for pinned_root in pinned_roots:
            pinned_root.verify()
        return result
    finally:
        for pinned_root in reversed(pinned_roots):
            pinned_root.close()


def _project_pinned_slate(
    *,
    manifest_bytes,
    config_bytes,
    config,
    fitted_bytes,
    fitted_payload,
    priors,
    bundle,
    games,
    mode,
    output,
    output_store,
    resolved_v1_root,
    shadow_start_path,
    shadow_store,
    live_artifact_version,
    acceptance_bytes,
    approval_bytes,
    acceptance_expected_lineage,
):
    global_provenance = {
        "manifest_hash": _hash_bytes(manifest_bytes),
        "config_hash": _hash_bytes(config_bytes),
        "feature_schema_hash": priors.feature_schema_hash,
        "parameter_hash": priors.parameter_hash,
        "fitted_artifact_hash": priors.fitted_artifact_hash,
        "fitted_artifact_revision": _hash_bytes(fitted_bytes),
        "source_hashes": sorted(
            {reference.sha256 for reference in bundle.references.values()}
        ),
    }

    shadow_epoch = None
    if mode == "prospective" and shadow_start_path is not None:
        shadow_store.verify()
        shadow_epoch = load_shadow_start(
            Path(shadow_start_path).name,
            root_fd=shadow_store.fd,
        )
        shadow_store.verify()
        _verify_shadow_epoch(shadow_epoch, global_provenance)

    rows: dict[str, dict[str, Any]] = {}
    result_keys = _result_game_keys(games)
    shadow_rows: list[dict[str, Any]] = []
    projected = 0
    blocked = 0
    market_partial = 0
    game_date = bundle.manifest.game_date.isoformat()
    game_schema = (
        "v2-live-game.v2"
        if live_artifact_version == "v2"
        else "v2-live-game.v1"
    )
    slate_schema = (
        "v2-live-slate.v2"
        if live_artifact_version == "v2"
        else "v2-live-slate.v1"
    )
    for game_ordinal, game in games:
        raw_game_id = game.get("game_id")
        result_game_key = result_keys[game_ordinal]
        try:
            game_id = _game_id(raw_game_id)
            artifact_path = _artifact_path(output, game_date, f"{game_id}.json")
            compiled = compile_live_game(
                game,
                bundle,
                priors,
                config,
                mode,
                live_artifact_version=live_artifact_version,
            )
            v2_calibration = None
            baseball_input = _jsonable(compiled.baseball_input)
            priority_context = _jsonable(compiled.priority_context)
            quality = _jsonable(compiled.quality)
            if live_artifact_version == "v2":
                v2_calibration = _prepare_v2_calibration(
                    game=game,
                    compiled=compiled,
                    config=config,
                    config_hash=global_provenance["config_hash"],
                    repository_root=bundle.repository_root,
                    priors=priors,
                    acceptance_bytes=acceptance_bytes,
                    approval_bytes=approval_bytes,
                    acceptance_expected_lineage=acceptance_expected_lineage,
                )
                baseball_input = v2_calibration["baseball_input"]
                priority_context = v2_calibration["priority_context"]
                quality = v2_calibration["quality"]
            v1_payload, v1_path = _find_v1_payload(
                resolved_v1_root, game_date, game_id
            )
            try:
                if v1_payload is not None:
                    v1_payload = validate_v1_for_comparison(v1_payload)
                _validate_v1_game_identity(v1_payload, game, game_id)
                v1_artifact = _prepare_v1_shadow_artifact(
                    mode, shadow_epoch, game, game_id, v1_payload
                )
            except ShadowValidationError as error:
                raise LiveInputError(f"invalid V1 capture input: {error}") from error
            pregame = {
                "game_id": game_id,
                "model_version": priors.model_version,
                "feature_schema_hash": priors.feature_schema_hash,
                "config": config.simulation.model_dump(mode="python"),
                "baseball_input": baseball_input,
            }
            projection = run_projection(
                pregame,
                fitted_model=fitted_payload,
                thresholds=compiled.thresholds,
                priority_policy=config.market.side_priority.model_dump(
                    mode="python"
                ),
                priority_context=priority_context,
                calibration_expected_lineage=(
                    None
                    if v2_calibration is None
                    else v2_calibration["expected_lineage"]
                ),
                calibration_scheduled_first_pitch=(
                    None
                    if v2_calibration is None
                    else game["scheduled_first_pitch"]
                ),
                calibration_max_age_days=(
                    None
                    if v2_calibration is None
                    else config.live.calibration_artifact_max_age_days
                ),
            )
            projection_payload = projection.to_dict()
            if v2_calibration is not None:
                projection_payload["calibration_lifecycle"] = v2_calibration[
                    "lifecycle_proof"
                ]
            comparison = compare_v1_v2(
                v1_payload,
                projection_payload,
                expected_calibration_lineage=(
                    None
                    if v2_calibration is None
                    else v2_calibration["expected_lineage"]
                ),
                calibration_scheduled_first_pitch=(
                    None
                    if v2_calibration is None
                    else game["scheduled_first_pitch"]
                ),
                calibration_max_age_days=(
                    None
                    if v2_calibration is None
                    else config.live.calibration_artifact_max_age_days
                ),
            )
            market = dict(projection_payload["market_evaluation"])
            market["provenance"] = _jsonable(projection.provenance)
            market["threshold_snapshot"] = _jsonable(compiled.thresholds)
            diagnostics = {}
            if (
                v2_calibration is not None
                and v2_calibration["lifecycle"]["states"]["first_five"]
                == "legacy_uncalibrated"
            ):
                diagnostics = _hide_legacy_first_five_probability(
                    market, comparison
                )
            market_status = str(market["status"])
            baseball_hash = _hash_json(projection_payload["baseball_projection"])
            draw_hash = _qualified_hash(projection.draw_hash)
            artifact = {
                "schema_version": game_schema,
                "game_id": game_id,
                "game_date": game_date,
                "mode": mode,
                "status": "projected",
                "market_status": market_status,
                "provenance": {
                    **global_provenance,
                    "source_hashes": list(compiled.source_hashes),
                    "source_timestamps": (
                        _v2_source_timestamps(compiled, bundle)
                        if v2_calibration is not None
                        else _jsonable(compiled.source_timestamps)
                    ),
                    "fitted": _jsonable(compiled.fitted_provenance),
                },
                "baseball_hash": baseball_hash,
                "baseball_input_hash": _qualified_hash(
                    projection.baseball_input_hash
                ),
                "draw_hash": draw_hash,
                "simulation_hash": baseball_hash,
                "baseball_projection": projection_payload["baseball_projection"],
                "market_evaluation": market,
                "comparison": comparison,
                "priority_context": priority_context,
                "quality": quality,
                "data_quality": _jsonable(compiled.data_quality),
                "response_detail": _jsonable(compiled.response_detail),
            }
            if v2_calibration is not None:
                artifact.update(
                    {
                        "scheduled_first_pitch": game[
                            "scheduled_first_pitch"
                        ],
                        "calibration_lineage": v2_calibration["lineage"],
                        "calibration_lifecycle": v2_calibration["lifecycle"],
                        "calibration_evidence": v2_calibration["evidence"],
                        "diagnostics": diagnostics,
                    }
                )
                _validate_v2_game_for_write(
                    artifact,
                    expected_lineage=v2_calibration["expected_lineage"],
                    max_age_days=config.live.calibration_artifact_max_age_days,
                )
            artifact_hash = _hash_json(artifact)
            _write_immutable(
                output_store, game_date, f"{game_id}.json", artifact
            )

            shadow_status = _shadow_status(
                mode=mode,
                input_prospective_eligible=compiled.prospective_eligible,
                epoch=shadow_epoch,
                shadow_store=shadow_store,
                output_root=output,
                output_store=output_store,
                game_date=game_date,
                game=game,
                game_id=game_id,
                v1_payload=v1_payload,
                v1_artifact=v1_artifact,
                v1_path=v1_path,
                projection_artifact=artifact,
                manifest_generated_at=bundle.manifest.generated_at,
            )
            shadow_rows.append(shadow_status)
            projected += 1
            if market_status != "available":
                market_partial += 1
            rows[result_game_key] = {
                "game_id": game_id,
                "status": "projected",
                "market_status": market_status,
                "prospective_eligible": compiled.prospective_eligible,
                "artifact_path": str(artifact_path),
                "artifact_hash": artifact_hash,
                "artifact_schema_version": artifact["schema_version"],
                "baseball_hash": baseball_hash,
                "draw_hash": draw_hash,
                "data_quality": _jsonable(compiled.data_quality),
                "shadow": shadow_status,
            }
        except _GAME_ERRORS as error:
            blocked += 1
            blocked_game_id = (
                result_game_key
                if live_artifact_version == "v2"
                else raw_game_id
            )
            blocked_row = {
                "game_id": blocked_game_id,
                "status": "blocked",
                "market_status": "not_evaluated",
                "prospective_eligible": False,
                "artifact_path": None,
                "error": {
                    "type": type(error).__name__,
                    "message": str(error),
                },
                "shadow": {
                    "eligible": False,
                    "enrolled": False,
                    "reason": "game_blocked",
                },
            }
            shadow_rows.append(blocked_row["shadow"])
            if live_artifact_version == "v2" or (
                type(raw_game_id) is str and _GAME_ID.fullmatch(raw_game_id)
            ):
                blocked_artifact = {
                    "schema_version": game_schema,
                    "game_id": blocked_game_id,
                    "game_date": game_date,
                    "mode": mode,
                    "status": "blocked",
                    "market_status": "not_evaluated",
                    "provenance": global_provenance,
                    "error": blocked_row["error"],
                }
                if live_artifact_version == "v2":
                    blocked_artifact.update(
                        _blocked_v2_lineage(
                            config_hash=global_provenance["config_hash"],
                            provenance=global_provenance,
                        )
                    )
                    _validate_v2_game_for_write(blocked_artifact)
                blocked_path = _artifact_path(
                    output, game_date, f"{blocked_game_id}.json"
                )
                _write_immutable(
                    output_store,
                    game_date,
                    f"{blocked_game_id}.json",
                    blocked_artifact,
                )
                blocked_row["artifact_path"] = str(blocked_path)
                blocked_row["artifact_hash"] = _hash_json(blocked_artifact)
                blocked_row["artifact_schema_version"] = blocked_artifact[
                    "schema_version"
                ]
            rows[result_game_key] = blocked_row

    slate = {
        "schema_version": slate_schema,
        "game_date": game_date,
        "mode": mode,
        "artifact_root": str(output),
        "projected": projected,
        "blocked": blocked,
        "market_partial": market_partial,
        "counts": {
            "projected": projected,
            "blocked": blocked,
            "market_partial": market_partial,
        },
        "games": {key: rows[key] for key in sorted(rows)},
        "shadow": _slate_shadow_status(mode, shadow_epoch, shadow_rows),
    }
    slate["slate_hash"] = _hash_json(slate)
    if live_artifact_version == "v2":
        try:
            normalize_live_slate_artifact(slate)
        except ValueError as error:
            raise LiveInputError(f"v2 live slate is invalid: {error}") from error
    slate_path = _artifact_path(output, game_date, "slate.json")
    _write_immutable(output_store, game_date, "slate.json", slate)
    return {**slate, "slate_path": str(slate_path)}


def _prepare_v2_calibration(
    *,
    game,
    compiled,
    config,
    config_hash,
    repository_root,
    priors,
    acceptance_bytes,
    approval_bytes,
    acceptance_expected_lineage,
):
    # The fitted modules reuse the live compiler while constructing training
    # rows, so importing them at module load time would create an orchestrator
    # cycle through live_pipeline.
    from .first_five_calibration import load_first_five_calibration
    from .handoff_residual import load_handoff_residual

    pitch = _aware_datetime(
        game.get("scheduled_first_pitch"), "scheduled first pitch"
    )
    max_age_days = config.live.calibration_artifact_max_age_days
    baseball = _jsonable(compiled.baseball_input)
    priority_context = _jsonable(compiled.priority_context)
    quality = _jsonable(compiled.quality)

    first_runtime = deepcopy(baseball["first_five_calibration"])
    first_artifact_hash = first_runtime.get("artifact_sha256")
    if first_runtime.get("status") == "calibrated":
        try:
            first_snapshot = _calibration_snapshot(
                repository_root,
                config.live.first_five_calibration_artifact,
                "first-five-calibration-v1.json",
            )
            first_artifact = load_first_five_calibration(
                first_snapshot,
                scheduled_first_pitch=pitch,
                max_age_days=max_age_days,
            )
        except (OSError, ValueError) as error:
            raise LiveInputError(
                f"first-five calibration artifact is invalid: {error}"
            ) from error
        if first_artifact.sha256 != first_artifact_hash:
            raise LiveInputError("first-five calibration artifact hash changed")
        if (
            first_artifact.calibration_confidence
            < first_artifact.minimum_calibration_confidence
        ):
            first_artifact_hash = None
            first_runtime = _legacy_first_five_runtime()
    else:
        first_artifact_hash = None

    try:
        handoff_snapshot = _calibration_snapshot(
            repository_root,
            config.live.bullpen_handoff_residual_artifact,
            "bullpen-handoff-residual-v1.json",
        )
        handoff_artifact = load_handoff_residual(
            handoff_snapshot,
            scheduled_first_pitch=pitch,
            max_age_days=max_age_days,
        )
    except (OSError, ValueError) as error:
        raise LiveInputError(
            f"handoff residual artifact is unavailable or invalid: {error}"
        ) from error

    conversion_gate = deepcopy(priority_context["run_conversion_gate"])
    conversion_artifact_hash = None
    if conversion_gate.get("status") == "available":
        try:
            conversion_snapshot = _calibration_snapshot(
                repository_root,
                config.live.run_conversion_support_artifact,
                "run-conversion-support-v1.json",
            )
            conversion_artifact = load_run_conversion_support(
                conversion_snapshot,
                scheduled_first_pitch=pitch,
                max_age_days=max_age_days,
            )
        except (OSError, ValueError) as error:
            raise LiveInputError(
                f"run-conversion support artifact is invalid: {error}"
            ) from error
        conversion_artifact_hash = conversion_artifact.sha256

    available_hashes = {
        "first_five": first_artifact_hash,
        "handoff": handoff_artifact.sha256,
        "run_conversion": conversion_artifact_hash,
    }
    expected = _live_acceptance_expected(
        acceptance_bytes=acceptance_bytes,
        supplied=acceptance_expected_lineage,
        artifact_hashes=available_hashes,
        config_hash=config_hash,
        model_revision=str(priors.model_version),
        source_hashes=compiled.source_hashes,
    )
    try:
        lifecycle_proof = resolve_calibration_lifecycle(
            acceptance=acceptance_bytes,
            approval=approval_bytes,
            expected=expected,
            scheduled_first_pitch=pitch,
            max_age_days=max_age_days,
        )
    except ValueError as error:
        raise LiveInputError(f"calibration lifecycle is invalid: {error}") from error
    states = lifecycle_proof["states"]
    if states["handoff"] == "legacy_uncalibrated":
        raise LiveInputError(
            "handoff residual requires its own passing lifecycle decision"
        )

    if states["first_five"] == "legacy_uncalibrated":
        first_runtime = _legacy_first_five_runtime()
        baseball["first_five_calibration"] = first_runtime
        _append_quality_flag(quality, "first_five_calibration_artifact_unavailable")
    elif first_artifact_hash is None:
        raise LiveInputError(
            "first-five lifecycle passed without a valid fitted artifact"
        )

    if states["run_conversion"] == "legacy_uncalibrated":
        conversion_gate = _unavailable_conversion_gate(conversion_gate)
        priority_context["run_conversion_gate"] = conversion_gate
        _append_quality_flag(quality, "run_conversion_support_artifact_unavailable")
    elif conversion_artifact_hash is None:
        raise LiveInputError(
            "run-conversion lifecycle passed without a valid fitted artifact"
        )

    handoff_values = handoff_artifact.runtime_values(config.live)
    for side in ("home", "away"):
        cluster = baseball["bullpen"][side]["handoff_cluster"]
        cluster.update(handoff_values)
        cluster["status"] = "calibrated"
        cluster["artifact_sha256"] = handoff_artifact.sha256

    priority_context["calibration_lifecycle"] = lifecycle_proof
    effective_hashes = {
        "first_five": (
            first_artifact_hash
            if states["first_five"] != "legacy_uncalibrated"
            else None
        ),
        "handoff": handoff_artifact.sha256,
        "run_conversion": (
            conversion_artifact_hash
            if states["run_conversion"] != "legacy_uncalibrated"
            else None
        ),
    }
    evidence = {
        "first_five": deepcopy(first_runtime),
        "handoff": {
            side: deepcopy(baseball["bullpen"][side]["handoff_cluster"])
            for side in ("home", "away")
        },
        "run_conversion": deepcopy(conversion_gate),
    }
    return {
        "baseball_input": baseball,
        "priority_context": priority_context,
        "quality": quality,
        "lifecycle_proof": lifecycle_proof,
        "lifecycle": compact_lifecycle(
            lifecycle_proof,
            expected=expected,
            scheduled_first_pitch=pitch,
            max_age_days=max_age_days,
        ),
        "expected_lineage": expected,
        "lineage": {
            "schema_version": "v2-calibration-lineage.v1",
            "config_sha256": config_hash,
            "source_sha256": list(compiled.source_hashes),
            "artifact_sha256": effective_hashes,
            "acceptance_sha256": lifecycle_proof["acceptance_sha256"],
            "approval_sha256": lifecycle_proof["approval_sha256"],
        },
        "evidence": evidence,
    }


def _validate_v2_game_for_write(
    artifact, *, expected_lineage=None, max_age_days=None
):
    try:
        normalize_live_game_artifact(
            artifact,
            expected_lineage=expected_lineage,
            max_age_days=max_age_days,
        )
    except ValueError as error:
        raise LiveInputError(f"v2 live game is invalid: {error}") from error


def _legacy_first_five_runtime():
    return {
        "schema_version": "first-five-calibration-runtime.v1",
        "status": "legacy_uncalibrated",
        "artifact_sha256": None,
        "effective_share": 5.0 / 9.0,
        "source_quality_reason": "first_five_calibration_artifact_unavailable",
    }


def _unavailable_conversion_gate(gate):
    try:
        return build_run_conversion_gate(
            {
                "components": gate["home"]["components"],
                "coverage": gate["home"]["coverage"],
            },
            {
                "components": gate["away"]["components"],
                "coverage": gate["away"]["coverage"],
            },
            None,
        )
    except (KeyError, TypeError, ValueError) as error:
        raise LiveInputError(
            f"run-conversion unavailable gate cannot be completed: {error}"
        ) from error


def _append_quality_flag(quality, flag):
    flags = list(quality.get("flags", ()))
    if flag not in flags:
        flags.append(flag)
    quality["flags"] = flags


def _calibration_snapshot(repository_root, configured, expected_name):
    if type(configured) is not str:
        raise ValueError("calibration artifact path must be text")
    relative = PurePosixPath(configured)
    if (
        relative.is_absolute()
        or relative.as_posix() != configured
        or relative.parts[:2] != ("data", "fitted")
        or relative.name != expected_name
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise ValueError("calibration artifact path is invalid")
    return _read_first_five_calibration_bytes(
        Path(repository_root), relative
    )


def _live_acceptance_expected(
    *,
    acceptance_bytes,
    supplied,
    artifact_hashes,
    config_hash,
    model_revision,
    source_hashes,
):
    compiler_commit = _source_revision(Path(__file__))
    simulator_commit = _source_revision(
        Path(__file__).with_name("simulation.py")
    )
    implementation_revision = _source_revision(
        Path(__file__).with_name("evaluate.py")
    )
    if supplied is None:
        if acceptance_bytes is not None:
            raise LiveInputError(
                "acceptance expected lineage is required for an acceptance manifest"
            )
        baseline_hash = cohort_hash = _hash_bytes(b"")
        return {
            "artifact_sha256": dict(artifact_hashes),
            "source_sha256": list(source_hashes),
            "official_result_sha256": [],
            "config_sha256": config_hash,
            "baseline_sha256": baseline_hash,
            "cohort_sha256": cohort_hash,
            "compiler_commit": compiler_commit,
            "simulator_commit": simulator_commit,
            "model_revision": model_revision,
            "evaluator_schema_version": EVALUATOR_SCHEMA,
            "implementation_revision": implementation_revision,
        }
    try:
        expected = validate_expected_lineage_shape(supplied)
    except ValueError as error:
        raise LiveInputError(
            f"acceptance expected lineage is invalid: {error}"
        ) from error
    actual = {
        "artifact_sha256": dict(artifact_hashes),
        "source_sha256": list(source_hashes),
        "config_sha256": config_hash,
        "compiler_commit": compiler_commit,
        "simulator_commit": simulator_commit,
        "model_revision": model_revision,
        "evaluator_schema_version": EVALUATOR_SCHEMA,
        "implementation_revision": implementation_revision,
    }
    mismatches = sorted(
        name for name, value in actual.items() if expected.get(name) != value
    )
    if mismatches:
        raise LiveInputError(
            "acceptance expected lineage mismatch: " + ", ".join(mismatches)
        )
    return expected


def _v2_source_timestamps(compiled, bundle):
    timestamps = _jsonable(compiled.source_timestamps)
    raw_sources = timestamps.get("sources")
    if not isinstance(raw_sources, dict) or not raw_sources:
        raise LiveInputError("v2 source timestamps are incomplete")
    bound = {}
    for source_id, details in raw_sources.items():
        reference = bundle.references.get(source_id)
        if reference is None or not isinstance(details, dict):
            raise LiveInputError("v2 source timestamp binding is invalid")
        captured_at = details.get("captured_at")
        existing = bound.get(reference.sha256)
        if existing is not None and existing["captured_at"] != captured_at:
            raise LiveInputError("v2 source timestamp binding is ambiguous")
        bound[reference.sha256] = {"captured_at": captured_at}
    if sorted(bound) != list(compiled.source_hashes):
        raise LiveInputError("v2 source timestamp hashes are incomplete")
    timestamps["sources"] = {key: bound[key] for key in sorted(bound)}
    return timestamps


def _source_revision(path):
    root = Path(__file__).resolve().parents[2]
    try:
        revision = subprocess.run(
            ["git", "log", "-1", "--format=%H", "--", str(path)],
            cwd=root,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise LiveInputError("cannot determine calibration implementation revision") from error
    if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise LiveInputError("calibration implementation revision is invalid")
    return revision


def _read_optional_snapshot(path, label):
    if path is None:
        return None
    # A module-level import would cycle through pregame_pipeline.orchestrator.
    from .calibration_data import MAX_JSON_BYTES

    return _read_pinned_bounded_regular_file(
        path,
        label,
        max_bytes=MAX_JSON_BYTES,
    )


def _read_pinned_bounded_regular_file(path, label, *, max_bytes):
    """Read one stable, bounded regular-file snapshot without following links."""

    try:
        source = os.fspath(path)
        before = os.lstat(source)
    except (OSError, TypeError) as error:
        raise ValueError(f"cannot read {label}") from error
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        raise ValueError(f"{label} must be a regular file")
    if before.st_size <= 0:
        raise ValueError(f"{label} must not be empty")
    if before.st_size > max_bytes:
        raise ValueError(f"{label} exceeds the size limit")

    flags = os.O_RDONLY
    for name in ("O_CLOEXEC", "O_NONBLOCK", "O_NOFOLLOW"):
        flags |= getattr(os, name, 0)
    descriptor = -1
    try:
        descriptor = os.open(source, flags)
        opened = os.fstat(descriptor)
        if _authority_file_signature(opened) != _authority_file_signature(
            before
        ):
            raise ValueError(f"{label} changed while being opened")
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(
                descriptor,
                min(65_536, max_bytes + 1 - total),
            )
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)
        after = os.fstat(descriptor)
        try:
            final = os.lstat(source)
        except OSError as error:
            raise ValueError(f"{label} changed while reading") from error
    except ValueError:
        raise
    except OSError as error:
        raise ValueError(f"cannot read {label} safely") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    if len(raw) > max_bytes:
        raise ValueError(f"{label} exceeds the size limit")
    signature = _authority_file_signature(before)
    if (
        len(raw) != before.st_size
        or _authority_file_signature(opened) != signature
        or _authority_file_signature(after) != signature
        or _authority_file_signature(final) != signature
    ):
        raise ValueError(f"{label} changed while reading")
    return raw


def _authority_file_signature(file_stat):
    return (
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_mode,
        file_stat.st_nlink,
        file_stat.st_size,
        file_stat.st_mtime_ns,
        file_stat.st_ctime_ns,
    )


def _aware_datetime(value, label):
    if type(value) is not str:
        raise LiveInputError(f"{label} must be an ISO datetime")
    try:
        result = datetime.fromisoformat(value)
    except ValueError as error:
        raise LiveInputError(f"{label} must be an ISO datetime") from error
    if result.tzinfo is None or result.utcoffset() is None:
        raise LiveInputError(f"{label} must be timezone-aware")
    return result


def _hide_legacy_first_five_probability(market, comparison):
    diagnostics = {}
    product = market.get("products", {}).get("first_five_total")
    if isinstance(product, Mapping):
        diagnostics["legacy_first_five_total"] = deepcopy(product)
        public = dict(product)
        public["status"] = "diagnostic_only"
        public["probabilities"] = {
            "under": None,
            "over": None,
            "push": None,
        }
        public.pop("_decision_probabilities", None)
        market["products"]["first_five_total"] = public
        market["priorities"] = [
            row
            for row in market.get("priorities", [])
            if not (
                row.get("kind") == "total"
                and row.get("segment") == "first_five"
            )
        ]
        market["status"] = "partial"
    compared = comparison.get("products", {}).get("first_five_total")
    if isinstance(compared, Mapping):
        compared["available"] = False
        compared["selection_probability"] = None
        compared["raw_probabilities"] = {
            "under": None,
            "over": None,
            "push": None,
        }
        compared["status"] = "diagnostic_only"
    comparison["v2_diagnostic_priority"] = [
        row
        for row in comparison.get("v2_diagnostic_priority", [])
        if row.get("product") != "first_five_total"
    ]
    return diagnostics


def _blocked_v2_lineage(*, config_hash, provenance):
    blocked_provenance = deepcopy(provenance)
    blocked_provenance["source_timestamps"] = {}
    return {
        "scheduled_first_pitch": None,
        "provenance": blocked_provenance,
        "calibration_lineage": {
            "schema_version": "v2-calibration-lineage.v1",
            "config_sha256": config_hash,
            "source_sha256": list(provenance["source_hashes"]),
            "artifact_sha256": {
                "first_five": None,
                "handoff": None,
                "run_conversion": None,
            },
            "acceptance_sha256": None,
            "approval_sha256": None,
        },
    }


def _verify_fitted_contract(priors, contract) -> None:
    expected = contract.model_dump(mode="python")
    actual = {
        "feature_schema_hash": priors.feature_schema_hash,
        "parameter_hash": priors.parameter_hash,
        "fitted_artifact_hash": priors.fitted_artifact_hash,
    }
    mismatches = sorted(key for key in expected if expected[key] != actual[key])
    if mismatches:
        raise LivePriorError(
            "fitted contract mismatch: " + ", ".join(mismatches)
        )


def _verify_shadow_epoch(epoch, provenance) -> None:
    expected = {
        "config_hash": provenance["config_hash"],
        "feature_schema_hash": provenance["feature_schema_hash"],
        "parameter_hash": provenance["parameter_hash"],
        "fitted_artifact_revision": provenance["fitted_artifact_revision"],
    }
    mismatches = sorted(key for key in expected if epoch[key] != expected[key])
    if mismatches:
        raise ShadowValidationError(
            "shadow epoch mismatch: " + ", ".join(mismatches)
        )


def _discover_games(bundle) -> list[tuple[int, dict[str, Any]]]:
    payload = bundle.payload(bundle.manifest.final_snapshot_source_id)
    raw_games = payload.get("games")
    if not isinstance(raw_games, Sequence) or isinstance(
        raw_games, (str, bytes, bytearray)
    ):
        raise LiveSourceError("final snapshot games must be a sequence")
    games = []
    seen = set()
    for ordinal, raw in enumerate(raw_games, 1):
        if not isinstance(raw, Mapping):
            raise LiveSourceError("final snapshot games must contain objects")
        game = _jsonable(raw)
        game_id = game.get("game_id")
        if type(game_id) is str:
            if game_id in seen:
                raise LiveSourceError(f"duplicate final snapshot game_id: {game_id}")
            seen.add(game_id)
        games.append((ordinal, game))
    return sorted(
        games,
        key=lambda item: (_stable_sort_key(item[1].get("game_id")), item[0]),
    )


def _result_game_keys(
    games: Sequence[tuple[int, Mapping[str, Any]]],
) -> dict[int, str]:
    occupied = {
        game["game_id"]
        for _ordinal, game in games
        if type(game.get("game_id")) is str
        and _GAME_ID.fullmatch(game["game_id"]) is not None
    }
    result = {}
    for ordinal, game in sorted(games, key=lambda item: item[0]):
        raw_game_id = game.get("game_id")
        if type(raw_game_id) is str and _GAME_ID.fullmatch(raw_game_id):
            result[ordinal] = raw_game_id
            continue
        base = f"BLOCKED-GAME-{ordinal:04d}"
        candidate = base
        collision = 1
        while candidate in occupied:
            candidate = f"{base}-{collision}"
            collision += 1
        occupied.add(candidate)
        result[ordinal] = candidate
    return result


def _stable_sort_key(value: Any) -> tuple[str, str]:
    return (type(value).__name__, str(value))


def _game_id(value: Any) -> str:
    if type(value) is not str or _GAME_ID.fullmatch(value) is None:
        raise IdentityError("game_id is not a safe path component")
    return value


def _find_v1_payload(root, game_date, game_id):
    if root is None:
        return None, None
    candidates = (
        root / game_date / f"{game_id}.json",
        root / f"{game_id}.json",
    )
    existing = [candidate for candidate in candidates if candidate.exists()]
    if len(existing) > 1:
        raise LiveSourceError(f"multiple V1 inputs exist for game_id: {game_id}")
    if not existing:
        return None, None
    path = existing[0]
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise LiveSourceError("V1 input cannot be resolved") from error
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise LiveSourceError("V1 input escapes V1 root")
    try:
        payload = json.loads(
            resolved.read_bytes(),
            parse_constant=_reject_v1_constant,
            object_pairs_hook=_v1_mapping_without_duplicates,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise LiveSourceError("V1 input is invalid JSON") from error
    if not isinstance(payload, dict):
        raise LiveSourceError("V1 input must be an object")
    if payload.get("game_id") != game_id:
        raise IdentityError("V1 game identity mismatch")
    return payload, resolved


def _reject_v1_constant(value):
    raise LiveSourceError(f"non-finite V1 JSON number is not allowed: {value}")


def _v1_mapping_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LiveSourceError(f"duplicate V1 JSON key: {key}")
        result[key] = value
    return result


def _shadow_status(
    *,
    mode,
    input_prospective_eligible,
    epoch,
    shadow_store,
    output_root,
    output_store,
    game_date,
    game,
    game_id,
    v1_payload,
    v1_artifact,
    v1_path,
    projection_artifact,
    manifest_generated_at,
):
    if mode == "replay":
        return {
            "eligible": False,
            "enrolled": False,
            "reason": "retrospective_replay",
        }
    if not input_prospective_eligible:
        return {
            "eligible": False,
            "enrolled": False,
            "reason": "input_not_prospective_eligible",
        }
    if epoch is None:
        return {
            "eligible": False,
            "enrolled": False,
            "reason": "shadow_start_unavailable",
        }
    if v1_payload is None:
        return {
            "eligible": False,
            "enrolled": False,
            "reason": "v1_unavailable",
        }

    stored_at = manifest_generated_at.isoformat()
    shadow_artifact = {
        "schema_version": "v2-shadow-artifact.v1",
        "game_id": game_id,
        "scheduled_first_pitch": game["scheduled_first_pitch"],
        "generated_at": stored_at,
        "artifact_store": {
            "revision": epoch["artifact_store_revision"],
            "stored_at": stored_at,
        },
        "threshold_snapshot_hash": threshold_snapshot_hash(
            projection_artifact["market_evaluation"]["threshold_snapshot"]
        ),
        "fitted_artifact_revision": epoch["fitted_artifact_revision"],
        "parameter_hash": epoch["parameter_hash"],
        "config_hash": epoch["config_hash"],
        "feature_schema_hash": epoch["feature_schema_hash"],
        "implementation_commit": epoch["implementation_commit"],
        "status": "final",
        "final_lineup": True,
        "projection_artifact_hash": _hash_json(projection_artifact),
        "projection_artifact_id": f"{game_date}/{game_id}.json",
    }
    shadow_artifact["artifact_hash"] = shadow_artifact_hash(shadow_artifact)
    shadow_name = f"{game_id}.shadow.json"
    shadow_path = _artifact_path(output_root, game_date, shadow_name)
    _write_immutable(output_store, game_date, shadow_name, shadow_artifact)
    shadow_store.verify()
    _enroll_idempotently(
        v1_artifact,
        shadow_artifact,
        epoch,
        shadow_store.fd,
    )
    shadow_store.verify()
    return {
        "eligible": True,
        "enrolled": True,
        "reason": "enrolled",
        "v1_artifact_path": str(v1_path),
        "v2_artifact_path": str(shadow_path),
        "artifact_hash": shadow_artifact["artifact_hash"],
    }


def _prepare_v1_shadow_artifact(mode, epoch, game, game_id, v1_payload):
    if mode != "prospective" or epoch is None or v1_payload is None:
        return None
    if v1_payload.get("schema_version") == "v1-shadow-input.v1":
        artifact = capture_v1_artifact(v1_payload, epoch)
    else:
        artifact = v1_payload
    if artifact.get("game_id") != game_id:
        raise IdentityError("V1 game identity mismatch")
    if artifact.get("scheduled_first_pitch") != game.get(
        "scheduled_first_pitch"
    ):
        raise IdentityError("V1 scheduled first pitch mismatch")
    return artifact


def _validate_v1_game_identity(v1_payload, game, game_id):
    if v1_payload is None:
        return
    if v1_payload.get("schema_version") not in {
        "v1-shadow-input.v1",
        "v1-shadow-artifact.v1",
    }:
        raise LiveSourceError("V1 payload schema version is unsupported")
    if v1_payload.get("game_id") != game_id:
        raise IdentityError("V1 game identity mismatch")
    if v1_payload.get("scheduled_first_pitch") != game.get(
        "scheduled_first_pitch"
    ):
        raise IdentityError("V1 scheduled first pitch mismatch")
    categorical = v1_payload.get("categorical", v1_payload)
    if not isinstance(categorical, Mapping):
        raise IdentityError("V1 categorical selections must be an object")
    selections = []
    for key in ("side", "first_five", "handicap_side"):
        if key in categorical:
            selections.append(categorical[key])
    for key in ("run_line", "handicap"):
        value = categorical.get(key)
        if isinstance(value, Mapping):
            selections.append(value.get("team_id", value.get("selection")))
    allowed = {
        "home",
        "away",
        str(game.get("home_team_id", "")).casefold(),
        str(game.get("away_team_id", "")).casefold(),
    }
    for selection in selections:
        if type(selection) is not str:
            raise IdentityError("V1 team selection is invalid")
        cleaned = selection.strip()
        for suffix in ("5이닝 승", "승", " win"):
            if cleaned.casefold().endswith(suffix.casefold()):
                cleaned = cleaned[: -len(suffix)].strip()
        if cleaned.casefold() not in allowed:
            raise IdentityError("V1 team identity mismatch")


def _enroll_idempotently(v1, v2, epoch, shadow_root_fd):
    return enroll_shadow_game(
        v1,
        v2,
        epoch,
        "enrollment.jsonl",
        idempotent=True,
        root_fd=shadow_root_fd,
    )


def _slate_shadow_status(mode, epoch, rows):
    if mode == "replay":
        return {
            "eligible": False,
            "enrolled": False,
            "reason": "retrospective_replay",
        }
    if epoch is None:
        return {
            "eligible": False,
            "enrolled": False,
            "reason": "shadow_start_unavailable",
        }
    eligible = any(row["eligible"] for row in rows)
    enrolled = any(row["enrolled"] for row in rows)
    reasons = sorted({row["reason"] for row in rows})
    return {
        "eligible": eligible,
        "enrolled": enrolled,
        "reason": "enrolled"
        if enrolled
        else (reasons[0] if len(reasons) == 1 else "no_eligible_games"),
    }


def _reject_lexical_root_symlink(value, label):
    try:
        path = Path(value).absolute()
        if path.is_symlink():
            raise ValueError(f"{label} itself must not be a symlink")
    except (OSError, RuntimeError, TypeError) as error:
        raise ValueError(f"{label} cannot be inspected") from error


def _root(value, label, create=False, reject_symlink=False):
    try:
        path = Path(value).absolute()
        if create:
            path.mkdir(parents=True, exist_ok=True)
        lexical = os.lstat(path)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        raise ValueError(f"{label} cannot be resolved") from error
    if reject_symlink and stat.S_ISLNK(lexical.st_mode):
        raise ValueError(f"{label} itself must not be a symlink")
    if not stat.S_ISDIR(lexical.st_mode):
        raise ValueError(f"{label} must be a directory")
    return path


def _planned_root(value, label):
    try:
        return Path(value).resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        raise ValueError(f"{label} cannot be resolved") from error


def _validate_separate_roots(roots):
    for index, (left_label, left) in enumerate(roots):
        for right_label, right in roots[index + 1 :]:
            if left.is_relative_to(right) or right.is_relative_to(left):
                raise ValueError(
                    f"{left_label} and {right_label} must be separate"
                )


def _artifact_path(root: Path, game_date: str, filename: str) -> Path:
    if "/" in game_date or "\\" in game_date or game_date in {".", ".."}:
        raise IdentityError("game date is not a safe path component")
    if "/" in filename or "\\" in filename or filename in {".", ".."}:
        raise IdentityError("artifact name is not a safe path component")
    return root / game_date / filename


def _write_immutable(
    root: Path | _PinnedRoot,
    directory: str,
    filename: str,
    value: Any,
):
    encoded = _canonical_bytes(value)
    owned_root = None
    if isinstance(root, _PinnedRoot):
        if root.fd < 0:
            raise OSError(f"{root.label} descriptor is closed")
        root_store = root
        root_path = root.path
        target_path = _artifact_path(root_path, directory, filename)
    else:
        root_path = Path(root)
        target_path = _artifact_path(root_path, directory, filename)
        root_store = _PinnedRoot(root_path, "artifact root")
        owned_root = root_store
    root_fd = root_store.fd
    directory_fd = None
    temporary_fd = None
    temporary_name = None
    temporary_identity = None
    try:
        root_store.verify()
        try:
            os.mkdir(directory, mode=0o755, dir_fd=root_fd)
        except FileExistsError:
            pass
        directory_fd = os.open(
            directory,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_fd,
        )
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
        )
        for _attempt in range(32):
            temporary_name = f".{filename}.{secrets.token_hex(16)}.tmp"
            try:
                temporary_fd = os.open(
                    temporary_name, flags, 0o600, dir_fd=directory_fd
                )
                break
            except FileExistsError:
                continue
        if temporary_fd is None:
            raise FileExistsError("cannot allocate private artifact temp file")
        temporary_stat = os.fstat(temporary_fd)
        temporary_identity = (temporary_stat.st_dev, temporary_stat.st_ino)
        view = memoryview(encoded)
        while view:
            written = os.write(temporary_fd, view)
            if written <= 0:
                raise OSError("short immutable artifact write")
            view = view[written:]
        os.fchmod(temporary_fd, 0o644)
        os.fsync(temporary_fd)
        try:
            os.link(
                temporary_name,
                filename,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            existing_fd = os.open(
                filename,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory_fd,
            )
            try:
                opened = os.fstat(existing_fd)
                existing = _read_fd(existing_fd)
                named = os.stat(
                    filename,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
            finally:
                os.close(existing_fd)
            if (
                not stat.S_ISREG(opened.st_mode)
                or (named.st_dev, named.st_ino)
                != (opened.st_dev, opened.st_ino)
            ):
                raise OSError("existing immutable artifact was replaced")
            if existing != encoded:
                raise FileExistsError(
                    f"artifact already contains different content: {target_path}"
                )
            root_store.verify()
            return target_path
        published_fd = os.open(
            filename,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
        try:
            published = os.fstat(published_fd)
            named = os.stat(
                filename,
                dir_fd=directory_fd,
                follow_symlinks=False,
            )
        finally:
            os.close(published_fd)
        if (
            (published.st_dev, published.st_ino) != temporary_identity
            or (named.st_dev, named.st_ino) != temporary_identity
        ):
            raise OSError(
                "published artifact does not match trusted temp inode"
            )
        os.fsync(directory_fd)
        trusted = os.fstat(temporary_fd)
        named = os.stat(
            filename,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
        if (
            not stat.S_ISREG(named.st_mode)
            or (named.st_dev, named.st_ino)
            != (trusted.st_dev, trusted.st_ino)
        ):
            raise OSError(
                "published artifact was replaced during directory fsync"
            )
        root_store.verify()
        return target_path
    finally:
        cleanup_errors = []
        if temporary_fd is not None:
            try:
                os.close(temporary_fd)
            except Exception as error:
                cleanup_errors.append(error)
        retained_owned_temp = False
        if (
            directory_fd is not None
            and temporary_name is not None
            and temporary_identity is not None
        ):
            try:
                retained = os.stat(
                    temporary_name,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
                retained_owned_temp = (
                    retained.st_dev,
                    retained.st_ino,
                ) == temporary_identity
            except FileNotFoundError:
                pass
            except Exception as error:
                cleanup_errors.append(error)
        if retained_owned_temp:
            try:
                os.unlink(temporary_name, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
            except Exception as error:
                cleanup_errors.append(error)
            else:
                try:
                    os.fsync(directory_fd)
                except Exception as error:
                    cleanup_errors.append(error)
        if directory_fd is not None:
            try:
                os.close(directory_fd)
            except Exception as error:
                cleanup_errors.append(error)
        if owned_root is not None:
            try:
                owned_root.close()
            except Exception as error:
                cleanup_errors.append(error)
        if cleanup_errors:
            if len(cleanup_errors) == 1:
                raise cleanup_errors[0]
            raise ExceptionGroup(
                "immutable artifact cleanup failures", cleanup_errors
            )


def _read_fd(file_descriptor: int) -> bytes:
    chunks = []
    while True:
        chunk = os.read(file_descriptor, 1024 * 1024)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _qualified_hash(value: str) -> str:
    return value if value.startswith("sha256:") else "sha256:" + value


def _hash_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _hash_json(value: Any) -> str:
    return _hash_bytes(_canonical_bytes(value))


def _canonical_bytes(value: Any) -> bytes:
    try:
        return (
            json.dumps(
                _jsonable(value),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("artifact is not canonically serializable") from error


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError("JSON object keys must be strings")
            result[key] = _jsonable(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("JSON numbers must be finite")
    if value is None or type(value) in {str, int, float, bool}:
        return value
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


__all__ = ["project_live_slate"]
