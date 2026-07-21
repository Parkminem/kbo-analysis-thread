"""Deterministic orchestration for one final live V2 slate."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any

from .comparison import compare_v1_v2
from .config import load_config
from .identities import IdentityError
from .live_input import LiveInputError, compile_live_game
from .live_priors import LivePriorError, load_live_priors
from .live_sources import LiveSourceError, load_live_source_manifest
from .market import MarketThresholdError, run_projection
from .v1_shadow import (
    ShadowValidationError,
    canonical_json_hash as shadow_artifact_hash,
    capture_v1_artifact,
    enroll_shadow_game,
    load_enrollment_ledger,
    load_shadow_start,
)


_GAME_ID = re.compile(
    r"^(?:[A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9._:-]{0,126}[A-Za-z0-9])$"
)
_GAME_ERRORS = (LiveSourceError, LiveInputError, IdentityError, MarketThresholdError)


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
) -> dict[str, Any]:
    """Project every game in a final snapshot while isolating known game errors."""

    if mode not in {"prospective", "replay"}:
        raise ValueError("mode must be prospective or replay")

    config = load_config(Path(config_path))
    priors = load_live_priors(fitted_path, config)
    fitted_payload = _load_fitted_payload(fitted_path)
    bundle = load_live_source_manifest(manifest_path, repository_root)
    _verify_fitted_contract(priors, bundle.manifest.fitted_contract)
    games = _discover_games(bundle)

    planned_output = _planned_root(output_root, "output root")
    planned_reports = _planned_root(report_root, "report root")
    if planned_output.is_relative_to(
        planned_reports
    ) or planned_reports.is_relative_to(planned_output):
        raise ValueError("output root and report root must be separate")
    output = _root(planned_output, "output root", create=True)
    reports = _root(planned_reports, "report root", create=True)
    if output.is_relative_to(reports) or reports.is_relative_to(output):
        raise ValueError("output root and report root must be separate")

    fitted_bytes = Path(fitted_path).read_bytes()
    config_bytes = Path(config_path).read_bytes()
    manifest_bytes = Path(manifest_path).read_bytes()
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
    shadow_root = None
    resolved_v1_root = (
        _root(v1_root, "V1 root") if v1_root is not None else None
    )
    if mode == "prospective" and shadow_start_path is not None:
        shadow_epoch = load_shadow_start(shadow_start_path)
        shadow_root = _root(Path(shadow_start_path).parent, "shadow root")
        _verify_shadow_epoch(shadow_epoch, global_provenance)

    rows: list[dict[str, Any]] = []
    shadow_rows: list[dict[str, Any]] = []
    projected = 0
    blocked = 0
    market_partial = 0
    game_date = bundle.manifest.game_date.isoformat()
    for game in games:
        raw_game_id = game.get("game_id")
        try:
            game_id = _game_id(raw_game_id)
            artifact_path = _artifact_path(output, game_date, f"{game_id}.json")
            compiled = compile_live_game(game, bundle, priors, config, mode)
            v1_payload, v1_path = _find_v1_payload(
                resolved_v1_root, game_date, game_id
            )
            _validate_v1_game_identity(v1_payload, game, game_id)
            v1_artifact = _prepare_v1_shadow_artifact(
                mode, shadow_epoch, game, game_id, v1_payload
            )
            pregame = {
                "game_id": game_id,
                "model_version": priors.model_version,
                "feature_schema_hash": priors.feature_schema_hash,
                "config": config.simulation.model_dump(mode="python"),
                "baseball_input": _jsonable(compiled.baseball_input),
            }
            projection = run_projection(
                pregame,
                fitted_model=fitted_payload,
                thresholds=compiled.thresholds,
                priority_policy=config.market.side_priority.model_dump(
                    mode="python"
                ),
                priority_context=getattr(compiled, "priority_context", None),
            )
            projection_payload = projection.to_dict()
            comparison = compare_v1_v2(v1_payload, projection_payload)
            market = dict(projection_payload["market_evaluation"])
            market["provenance"] = _jsonable(projection.provenance)
            market["threshold_snapshot"] = _jsonable(compiled.thresholds)
            market_status = str(market["status"])
            baseball_hash = _hash_json(projection_payload["baseball_projection"])
            draw_hash = _qualified_hash(projection.draw_hash)
            artifact = {
                "schema_version": "v2-live-game.v1",
                "game_id": game_id,
                "game_date": game_date,
                "mode": mode,
                "status": "projected",
                "market_status": market_status,
                "provenance": {
                    **global_provenance,
                    "source_hashes": list(compiled.source_hashes),
                    "source_timestamps": _jsonable(compiled.source_timestamps),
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
                "quality": _jsonable(compiled.quality),
                "response_detail": _jsonable(compiled.response_detail),
            }
            _write_immutable(output, game_date, f"{game_id}.json", artifact)

            shadow_status = _shadow_status(
                mode=mode,
                epoch=shadow_epoch,
                shadow_root=shadow_root,
                output_root=output,
                game_date=game_date,
                game=game,
                game_id=game_id,
                v1_payload=v1_payload,
                v1_artifact=v1_artifact,
                v1_path=v1_path,
                projection_artifact=artifact,
                projection_artifact_path=artifact_path,
                manifest_generated_at=bundle.manifest.generated_at,
            )
            shadow_rows.append(shadow_status)
            projected += 1
            if market_status != "available":
                market_partial += 1
            rows.append(
                {
                    "game_id": game_id,
                    "status": "projected",
                    "market_status": market_status,
                    "artifact_path": str(artifact_path),
                    "baseball_hash": baseball_hash,
                    "draw_hash": draw_hash,
                    "shadow": shadow_status,
                }
            )
        except _GAME_ERRORS as error:
            blocked += 1
            blocked_row = {
                "game_id": raw_game_id,
                "status": "blocked",
                "market_status": "not_evaluated",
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
            if type(raw_game_id) is str and _GAME_ID.fullmatch(raw_game_id):
                blocked_artifact = {
                    "schema_version": "v2-live-game.v1",
                    "game_id": raw_game_id,
                    "game_date": game_date,
                    "mode": mode,
                    "status": "blocked",
                    "market_status": "not_evaluated",
                    "provenance": global_provenance,
                    "error": blocked_row["error"],
                }
                blocked_path = _artifact_path(
                    output, game_date, f"{raw_game_id}.json"
                )
                _write_immutable(
                    output, game_date, f"{raw_game_id}.json", blocked_artifact
                )
                blocked_row["artifact_path"] = str(blocked_path)
            rows.append(blocked_row)

    return {
        "schema_version": "v2-live-slate.v1",
        "mode": mode,
        "projected": projected,
        "blocked": blocked,
        "market_partial": market_partial,
        "counts": {
            "projected": projected,
            "blocked": blocked,
            "market_partial": market_partial,
        },
        "games": rows,
        "shadow": _slate_shadow_status(mode, shadow_epoch, shadow_rows),
    }


def _load_fitted_payload(path: str | Path) -> dict[str, Any]:
    try:
        payload = json.loads(Path(path).read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise LivePriorError("cannot load fitted payload") from error
    if not isinstance(payload, dict):
        raise LivePriorError("fitted payload must be an object")
    return payload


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


def _discover_games(bundle) -> list[dict[str, Any]]:
    payload = bundle.payload(bundle.manifest.final_snapshot_source_id)
    raw_games = payload.get("games")
    if not isinstance(raw_games, Sequence) or isinstance(
        raw_games, (str, bytes, bytearray)
    ):
        raise LiveSourceError("final snapshot games must be a sequence")
    games = []
    seen = set()
    for raw in raw_games:
        if not isinstance(raw, Mapping):
            raise LiveSourceError("final snapshot games must contain objects")
        game = _jsonable(raw)
        game_id = game.get("game_id")
        if type(game_id) is str:
            if game_id in seen:
                raise LiveSourceError(f"duplicate final snapshot game_id: {game_id}")
            seen.add(game_id)
        games.append(game)
    return sorted(games, key=lambda item: _stable_sort_key(item.get("game_id")))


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
        payload = json.loads(resolved.read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise LiveSourceError("V1 input is invalid JSON") from error
    if not isinstance(payload, dict):
        raise LiveSourceError("V1 input must be an object")
    if payload.get("game_id") != game_id:
        raise IdentityError("V1 game identity mismatch")
    return payload, resolved


def _shadow_status(
    *,
    mode,
    epoch,
    shadow_root,
    output_root,
    game_date,
    game,
    game_id,
    v1_payload,
    v1_artifact,
    v1_path,
    projection_artifact,
    projection_artifact_path,
    manifest_generated_at,
):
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
        "threshold_snapshot_hash": v1_artifact["threshold_snapshot_hash"],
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
    _write_immutable(output_root, game_date, shadow_name, shadow_artifact)
    ledger = shadow_root / "enrollment.jsonl"
    _enroll_idempotently(v1_artifact, shadow_artifact, epoch, ledger, shadow_root)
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


def _enroll_idempotently(v1, v2, epoch, ledger, shadow_root):
    if ledger.is_symlink():
        raise ShadowValidationError("enrollment ledger must not be a symlink")
    directory_fd = os.open(shadow_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        rows = load_enrollment_ledger(ledger)
        existing = [row for row in rows if row.get("game_id") == v1["game_id"]]
        if existing:
            row = existing[0]
            if len(existing) != 1 or row.get("v1_artifact_hash") != v1.get(
                "artifact_hash"
            ) or row.get("v2_artifact_hash") != v2.get("artifact_hash"):
                raise ShadowValidationError(
                    "existing enrollment does not match immutable artifacts"
                )
            return row
        record = enroll_shadow_game(v1, v2, epoch, ledger)
        ledger_fd = os.open(ledger, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(ledger_fd)
        finally:
            os.close(ledger_fd)
        return record
    finally:
        fcntl.flock(directory_fd, fcntl.LOCK_UN)
        os.close(directory_fd)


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


def _root(value, label, create=False):
    try:
        path = Path(value)
        if create:
            path.mkdir(parents=True, exist_ok=True)
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        raise ValueError(f"{label} cannot be resolved") from error
    if not resolved.is_dir():
        raise ValueError(f"{label} must be a directory")
    return resolved


def _planned_root(value, label):
    try:
        return Path(value).resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        raise ValueError(f"{label} cannot be resolved") from error


def _artifact_path(root: Path, game_date: str, filename: str) -> Path:
    if "/" in game_date or "\\" in game_date or game_date in {".", ".."}:
        raise IdentityError("game date is not a safe path component")
    if "/" in filename or "\\" in filename or filename in {".", ".."}:
        raise IdentityError("artifact name is not a safe path component")
    return root / game_date / filename


def _write_immutable(root: Path, directory: str, filename: str, value: Any):
    encoded = _canonical_bytes(value)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    directory_fd = None
    try:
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
        try:
            target_fd = os.open(filename, flags, 0o644, dir_fd=directory_fd)
        except FileExistsError:
            existing_fd = os.open(
                filename,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory_fd,
            )
            try:
                existing = _read_fd(existing_fd)
            finally:
                os.close(existing_fd)
            if existing != encoded:
                raise FileExistsError(
                    f"artifact already contains different content: {root / directory / filename}"
                )
            return root / directory / filename
        try:
            view = memoryview(encoded)
            while view:
                written = os.write(target_fd, view)
                if written <= 0:
                    raise OSError("short immutable artifact write")
                view = view[written:]
            os.fsync(target_fd)
        except Exception:
            os.close(target_fd)
            target_fd = None
            try:
                os.unlink(filename, dir_fd=directory_fd)
            except OSError:
                pass
            raise
        finally:
            if target_fd is not None:
                os.close(target_fd)
        os.fsync(directory_fd)
        return root / directory / filename
    finally:
        if directory_fd is not None:
            os.close(directory_fd)
        os.close(root_fd)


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
