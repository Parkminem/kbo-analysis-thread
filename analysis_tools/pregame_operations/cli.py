"""Operational JSON CLI for confirmed-lineup pregame runs."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
from typing import Any

from analysis_tools.model_v2.live_pipeline import threshold_snapshot_hash
from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.pregame_operations.compiler import CompileInputs
from analysis_tools.pregame_operations.runner import (
    OperationOptions,
    OperationResult,
    finalize_operation,
    operation_status,
    prepare_operation,
    resume_operation,
)
from analysis_tools.pregame_operations.v1_slate import (
    V1_ARTIFACT_STORE_REVISION,
    build_v1_captures,
    materialize_v1_captures,
    validate_v1_slate,
)
from analysis_tools.pregame_operations.visual import build_visual_manifest
from analysis_tools.pregame_pipeline.lineups import normalize_lineup_document
from analysis_tools.pregame_pipeline.orchestrator import KST
from analysis_tools.pregame_pipeline.prepared_cache import (
    canonical_json_bytes,
    read_strict_json,
)
from analysis_tools.pregame_pipeline.publisher import (
    validate_v2_count_contract,
    validate_precomputed_v2_authority,
)
from analysis_tools.pregame_pipeline.v1_adapter import validate_v1_binding


_CONTEXT_SCHEMA = "pregame-operation-cli-context.v1"
_INPUT_SCHEMA = "pregame-operation-inputs.v1"
_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
_INPUT_REQUIRED_FIELDS = frozenset(
    {
        "schema_version",
        "game_date",
        "reliable_player_ids",
        "starter_profiles",
        "baseball_evidence",
        "market_thresholds",
        "game_context",
        "approved_exclusions",
    }
)
_INPUT_OPTIONAL_FIELDS = frozenset(
    {
        "candidate_roster",
        "visual_manifest",
        "raw_visual_profiles",
        "visual_cache_responses",
    }
)
_V1_FREEZE_METADATA_FIELDS = frozenset(
    {"schema_version", "source_commit", "sha256", "byte_length"}
)
_CONTEXT_RECORD = re.compile(
    r"^(?P<generation>[0-9]{20})-"
    r"(?P<stage>prepare|final|complete)\.json$"
)
_CONTEXT_STAGE_RANK = {"prepare": 0, "final": 1, "complete": 2}


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


class _LocalVisualProvider:
    def __init__(self, profiles):
        self._profiles = deepcopy(profiles)

    def fetch_many(self, player_ids, *, timeout_seconds):
        timeout = float(timeout_seconds)
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Visual timeout must be finite and nonnegative")
        return {
            player_id: deepcopy(self._profiles[player_id])
            for player_id in player_ids
            if player_id in self._profiles
        }

    def fetch_one(self, player_id, *, timeout_seconds):
        return self.fetch_many(
            (player_id,),
            timeout_seconds=timeout_seconds,
        ).get(player_id)


class _DescriptorOperationFactory:
    """Build runner options exclusively from local, hash-bound inputs."""

    def __init__(self, *, clock=None, monotonic_clock=None):
        self.clock = clock or (lambda: datetime.now(KST))
        self.monotonic_clock = monotonic_clock or time.perf_counter

    def build(self, context, *, phase, v1_capture_root=None):
        if phase not in {"prepare", "final"}:
            raise ValueError("operation phase must be prepare or final")
        root = Path(context["repository_root"])
        game_date = _game_date(context["game_date"])
        expected_path = Path(context["expected_lineups"]["path"])
        confirmed_row = context.get("confirmed_lineups")
        confirmed_path = (
            Path(confirmed_row["path"]) if confirmed_row is not None else None
        )
        if phase == "final" and confirmed_path is None:
            raise ValueError("confirmed lineup context is unavailable")
        lineup_row = (
            context["expected_lineups"]
            if phase == "prepare"
            else context["confirmed_lineups"]
        )
        lineup_path = expected_path if phase == "prepare" else confirmed_path
        lineup_payload = _read_bound_json(
            root, lineup_row, label=f"{phase} lineup"
        )
        slate = normalize_lineup_document(
            lineup_payload,
            game_date=game_date,
            phase="EXPECTED" if phase == "prepare" else "FINAL",
        )
        descriptor = _validate_input_descriptor(
            _read_bound_json(
                root, context["inputs"], label="operation inputs"
            ),
            game_date=game_date,
        )
        candidate_player_game_ids = _candidate_player_game_ids(
            descriptor.get("candidate_roster"),
            game_date=game_date,
            known_game_ids={
                game.game_id for game in slate.games
            },
        )
        profiles = _descriptor_profiles(descriptor)
        manifest = descriptor.get("visual_manifest")
        if manifest is None:
            if not profiles:
                raise ValueError(
                    "operation inputs require Visual manifest or raw profiles"
                )
            player_game_ids = _player_game_ids(slate)
            for player_id, game_ids in candidate_player_game_ids:
                player_game_ids[player_id] = tuple(
                    sorted(
                        set(player_game_ids.get(player_id, ()))
                        | set(game_ids)
                    )
                )
            manifest = build_visual_manifest(
                profiles,
                player_game_ids=player_game_ids,
                game_first_pitches=_game_first_pitches(slate),
                approved_exclusions=_visual_exclusions(
                    descriptor["approved_exclusions"]
                ),
            )
        compile_inputs = CompileInputs(
            repository_root=root,
            game_date=game_date,
            slate=slate,
            reliable_player_ids=_string_tuple(
                descriptor["reliable_player_ids"],
                label="reliable_player_ids",
            ),
            visual_manifest=deepcopy(manifest),
            starter_profiles=deepcopy(
                _mapping(
                    descriptor["starter_profiles"], "starter_profiles"
                )
            ),
            baseball_evidence=deepcopy(
                _mapping(
                    descriptor["baseball_evidence"], "baseball_evidence"
                )
            ),
            market_thresholds=deepcopy(
                _mapping(
                    descriptor["market_thresholds"], "market_thresholds"
                )
            ),
            game_context=deepcopy(
                _mapping(descriptor["game_context"], "game_context")
            ),
            approved_exclusions=tuple(
                deepcopy(
                    _mapping(row, "approved_exclusions entry")
                )
                for row in _list(
                    descriptor["approved_exclusions"],
                    "approved_exclusions",
                )
            ),
        )
        return OperationOptions(
            repository_root=root,
            game_date=game_date,
            expected_lineups=expected_path,
            confirmed_lineups=confirmed_path,
            v1_capture_root=(
                Path(v1_capture_root)
                if v1_capture_root is not None
                else None
            ),
            visual_provider=_LocalVisualProvider(profiles),
            compile_inputs=compile_inputs,
            candidate_player_game_ids=candidate_player_game_ids,
            clock=self.clock,
            monotonic_clock=self.monotonic_clock,
        )


def main(argv=None, *, factory=None, clock=None) -> int:
    clock = clock or (lambda: datetime.now(KST))
    try:
        pending_context = None
        args = _parser().parse_args(argv)
        root = _repository_root(args.repo)
        game_date = _game_date(args.date)
        factory = factory or _DescriptorOperationFactory(clock=clock)

        if args.command in {"prepare", "final"}:
            inputs = (
                Path(args.inputs)
                if args.inputs
                else root
                / "cache"
                / "pregame"
                / game_date.isoformat()
                / "operation-inputs.json"
            )
            previous = _load_optional_context(
                root, game_date, verify_records=False
            )
            context = _build_context(
                root,
                game_date,
                expected_lineups=Path(args.expected_lineups),
                confirmed_lineups=(
                    Path(args.lineups) if args.command == "final" else None
                ),
                inputs_path=inputs,
                previous=previous,
            )
            v1_root = (
                _context_v1_root(context)
                if args.command == "final"
                else None
            )
            options = factory.build(
                context,
                phase=args.command,
                v1_capture_root=v1_root,
            )
            result = (
                prepare_operation(options)
                if args.command == "prepare"
                else finalize_operation(options)
            )
            pending_context = context
        elif args.command == "status":
            context = _load_optional_context(root, game_date)
            if context is None:
                result = OperationResult(
                    status="not_started",
                    state=None,
                    metrics={
                        "budget": {
                            "absolute_seconds": 600.0,
                            "remaining_seconds": 600.0,
                        }
                    },
                )
            else:
                v1_root = _context_v1_root(context)
                phase = (
                    "final"
                    if context.get("confirmed_lineups") is not None
                    else "prepare"
                )
                options = factory.build(
                    context, phase=phase, v1_capture_root=v1_root
                )
                result = operation_status(options)
        else:
            context = _load_context(root, game_date)
            if context.get("confirmed_lineups") is None:
                raise ValueError(
                    "resume requires persisted confirmed lineup context"
                )
            v1_root = _context_v1_root(context)
            candidate_context = None
            if args.v1_slate:
                status_options = factory.build(context, phase="final")
                current = operation_status(status_options)
                if current.status not in {"awaiting_v1", "complete"}:
                    raise ValueError(
                        "V1 resume requires a verified finalized analysis"
                    )
                candidate_root = _materialize_resume_v1(
                    root,
                    game_date,
                    Path(args.v1_slate),
                    current,
                    clock=clock,
                )
                if v1_root is not None:
                    if _directory_hash(v1_root) != _directory_hash(
                        candidate_root
                    ):
                        raise ValueError(
                            "resume V1 slate differs from authoritative context"
                        )
                else:
                    v1_root = candidate_root
                    candidate_context = _context_with_v1(
                        root, context, v1_root
                    )
            options = factory.build(
                context, phase="final", v1_capture_root=v1_root
            )
            result = resume_operation(options)
            if candidate_context is not None and result.status == "complete":
                pending_context = candidate_context

        payload = _result_payload(result)
        if pending_context is not None:
            _write_context(root, game_date, pending_context)
        _emit(payload)
        return _exit_code(payload["status"])
    except (OSError, TypeError, ValueError) as error:
        _emit({"status": "invalid_contract", "error": str(error)})
        sys.stderr.write(f"pregame_day: {error}\n")
        return 2


def _parser():
    parser = _ArgumentParser(prog="pregame_day")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    final = commands.add_parser("final")
    status = commands.add_parser("status")
    resume = commands.add_parser("resume")
    for command in (prepare, final, status, resume):
        command.add_argument("--date", required=True)
        command.add_argument("--repo")
    for command in (prepare, final):
        command.add_argument("--expected-lineups", required=True)
        command.add_argument("--inputs")
    final.add_argument("--lineups", required=True)
    resume.add_argument("--v1-slate")
    return parser


def _repository_root(value):
    root = Path(value) if value else Path.cwd()
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("repository root must be a directory")
    return root


def _game_date(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("date must be a canonical ISO date")
    return parsed


def _approved_v1_freeze_hash(repository_root):
    root = Path(repository_root).resolve(strict=True)
    versions = root / "analysis-model" / "versions"
    metadata_path = versions / "v1-frozen.json"
    snapshot_path = versions / "v1-frozen.md"
    _metadata_target, metadata_bytes = _secure_file_bytes(
        root, metadata_path, label="V1 freeze metadata"
    )
    _snapshot_target, snapshot_bytes = _secure_file_bytes(
        root, snapshot_path, label="V1 freeze snapshot"
    )
    metadata = _strict_json_object_bytes(
        metadata_bytes, label="V1 freeze metadata"
    )
    if set(metadata) != _V1_FREEZE_METADATA_FIELDS:
        raise ValueError("V1 freeze metadata schema is invalid")
    if (
        metadata.get("schema_version") != "1.0"
        or re.fullmatch(r"[0-9a-f]{40}", str(metadata.get("source_commit")))
        is None
        or re.fullmatch(r"[0-9a-f]{64}", str(metadata.get("sha256")))
        is None
        or isinstance(metadata.get("byte_length"), bool)
        or not isinstance(metadata.get("byte_length"), int)
        or metadata["byte_length"] < 0
    ):
        raise ValueError("V1 freeze metadata is invalid")
    if (
        len(snapshot_bytes) != metadata["byte_length"]
        or hashlib.sha256(snapshot_bytes).hexdigest() != metadata["sha256"]
    ):
        raise ValueError("V1 freeze snapshot does not match metadata")
    _before_v1_freeze_final_check()
    _metadata_target, current_metadata = _secure_file_bytes(
        root, metadata_path, label="V1 freeze metadata"
    )
    _snapshot_target, current_snapshot = _secure_file_bytes(
        root, snapshot_path, label="V1 freeze snapshot"
    )
    if current_metadata != metadata_bytes or current_snapshot != snapshot_bytes:
        raise ValueError("V1 freeze changed during validation")
    return "sha256:" + metadata["sha256"]


def _before_v1_freeze_final_check():
    """Test seam before the V1 freeze pair is re-read."""


def _strict_json_object_bytes(raw, *, label):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key in {label}: {key}")
            result[key] = value
        return result

    try:
        payload = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                ValueError(f"{label} must contain finite JSON")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} is invalid JSON") from error
    if not isinstance(payload, dict):
        raise ValueError(f"{label} root must be an object")
    _validate_finite_json(payload, label)
    return payload


def _context_path(root, game_date):
    return (
        Path(root)
        / "cache"
        / "pregame"
        / game_date.isoformat()
        / "operation-context"
    )


def _persist_context(
    root,
    game_date,
    *,
    expected_lineups,
    confirmed_lineups,
    inputs_path,
):
    payload = _build_context(
        root,
        game_date,
        expected_lineups=expected_lineups,
        confirmed_lineups=confirmed_lineups,
        inputs_path=inputs_path,
    )
    _write_context(root, game_date, payload)
    return payload


def _build_context(
    root,
    game_date,
    *,
    expected_lineups,
    confirmed_lineups,
    inputs_path,
    previous=None,
):
    root = Path(root).resolve(strict=True)
    body = {
        "schema_version": _CONTEXT_SCHEMA,
        "game_date": game_date.isoformat(),
        "repository_root": str(root),
        "expected_lineups": _file_record(
            root, expected_lineups, "expected_lineups"
        ),
        "confirmed_lineups": (
            _file_record(root, confirmed_lineups, "confirmed_lineups")
            if confirmed_lineups is not None
            else None
        ),
        "inputs": _file_record(root, inputs_path, "inputs"),
        "v1_capture_root": None,
    }
    if (
        previous is not None
        and confirmed_lineups is not None
        and _bound_context_inputs(previous) == _bound_context_inputs(body)
    ):
        if previous.get("v1_capture_root") is not None:
            _verify_directory_record(
                root, previous["v1_capture_root"]
            )
        body["v1_capture_root"] = deepcopy(
            previous.get("v1_capture_root")
        )
    payload = {**body, "context_hash": canonical_json_hash(body)}
    return payload


def _write_context(root, game_date, payload):
    directory = _context_path(root, game_date)
    _publish_context_record(
        root,
        directory,
        canonical_json_bytes(payload),
        label="operation context",
    )


def _before_context_replace(parent_fd, target, expected_identity):
    """Test seam immediately before descriptor-relative publication."""


def _before_context_temp_commit(
    parent_fd, temporary_name, target, expected_identity
):
    """Test seam before the pinned temporary inode is committed."""


def _context_stage(payload):
    if payload.get("v1_capture_root") is not None:
        return "complete"
    if payload.get("confirmed_lineups") is not None:
        return "final"
    return "prepare"


def _publish_context_record(root, path, data, *, label):
    target, relative = _repository_path(root, path, label=label)
    if not relative.parts:
        raise ValueError(f"{label} must name a directory")
    payload = _strict_json_object_bytes(data, label=label)
    stage = _context_stage(payload)
    root_fd = os.open(
        Path(root).resolve(strict=True),
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    parent_fd = root_fd
    opened = []
    temporary_name = None
    temporary_fd = -1
    temporary_identity = None
    try:
        for part in relative.parts:
            try:
                entry = os.stat(
                    part, dir_fd=parent_fd, follow_symlinks=False
                )
            except FileNotFoundError:
                os.mkdir(part, 0o755, dir_fd=parent_fd)
                entry = os.stat(
                    part, dir_fd=parent_fd, follow_symlinks=False
                )
            if not stat.S_ISDIR(entry.st_mode):
                if stat.S_ISLNK(entry.st_mode):
                    raise ValueError(f"{label} contains a symlink")
                raise ValueError(f"{label} parent must be a directory")
            next_fd = os.open(
                part,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent_fd,
            )
            opened.append(next_fd)
            parent_fd = next_fd
        parent_stat = os.fstat(parent_fd)
        parent_identity = (parent_stat.st_dev, parent_stat.st_ino)
        _verify_context_parent(parent_fd, target, parent_identity)
        records = _read_context_records(
            parent_fd, verify_records=False
        )
        if any(raw == data for _generation, _stage, _payload, raw in records):
            return
        generation = max(
            (row[0] for row in records), default=0
        ) + 1
        temporary_name = f".context.{secrets.token_hex(16)}.tmp"
        temporary_fd = os.open(
            temporary_name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent_fd,
        )
        view = memoryview(data)
        while view:
            written = os.write(temporary_fd, view)
            view = view[written:]
        os.fsync(temporary_fd)
        written_stat = os.fstat(temporary_fd)
        temporary_identity = (
            written_stat.st_dev, written_stat.st_ino
        )
        while True:
            leaf = f"{generation:020d}-{stage}.json"
            record_path = target / leaf
            _before_context_temp_commit(
                parent_fd,
                temporary_name,
                record_path,
                temporary_identity,
            )
            current_temp = os.stat(
                temporary_name,
                dir_fd=parent_fd,
                follow_symlinks=False,
            )
            if (
                not stat.S_ISREG(current_temp.st_mode)
                or (current_temp.st_dev, current_temp.st_ino)
                != temporary_identity
            ):
                raise ValueError(
                    f"{label} temporary entry changed"
                )
            _before_context_replace(
                parent_fd, record_path, parent_identity
            )
            _verify_context_parent(parent_fd, target, parent_identity)
            try:
                os.link(
                    temporary_name,
                    leaf,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileExistsError:
                existing = _read_pinned_entry(
                    parent_fd,
                    leaf,
                    label=f"{label} record",
                )
                if existing == data:
                    break
                generation += 1
                continue
            published = os.stat(
                leaf, dir_fd=parent_fd, follow_symlinks=False
            )
            if (
                not stat.S_ISREG(published.st_mode)
                or (published.st_dev, published.st_ino)
                != temporary_identity
            ):
                raise ValueError(
                    f"{label} changed during publication"
                )
            os.fsync(parent_fd)
            _verify_context_parent(
                parent_fd, target, parent_identity
            )
            break
    except OSError as error:
        if error.errno in {
            getattr(os, "ELOOP", 62),
            getattr(os, "ENOTDIR", 20),
        }:
            raise ValueError(f"{label} contains a symlink") from error
        raise
    finally:
        if temporary_fd >= 0:
            os.close(temporary_fd)
        if temporary_name is not None:
            try:
                named = os.stat(
                    temporary_name,
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                named = None
            if (
                named is not None
                and temporary_identity is not None
                and (named.st_dev, named.st_ino)
                == temporary_identity
            ):
                os.unlink(temporary_name, dir_fd=parent_fd)
        for descriptor in reversed(opened):
            os.close(descriptor)
        os.close(root_fd)


def _verify_context_parent(parent_fd, parent, expected_identity):
    opened = os.fstat(parent_fd)
    try:
        lexical = os.stat(parent, follow_symlinks=False)
    except FileNotFoundError as error:
        raise ValueError(
            "operation context parent directory changed"
        ) from error
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(lexical.st_mode)
        or (opened.st_dev, opened.st_ino) != expected_identity
        or (lexical.st_dev, lexical.st_ino) != expected_identity
    ):
        raise ValueError("operation context parent directory changed")


def _read_context_records(parent_fd, *, verify_records):
    records = []
    errors = []
    for name in sorted(os.listdir(parent_fd)):
        match = _CONTEXT_RECORD.fullmatch(name)
        if match is None:
            if name.startswith(".context.") and name.endswith(".tmp"):
                continue
            raise ValueError(
                "operation context directory contains an unexpected entry"
            )
        raw = _read_pinned_entry(
            parent_fd, name, label="operation context record"
        )
        try:
            payload = _strict_json_object_bytes(
                raw, label="operation CLI context"
            )
            _validate_context_payload(
                payload, verify_records=verify_records
            )
            if _context_stage(payload) != match.group("stage"):
                raise ValueError(
                    "operation context stage mismatch"
                )
        except ValueError as error:
            errors.append(error)
            continue
        records.append(
            (
                int(match.group("generation")),
                match.group("stage"),
                payload,
                raw,
            )
        )
    if not records and errors:
        raise errors[0]
    return records


def _bound_context_inputs(context):
    return {
        key: (
            context[key].get("sha256")
            if isinstance(context.get(key), Mapping)
            else None
        )
        for key in ("expected_lineups", "confirmed_lineups", "inputs")
    }


def _persist_v1_context(root, game_date, context, v1_root):
    payload = _context_with_v1(root, context, v1_root)
    _write_context(root, game_date, payload)
    return payload


def _context_with_v1(root, context, v1_root):
    body = {
        key: deepcopy(value)
        for key, value in context.items()
        if key != "context_hash"
    }
    body["v1_capture_root"] = _directory_record(
        root, v1_root, "V1 capture root"
    )
    return {**body, "context_hash": canonical_json_hash(body)}


def _load_optional_context(root, game_date, *, verify_records=True):
    path = _context_path(root, game_date)
    legacy = path.with_name("operation-context.json")
    if (
        not path.exists()
        and not path.is_symlink()
        and not legacy.exists()
        and not legacy.is_symlink()
    ):
        return None
    return _load_context(root, game_date, verify_records=verify_records)


def _load_context(root, game_date, *, verify_records=True):
    root = Path(root).resolve(strict=True)
    path = _context_path(root, game_date)
    legacy = path.with_name("operation-context.json")
    if legacy.exists() or legacy.is_symlink():
        legacy_payload = _read_secure_json(
            root, legacy, label="operation CLI context"
        )
        _validate_context_payload(
            legacy_payload,
            root=root,
            game_date=game_date,
            verify_records=verify_records,
        )
        if path.exists() or path.is_symlink():
            records = _load_context_records(
                root, path, verify_records=verify_records
            )
            if not records:
                payload = legacy_payload
            else:
                _validate_context_lineage(legacy_payload, records)
                payload = _select_context_record(records)
        else:
            payload = legacy_payload
    else:
        records = _load_context_records(
            root, path, verify_records=verify_records
        )
        if not records:
            raise ValueError("operation context has no valid records")
        payload = _select_context_record(records)
    _validate_context_payload(
        payload,
        root=root,
        game_date=game_date,
        verify_records=verify_records,
    )
    return payload


def _load_context_records(root, path, *, verify_records):
    directory = _secure_directory(
        root, path, label="operation context directory"
    )
    descriptor = os.open(
        directory,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        return _read_context_records(
            descriptor, verify_records=verify_records
        )
    finally:
        os.close(descriptor)


def _select_context_record(records):
    return max(
        records,
        key=lambda row: (
            row[0], _CONTEXT_STAGE_RANK[row[1]]
        ),
    )[2]


def _validate_context_lineage(legacy, records):
    ordered = [legacy] + [
        row[2]
        for row in sorted(
            records,
            key=lambda row: (
                row[0], _CONTEXT_STAGE_RANK[row[1]]
            ),
        )
    ]
    for previous, current in zip(ordered, ordered[1:]):
        if not _context_is_compatible_descendant(previous, current):
            raise ValueError("operation context fork is incompatible")


def _context_is_compatible_descendant(previous, current):
    if (
        previous.get("schema_version") != current.get("schema_version")
        or previous.get("game_date") != current.get("game_date")
        or previous.get("repository_root") != current.get("repository_root")
    ):
        return False
    for label in ("expected_lineups", "inputs"):
        if previous.get(label) != current.get(label):
            return False
    for label in ("confirmed_lineups", "v1_capture_root"):
        previous_record = previous.get(label)
        if previous_record is not None and current.get(label) != previous_record:
            return False
    return True


def _validate_context_payload(
    payload,
    *,
    root=None,
    game_date=None,
    verify_records=False,
):
    _validate_finite_json(payload, "operation CLI context")
    expected_fields = {
        "schema_version",
        "game_date",
        "repository_root",
        "expected_lineups",
        "confirmed_lineups",
        "inputs",
        "v1_capture_root",
        "context_hash",
    }
    if set(payload) != expected_fields:
        raise ValueError("operation CLI context fields are invalid")
    if root is None:
        root = Path(payload.get("repository_root", ""))
    else:
        root = Path(root)
    if game_date is None:
        try:
            game_date = date.fromisoformat(
                str(payload.get("game_date"))
            )
        except ValueError as error:
            raise ValueError(
                "operation CLI context identity mismatch"
            ) from error
    if (
        payload["schema_version"] != _CONTEXT_SCHEMA
        or payload["game_date"] != game_date.isoformat()
        or Path(payload["repository_root"]) != root
    ):
        raise ValueError("operation CLI context identity mismatch")
    body = {key: value for key, value in payload.items() if key != "context_hash"}
    if payload["context_hash"] != canonical_json_hash(body):
        raise ValueError("operation CLI context hash mismatch")
    if verify_records:
        for label in ("expected_lineups", "inputs"):
            _verify_file_record(root, payload[label], label)
        if payload["confirmed_lineups"] is not None:
            _verify_file_record(
                root, payload["confirmed_lineups"], "confirmed_lineups"
            )
        if payload["v1_capture_root"] is not None:
            _verify_directory_record(root, payload["v1_capture_root"])
    return None


def _file_record(root, path, label):
    target, raw = _secure_file_bytes(root, path, label=label)
    return {
        "path": str(target),
        "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
    }


def _verify_file_record(root, record, label):
    if not isinstance(record, Mapping) or set(record) != {"path", "sha256"}:
        raise ValueError(f"{label} context record is invalid")
    _path, raw = _secure_file_bytes(
        root, record["path"], label=label
    )
    if (
        "sha256:" + hashlib.sha256(raw).hexdigest()
        != record["sha256"]
    ):
        raise ValueError(f"context file hash mismatch: {label}")


def _directory_record(repository_root, path, label):
    root = _secure_directory(repository_root, path, label=label)
    return {"path": str(root), "sha256": _directory_hash(root)}


def _verify_directory_record(repository_root, record):
    if not isinstance(record, Mapping) or set(record) != {"path", "sha256"}:
        raise ValueError("V1 context record is invalid")
    root = _secure_directory(
        repository_root,
        record["path"],
        label="V1 capture root",
    )
    if _directory_hash(root) != record["sha256"]:
        raise ValueError("V1 capture root hash mismatch")


def _context_v1_root(context):
    row = context.get("v1_capture_root")
    return Path(row["path"]) if row is not None else None


def _file_hash(path):
    return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _directory_hash(root):
    root = Path(root).resolve(strict=True)
    rows = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("V1 capture root contains a symlink")
        if path.is_file():
            rows.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "sha256": _file_hash(path),
                }
            )
        elif not path.is_dir():
            raise ValueError("V1 capture root contains an unsupported entry")
    return canonical_json_hash(rows)


def _validate_input_descriptor(payload, *, game_date):
    _validate_finite_json(payload, "operation inputs")
    fields = set(payload)
    missing = _INPUT_REQUIRED_FIELDS - fields
    extra = fields - _INPUT_REQUIRED_FIELDS - _INPUT_OPTIONAL_FIELDS
    if missing:
        raise ValueError(
            "missing operation input fields: " + ", ".join(sorted(missing))
        )
    if extra:
        raise ValueError(
            "unexpected operation input fields: " + ", ".join(sorted(extra))
        )
    if payload["schema_version"] != _INPUT_SCHEMA:
        raise ValueError("operation input schema is unsupported")
    if payload["game_date"] != game_date.isoformat():
        raise ValueError("operation input game date mismatch")
    return payload


def _candidate_player_game_ids(
    roster,
    *,
    game_date,
    known_game_ids,
):
    if roster is None:
        return ()
    if not isinstance(roster, Mapping) or set(roster) != {
        "schema_version",
        "game_date",
        "players",
        "roster_hash",
    }:
        raise ValueError("candidate roster fields are invalid")
    body = {
        key: roster[key]
        for key in ("schema_version", "game_date", "players")
    }
    if roster["schema_version"] != "pregame-candidate-roster.v1":
        raise ValueError("candidate roster schema is unsupported")
    if roster["game_date"] != game_date.isoformat():
        raise ValueError("candidate roster game date mismatch")
    if roster["roster_hash"] != canonical_json_hash(body):
        raise ValueError("candidate roster hash mismatch")
    players = roster["players"]
    if not isinstance(players, list):
        raise ValueError("candidate roster players must be a list")
    normalized = []
    for row in players:
        if not isinstance(row, Mapping) or set(row) != {
            "player_id",
            "game_ids",
        }:
            raise ValueError("candidate roster player fields are invalid")
        player_id = row["player_id"]
        game_ids = row["game_ids"]
        if not isinstance(player_id, str) or not player_id:
            raise ValueError("candidate roster player ID is invalid")
        if (
            not isinstance(game_ids, list)
            or not game_ids
            or any(
                not isinstance(game_id, str)
                or not game_id
                or game_id not in known_game_ids
                for game_id in game_ids
            )
            or game_ids != sorted(set(game_ids))
        ):
            raise ValueError("candidate roster game IDs are invalid")
        normalized.append((player_id, tuple(game_ids)))
    if normalized != sorted(set(normalized)):
        raise ValueError("candidate roster players must be canonical")
    return tuple(normalized)


def _read_bound_json(root, record, *, label):
    if not isinstance(record, Mapping) or set(record) != {"path", "sha256"}:
        raise ValueError(f"{label} context record is invalid")
    _path, raw = _secure_file_bytes(
        root, record["path"], label=label
    )
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError(f"{label} exceeds size limit")
    if "sha256:" + hashlib.sha256(raw).hexdigest() != record["sha256"]:
        raise ValueError(f"context file hash mismatch: {label}")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key in {label}: {key}")
            result[key] = value
        return result

    def finite_float(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError(f"{label} must contain finite JSON")
        return parsed

    def reject_constant(_value):
        raise ValueError(f"{label} must contain finite JSON")

    try:
        payload = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_float=finite_float,
            parse_constant=reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} is invalid JSON") from error
    if not isinstance(payload, dict):
        raise ValueError(f"{label} root must be an object")
    return payload


def _repository_path(root, value, *, label):
    root = Path(root).resolve(strict=True)
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = Path(os.path.abspath(os.fspath(candidate)))
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        cursor = candidate
        while cursor != cursor.parent:
            if cursor.resolve(strict=False) == root:
                break
            if cursor.is_symlink():
                raise ValueError(f"{label} contains a symlink")
            cursor = cursor.parent
        resolved_candidate = candidate.resolve(strict=False)
        try:
            relative = resolved_candidate.relative_to(root)
        except ValueError as error:
            raise ValueError(
                f"{label} must stay inside repository root"
            ) from error
        candidate = root / relative
    if not relative.parts:
        return root, relative
    if any(part in {"", ".", ".."} for part in relative.parts):
        raise ValueError(f"{label} path is not canonical")
    return candidate, relative


def _secure_file_bytes(root, value, *, label):
    target, relative = _repository_path(root, value, label=label)
    root_fd = os.open(
        Path(root).resolve(strict=True),
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    parent_fd = root_fd
    opened = []
    file_fd = -1
    try:
        for part in relative.parts[:-1]:
            entry = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISLNK(entry.st_mode):
                raise ValueError(f"{label} contains a symlink")
            next_fd = os.open(
                part,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent_fd,
            )
            opened.append(next_fd)
            parent_fd = next_fd
        if not relative.parts:
            raise ValueError(f"{label} must be a file")
        leaf = relative.parts[-1]
        entry = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        if stat.S_ISLNK(entry.st_mode):
            raise ValueError(f"{label} contains a symlink")
        file_fd = os.open(
            leaf,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_fd,
        )
        before = os.fstat(file_fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"{label} must be a regular file")
        chunks = []
        total = 0
        while True:
            chunk = os.read(file_fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > 16 * 1024 * 1024:
                raise ValueError(f"{label} exceeds size limit")
            chunks.append(chunk)
        after = os.fstat(file_fd)
        current = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        expected = (before.st_dev, before.st_ino)
        if (
            expected != (after.st_dev, after.st_ino)
            or expected != (current.st_dev, current.st_ino)
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
        ):
            raise ValueError(f"{label} changed while being read")
        return target, b"".join(chunks)
    except OSError as error:
        if error.errno in {
            getattr(os, "ELOOP", 62),
            getattr(os, "ENOTDIR", 20),
        }:
            raise ValueError(f"{label} contains a symlink") from error
        raise
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        for descriptor in reversed(opened):
            os.close(descriptor)
        os.close(root_fd)


def _secure_directory(root, value, *, label):
    target, relative = _repository_path(root, value, label=label)
    root_fd = os.open(
        Path(root).resolve(strict=True),
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    descriptor = root_fd
    opened = []
    try:
        for part in relative.parts:
            entry = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
            if stat.S_ISLNK(entry.st_mode):
                raise ValueError(f"{label} contains a symlink")
            next_fd = os.open(
                part,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=descriptor,
            )
            opened.append(next_fd)
            descriptor = next_fd
        opened_stat = os.fstat(descriptor)
        lexical_stat = os.stat(target, follow_symlinks=False)
        if (
            not stat.S_ISDIR(opened_stat.st_mode)
            or (opened_stat.st_dev, opened_stat.st_ino)
            != (lexical_stat.st_dev, lexical_stat.st_ino)
        ):
            raise ValueError(f"{label} directory identity mismatch")
        return target
    except OSError as error:
        if error.errno in {
            getattr(os, "ELOOP", 62),
            getattr(os, "ENOTDIR", 20),
        }:
            raise ValueError(f"{label} contains a symlink") from error
        raise
    finally:
        for opened_fd in reversed(opened):
            os.close(opened_fd)
        os.close(root_fd)


def _read_secure_json(root, path, *, label):
    _path, raw = _secure_file_bytes(root, path, label=label)
    temporary = Path(path)

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key in {label}: {key}")
            result[key] = value
        return result

    try:
        payload = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                ValueError(f"{label} must contain finite JSON")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} is invalid JSON: {temporary}") from error
    if not isinstance(payload, dict):
        raise ValueError(f"{label} root must be an object")
    _validate_finite_json(payload, label)
    return payload


def _descriptor_profiles(descriptor):
    merged = {}
    for field in ("raw_visual_profiles", "visual_cache_responses"):
        rows = descriptor.get(field, {})
        if rows is None:
            continue
        for player_id, raw in _mapping(rows, field).items():
            if not isinstance(player_id, str) or not player_id:
                raise ValueError(f"{field} player ID is invalid")
            row = _mapping(raw, f"{field}.{player_id}")
            profile = row.get("profile", row)
            profile = _mapping(profile, f"{field}.{player_id}.profile")
            if player_id in merged and merged[player_id] != profile:
                raise ValueError(
                    f"conflicting local Visual profiles: {player_id}"
                )
            merged[player_id] = deepcopy(profile)
    manifest = descriptor.get("visual_manifest")
    if manifest is not None:
        players = _mapping(
            _mapping(manifest, "visual_manifest").get("players"),
            "visual_manifest.players",
        )
        for player_id, row in players.items():
            source = {
                key: deepcopy(value)
                for key, value in _mapping(
                    row, f"visual_manifest.players.{player_id}"
                ).items()
                if key not in {"status", "content_hash", "game_ids"}
            }
            if player_id in merged and merged[player_id] != source:
                raise ValueError(
                    f"Visual manifest/profile mismatch: {player_id}"
                )
            merged.setdefault(player_id, source)
    return merged


def _player_game_ids(slate):
    rows = {}
    for game in slate.games:
        for team in (game.away, game.home):
            for player in team.players:
                rows.setdefault(player.player_id, set()).add(game.game_id)
    return {
        player_id: tuple(sorted(game_ids))
        for player_id, game_ids in rows.items()
    }


def _game_first_pitches(slate):
    values = {}
    for game in slate.games:
        if game.scheduled_first_pitch is None:
            raise ValueError("scheduled first pitch is required")
        values[game.game_id] = game.scheduled_first_pitch.isoformat()
    return values


def _visual_exclusions(exclusions):
    rows = {}
    for raw in exclusions:
        row = _mapping(raw, "approved exclusion")
        player_id = row.get("player_id")
        game_id = row.get("game_id")
        if not isinstance(player_id, str) or not isinstance(game_id, str):
            raise ValueError("approved exclusion identity is invalid")
        values = rows.setdefault(player_id, set())
        values.add(game_id)
    return [
        {
            "player_id": player_id,
            "reason": "approved_frozen_sample_exclusion",
            "game_ids": sorted(game_ids),
        }
        for player_id, game_ids in sorted(rows.items())
    ]


def _materialize_resume_v1(
    root,
    game_date,
    v1_slate_path,
    current,
    *,
    clock,
):
    if current.staging_root is None or not current.run_id:
        raise ValueError("verified analysis staging root is unavailable")
    repository_root = Path(root).resolve(strict=True)
    staging_value, _relative = _repository_path(
        repository_root,
        current.staging_root,
        label="analysis staging root",
    )
    expected_staging = (
        repository_root
        / "cache"
        / "pregame"
        / game_date.isoformat()
        / "staging"
        / current.run_id
    )
    if staging_value != expected_staging:
        raise ValueError("analysis staging root identity mismatch")
    staging = _secure_directory(
        repository_root,
        staging_value,
        label="analysis staging root",
    )
    authority = validate_precomputed_v2_authority(
        repository_root=repository_root,
        staging_root=staging,
        game_date=game_date,
        run_id=current.run_id,
        fitted_path=repository_root / "data/fitted/v2-initial.json",
        config_path=repository_root / "config/model_v2.yaml",
    )
    payload = _read_secure_json(
        repository_root,
        v1_slate_path,
        label="one-shot V1 slate",
    )
    v1_freeze_hash = _approved_v1_freeze_hash(repository_root)
    v1_slate_hash = canonical_json_hash(payload)
    binding = _v1_binding_from_staging(
        repository_root,
        game_date,
        staging,
        authority.analysis_packet,
        authority.slate,
        v1_freeze_hash=v1_freeze_hash,
        authority=authority,
    )
    validate_v1_slate(payload, binding)
    stored_at = clock()
    if not isinstance(stored_at, datetime) or stored_at.utcoffset() is None:
        raise ValueError("CLI clock must return an aware datetime")
    stored_at = stored_at.astimezone(KST)
    identity_hash = canonical_json_hash(
        {
            "v1_slate_hash": v1_slate_hash,
            "binding": binding,
        }
    ).removeprefix("sha256:")
    output = (
        repository_root
        / "cache"
        / "pregame"
        / game_date.isoformat()
        / "v1-captures"
        / identity_hash
    )
    if output.exists() or output.is_symlink():
        _verify_existing_v1_root(
            repository_root, output, payload, binding
        )
        return output
    return materialize_v1_captures(
        payload,
        binding,
        output,
        stored_at=stored_at.isoformat(),
    )


def _v1_binding_from_staging(
    repository_root,
    game_date,
    staging,
    packet,
    v2_slate,
    *,
    v1_freeze_hash,
    authority=None,
):
    if (
        packet.get("schema_version") != "pregame-analysis-packet.v1"
        or packet.get("game_date") != game_date.isoformat()
    ):
        raise ValueError("analysis packet identity mismatch")
    frozen_hash = _hash_value(
        packet.get("frozen_input_hash"), "frozen input hash"
    )
    frozen_bundle_hash = (
        authority.frozen_input_hash
        if authority is not None
        else _verified_frozen_input_hash(staging)
    )
    if frozen_hash != frozen_bundle_hash:
        raise ValueError("analysis packet frozen input hash mismatch")
    snapshot = (
        authority.final_snapshot
        if authority is not None
        else _read_secure_json(
            repository_root,
            staging / "v2-input/final-snapshot.json",
            label="final snapshot",
        )
    )
    packet_games = packet.get("confirmed_lineups")
    if not isinstance(packet_games, Mapping) or not packet_games:
        raise ValueError("analysis packet game identity is unavailable")
    snapshot_rows = snapshot.get("games")
    if not isinstance(snapshot_rows, list) or not snapshot_rows:
        raise ValueError("final snapshot games are unavailable")
    identities = {}
    for row in snapshot_rows:
        row = _mapping(row, "final snapshot game")
        game_id = _text(row.get("game_id"), "final snapshot game ID")
        if game_id in identities:
            raise ValueError("duplicate final snapshot game ID")
        identities[game_id] = {
            "game_id": game_id,
            "away_team_id": _text(
                row.get("away_team_id"), "away team ID"
            ),
            "home_team_id": _text(
                row.get("home_team_id"), "home team ID"
            ),
            "scheduled_first_pitch": _aware_timestamp(
                row.get("scheduled_first_pitch"),
                "scheduled first pitch",
            ),
            "frozen_input_hash": frozen_hash,
        }
    if set(identities) != set(packet_games):
        raise ValueError("final snapshot and analysis packet game sets differ")
    if authority is None:
        unsigned_slate = {
            key: value for key, value in v2_slate.items() if key != "slate_hash"
        }
        if v2_slate.get("slate_hash") != canonical_json_hash(unsigned_slate):
            raise ValueError("V2 slate hash mismatch")
    if (
        v2_slate.get("schema_version") != "v2-live-slate.v1"
        or v2_slate.get("game_date") != game_date.isoformat()
    ):
        raise ValueError("V2 slate identity mismatch")
    v2_games = v2_slate.get("games")
    if not isinstance(v2_games, Mapping) or set(v2_games) != set(identities):
        raise ValueError("V2 slate game set mismatch")
    validate_v2_count_contract(v2_slate, game_ids=identities)
    date_root = staging / "v2-output" / game_date.isoformat()
    for game_id in sorted(identities):
        v2_row = _mapping(v2_games[game_id], f"V2 slate game {game_id}")
        expected_path = date_root / f"{game_id}.json"
        declared_path, _relative = _repository_path(
            repository_root,
            _text(v2_row.get("artifact_path"), "V2 artifact path"),
            label="V2 artifact path",
        )
        if declared_path != expected_path:
            raise ValueError("V2 artifact path mismatch")
        artifact = (
            authority.artifacts[game_id]
            if authority is not None
            else _read_secure_json(
                repository_root,
                expected_path,
                label=f"V2 artifact {game_id}",
            )
        )
        unsigned = {
            key: value for key, value in artifact.items() if key != "artifact_hash"
        }
        artifact_hash = (
            artifact.get("artifact_hash")
            if authority is not None
            else canonical_json_hash(unsigned)
        )
        if (
            artifact.get("schema_version") != "v2-live-game.v1"
            or artifact.get("game_id") != game_id
            or artifact.get("status") != "projected"
            or artifact.get("artifact_hash") != artifact_hash
            or v2_row.get("artifact_hash") != artifact_hash
        ):
            raise ValueError("V2 artifact integrity mismatch")
        market = _mapping(
            artifact.get("market_evaluation"),
            f"V2 artifact {game_id} market evaluation",
        )
        if "threshold_snapshot" not in market:
            raise ValueError("V2 threshold snapshot is unavailable")
        identities[game_id].update(
            {
                "v1_freeze_hash": _hash_value(
                    v1_freeze_hash, "V1 freeze hash"
                ),
                "threshold_snapshot_hash": threshold_snapshot_hash(
                    market["threshold_snapshot"]
                ),
                "artifact_store_revision": V1_ARTIFACT_STORE_REVISION,
            }
        )
    if authority is None and (
        _verified_frozen_input_hash(staging) != frozen_bundle_hash
    ):
        raise ValueError("frozen bundle changed during V1 binding")
    for game_id, v2_row in (
        () if authority is not None else sorted(v2_games.items())
    ):
        expected_path = (
            staging
            / "v2-output"
            / game_date.isoformat()
            / f"{game_id}.json"
        )
        current = (
            authority.artifacts[game_id]
            if authority is not None
            else _read_secure_json(
                repository_root,
                expected_path,
                label=f"V2 artifact {game_id}",
            )
        )
        current_hash = canonical_json_hash(
            {
                key: value
                for key, value in current.items()
                if key != "artifact_hash"
            }
        )
        if (
            current.get("artifact_hash") != current_hash
            or v2_row.get("artifact_hash") != current_hash
        ):
            raise ValueError("V2 artifacts changed during V1 binding")
    return identities


def _verified_frozen_input_hash(staging):
    bundle = Path(staging) / "v2-input"
    bundle_fd = os.open(
        bundle,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        opened = os.fstat(bundle_fd)
        bundle_identity = (opened.st_dev, opened.st_ino)
        marker_bytes = _read_pinned_entry(
            bundle_fd, "SHA256SUMS", label="frozen bundle checksum marker"
        )
        declared = {}
        try:
            lines = marker_bytes.decode("ascii").splitlines()
        except UnicodeError as error:
            raise ValueError(
                "frozen bundle checksum marker is invalid"
            ) from error
        for line in lines:
            parts = line.split("  ", 1)
            if len(parts) != 2:
                raise ValueError(
                    "frozen bundle checksum marker is invalid"
                )
            digest, name = parts
            if (
                re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json", name
                )
                is None
                or name in declared
            ):
                raise ValueError(
                    "frozen bundle checksum marker is invalid"
                )
            declared[name] = digest
        names = set(os.listdir(bundle_fd))
        if names != {*declared, "SHA256SUMS"}:
            raise ValueError(
                "frozen bundle checksum marker does not match bundle"
            )
        actual = {
            name: hashlib.sha256(
                _read_pinned_entry(
                    bundle_fd, name, label="frozen bundle entry"
                )
            ).hexdigest()
            for name in sorted(declared)
        }
        if declared != actual:
            raise ValueError(
                "frozen bundle checksum marker does not match bundle"
            )
        _before_frozen_bundle_final_check(bundle_fd, bundle_identity)
        _verify_named_directory_identity(
            bundle, bundle_identity, "frozen bundle changed during validation"
        )
        pairs = sorted(
            (name, "sha256:" + digest)
            for name, digest in actual.items()
            if name != "manifest.json"
        )
        return "sha256:" + hashlib.sha256(
            canonical_json_bytes(pairs)
        ).hexdigest()
    finally:
        os.close(bundle_fd)


def _verify_existing_v1_root(repository_root, root, slate, binding):
    root = _secure_directory(
        repository_root, root, label="existing V1 capture root"
    )
    root_fd = os.open(
        root,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        opened = os.fstat(root_fd)
        root_identity = (opened.st_dev, opened.st_ino)
        names = tuple(sorted(os.listdir(root_fd)))
        if any(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json", name)
            is None
            for name in names
        ):
            raise ValueError(
                "existing V1 capture root contains extra entries"
            )
        if {name.removesuffix(".json") for name in names} != set(binding):
            raise ValueError("existing V1 capture set mismatch")
        stored_values = set()
        loaded = {}
        raw_by_game = {}
        for name in names:
            game_id = name.removesuffix(".json")
            raw = _read_pinned_entry(
                root_fd, name, label="existing V1 capture"
            )
            payload = _strict_json_object_bytes(
                raw, label="existing V1 capture"
            )
            loaded[game_id] = payload
            raw_by_game[game_id] = raw
            if not isinstance(payload.get("artifact_store"), Mapping):
                raise ValueError("existing V1 capture content mismatch")
            stored_values.add(payload["artifact_store"]["stored_at"])
        if len(stored_values) != 1:
            raise ValueError("existing V1 capture stored_at values differ")
        expected = {
            row["game_id"]: row
            for row in build_v1_captures(
                slate,
                binding,
                stored_at=stored_values.pop(),
            )
        }
        for game_id in sorted(binding):
            if raw_by_game[game_id] != canonical_json_bytes(
                expected[game_id]
            ):
                raise ValueError("existing V1 capture content mismatch")
            identity = binding[game_id]
            validate_v1_binding(
                loaded[game_id],
                game_identity=identity,
                frozen_input_hash=identity["frozen_input_hash"],
            )
        _before_existing_capture_final_check(root_fd, root_identity)
        _verify_named_directory_identity(
            root, root_identity, "existing V1 capture root changed"
        )
    finally:
        os.close(root_fd)


def _before_frozen_bundle_final_check(bundle_fd, expected_identity):
    """Test seam before the frozen bundle pathname identity check."""


def _before_existing_capture_final_check(root_fd, expected_identity):
    """Test seam before the existing capture pathname identity check."""


def _verify_named_directory_identity(path, expected_identity, message):
    try:
        current = os.stat(path, follow_symlinks=False)
    except FileNotFoundError as error:
        raise ValueError(message) from error
    if (
        not stat.S_ISDIR(current.st_mode)
        or (current.st_dev, current.st_ino) != expected_identity
    ):
        raise ValueError(message)


def _read_pinned_entry(directory_fd, name, *, label):
    try:
        entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError as error:
        raise ValueError(f"{label} is missing") from error
    if not stat.S_ISREG(entry.st_mode):
        if stat.S_ISLNK(entry.st_mode):
            raise ValueError(f"{label} contains a symlink")
        raise ValueError(f"{label} must be a regular file")
    descriptor = os.open(
        name,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=directory_fd,
    )
    try:
        before = os.fstat(descriptor)
        chunks = []
        total = 0
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > 16 * 1024 * 1024:
                raise ValueError(f"{label} exceeds size limit")
            chunks.append(chunk)
        after = os.fstat(descriptor)
        current = os.stat(
            name, dir_fd=directory_fd, follow_symlinks=False
        )
        identity = (before.st_dev, before.st_ino)
        if (
            identity != (after.st_dev, after.st_ino)
            or identity != (current.st_dev, current.st_ino)
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            raise ValueError(f"{label} changed while being read")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _result_payload(result):
    status = (
        "partial" if result.status == "parity_failure" else result.status
    )
    metrics = deepcopy(result.metrics)
    artifact = _pipeline_artifact(result)
    counts = artifact.get("counts", {})
    parity = artifact.get("parity", metrics.get("parity"))
    v2_counts = artifact.get("v2_counts", metrics.get("v2_counts"))
    targeted = list(metrics.get("targeted_player_ids", ()))
    missing = list(metrics.get("missing_player_ids", ()))
    elapsed = {
        key: float(metrics.get(key, 0.0))
        for key in (
            "user_wait_seconds",
            "external_wait_seconds",
            "operator_wait_seconds",
            "compute_seconds",
        )
    }
    budget = deepcopy(metrics.get("budget", {}))
    budget.setdefault("absolute_seconds", 600.0)
    budget.setdefault(
        "remaining_seconds",
        max(0.0, budget["absolute_seconds"] - elapsed["user_wait_seconds"]),
    )
    return {
        "status": status,
        "run_id": result.run_id,
        "elapsed": elapsed,
        "cache_readiness": {
            "ready": not missing,
            "targeted_player_ids": targeted,
            "missing_player_ids": missing,
        },
        "targeted_player_ids": targeted,
        "games": {
            "completed": int(counts.get("completed", 0)),
            "partial": int(counts.get("partial", 0)),
            "blocked": int(counts.get("blocked", 0)),
        },
        "remaining_stage": _remaining_stage(result),
        "budget": budget,
        "parity": parity or {"status": "not_available"},
        "v2_counts": v2_counts
        or {"projected": 0, "blocked": 0, "market_partial": 0},
        "published_root": (
            str(result.published_root)
            if result.published_root is not None
            else None
        ),
        "staging_root": (
            str(result.staging_root)
            if result.staging_root is not None
            else None
        ),
        "reused_stages": list(result.reused_stages),
    }


def _pipeline_artifact(result):
    roots = [result.published_root, result.staging_root]
    for root in roots:
        if root is None:
            continue
        path = Path(root) / "pipeline-run.json"
        if path.is_file():
            payload = read_strict_json(path, label="pipeline run")
            if (
                payload.get("schema_version") != "pregame-pipeline-run.v1"
                or payload.get("run_id") != result.run_id
            ):
                raise ValueError("pipeline run output identity mismatch")
            return payload
    return {}


def _remaining_stage(result):
    return {
        "not_started": "prepare",
        "prepared": "lineup",
        "awaiting_v1": "v1",
        "complete": None,
        "blocked": result.metrics.get("budget", {}).get(
            "exceeded_stage", "sources"
        ),
        "partial": result.metrics.get("budget", {}).get(
            "exceeded_stage", "analysis"
        ),
    }.get(result.status, "analysis")


def _exit_code(status):
    return {
        "complete": 0,
        "prepared": 0,
        "not_started": 0,
        "awaiting_v1": 3,
        "partial": 4,
        "blocked": 5,
    }.get(status, 2)


def _emit(payload):
    _validate_finite_json(payload, "CLI output")
    sys.stdout.write(canonical_json_bytes(payload).decode("utf-8"))


def _mapping(value, label):
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    return value


def _list(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list")
    return value


def _string_tuple(value, *, label):
    rows = _list(value, label)
    if (
        any(not isinstance(row, str) or not row for row in rows)
        or len(rows) != len(set(rows))
    ):
        raise ValueError(f"{label} must contain unique non-empty strings")
    return tuple(rows)


def _text(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _hash_value(value, label):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ValueError(f"{label} must be a SHA-256 value")
    return value


def _aware_timestamp(value, label):
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as error:
        raise ValueError(f"{label} must be an aware timestamp") from error
    if parsed.utcoffset() is None:
        raise ValueError(f"{label} must be an aware timestamp")
    return parsed.isoformat()


def _validate_finite_json(value, label):
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError(f"{label} keys must be strings")
        for item in value.values():
            _validate_finite_json(item, label)
    elif isinstance(value, list):
        for item in value:
            _validate_finite_json(item, label)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{label} must contain finite JSON")
    elif value is not None and not isinstance(value, (str, int, float, bool)):
        raise ValueError(f"{label} must contain JSON values")


__all__ = ["main"]
