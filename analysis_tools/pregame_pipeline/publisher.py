"""Immutable publication for confirmed-lineup pregame runs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import dis
import functools
import hashlib
import importlib
import inspect
import json
import marshal
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import types
from typing import Any

from analysis_tools.model_v2.config import load_config_bytes
from analysis_tools.model_v2.live_input import compile_live_game
from analysis_tools.model_v2.live_pipeline import (
    project_live_slate,
    threshold_snapshot_hash,
)
from analysis_tools.model_v2.live_priors import load_live_prior_snapshot
from analysis_tools.model_v2.live_report import render_live_slate_report
from analysis_tools.model_v2.live_sources import load_live_source_manifest_bytes

from .market_authority import validate_market_authority
from .orchestrator import PipelineRun
from .prepared_cache import atomic_replace, canonical_json_bytes, read_strict_json
from .v1_adapter import load_v1_root


_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PUBLICATION_MARKERS = frozenset({"FINALIZED", "SHA256SUMS"})
_BUILD_MARKER = "PUBLICATION-BUILD.json"
_BUILD_SCHEMA_VERSION = "pregame-publication-build.v1"
_MAX_PINNED_BYTES = 16 * 1024 * 1024
_MAX_AUTHORITY_FILES = 64
_MAX_AUTHORITY_BYTES = 128 * 1024 * 1024
KST = timezone(timedelta(hours=9))


@dataclass(frozen=True)
class PublishedRun:
    root: Path
    run_id: str
    checksums: dict[str, str]


@dataclass(frozen=True)
class ValidatedV2Authority:
    pipeline_run: dict[str, Any]
    analysis_packet: dict[str, Any]
    final_snapshot: dict[str, Any]
    slate: dict[str, Any]
    artifacts: dict[str, dict[str, Any]]
    artifact_bytes: dict[str, bytes]
    frozen_input_hash: str


@dataclass(frozen=True)
class _RunIdentity:
    game_date: date
    run_id: str


@dataclass(frozen=True)
class PublishOptions:
    repository_root: Path
    game_date: date
    run_id: str
    v1_root: Path
    fitted_path: Path
    config_path: Path
    clock: Any = lambda: datetime.now(KST)
    precomputed_v2_result_path: Path | None = None
    report_renderer: Any | None = None


class V1InputRequiredError(ValueError):
    """A final publication cannot replace a missing V1 production pick."""

    def __init__(self, analysis_packet: Path, missing_game_ids: tuple[str, ...]):
        super().__init__("validated V1 input is required")
        self.analysis_packet = analysis_packet
        self.missing_game_ids = missing_game_ids


def _checksums_for(root):
    return _tree_checksums(
        root, excluded_root_names={"SHA256SUMS", "FINALIZED"}
    )


def _checksum_bytes(checksums):
    return "".join(
        f"{digest}  {name}\n" for name, digest in sorted(checksums.items())
    ).encode("ascii")


def verify_checksums(root) -> bool:
    root = Path(root)
    try:
        _reject_symlinks(root)
        finalized = root / "FINALIZED"
        sums = root / "SHA256SUMS"
        if not finalized.is_file() or not sums.is_file():
            return False
        _validate_nested_bundle_checksum(root)
        declared = {}
        for line in sums.read_text(encoding="ascii").splitlines():
            digest, name = line.split("  ", 1)
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                return False
            if not name or name in declared or Path(name).is_absolute() or ".." in Path(name).parts:
                return False
            declared[name] = digest
        return declared == _checksums_for(root)
    except (OSError, UnicodeError, ValueError):
        return False


def verify_publication_binding(
    root,
    *,
    run_id,
    game_date,
    expected_build_root=None,
    expected_staging_root=None,
) -> bool:
    """Verify FINALIZED and pipeline identity against one publication build."""

    root = Path(root)
    try:
        _reject_symlinks(root)
        marker = read_strict_json(
            root / "FINALIZED", label="final publication marker"
        )
        pipeline = read_strict_json(
            root / "pipeline-run.json", label="published pipeline run"
        )
        build = read_strict_json(
            root / _BUILD_MARKER, label="publication build marker"
        )
        inputs = build.get("inputs")
        publication = pipeline.get("publication")
        if (
            set(marker)
            != {
                "schema_version",
                "run_id",
                "game_date",
                "published_at",
            }
            or marker.get("schema_version")
            != "pregame-final-marker.v1"
            or marker.get("run_id") != run_id
            or marker.get("game_date") != game_date.isoformat()
            or not isinstance(marker.get("published_at"), str)
            or set(build)
            != {
                "schema_version",
                "build_key",
                "inputs",
                "artifact_checksums",
            }
            or build.get("schema_version") != _BUILD_SCHEMA_VERSION
            or not isinstance(inputs, dict)
            or inputs.get("run_id") != run_id
            or inputs.get("game_date") != game_date.isoformat()
            or build.get("build_key")
            != hashlib.sha256(
                canonical_json_bytes(inputs)
            ).hexdigest()
            or pipeline.get("schema_version")
            != "pregame-pipeline-run.v1"
            or pipeline.get("status") != "complete"
            or pipeline.get("run_id") != run_id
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
            or publication.get("published_at")
            != marker["published_at"]
            or publication.get("immutable_root")
            != f"data/pregame/{game_date.isoformat()}/final"
            or publication.get("frozen_input_hash")
            != inputs.get("frozen_input_hash")
            or publication.get("build_key") != build["build_key"]
            or publication.get("build_input_hash") != _hash_json(inputs)
            or publication.get("source_tree_hash")
            != inputs.get("source_tree_hash")
            or publication.get("v1_capture_hashes")
            != inputs.get("v1_capture_hashes")
            or publication.get("fitted_artifact_hash")
            != inputs.get("fitted_artifact_hash")
            or publication.get("config_hash")
            != inputs.get("config_hash")
            or Path(str(pipeline.get("staging_root"))).resolve()
            != Path(
                root if expected_staging_root is None else expected_staging_root
            ).resolve(strict=True)
        ):
            return False
        published_at = datetime.fromisoformat(marker["published_at"])
        if published_at.utcoffset() is None:
            return False
        declared_artifacts = build.get("artifact_checksums")
        actual_artifacts = _tree_checksums(
            root,
            excluded_root_names={
                _BUILD_MARKER,
                *_PUBLICATION_MARKERS,
            },
        )
        if (
            not isinstance(declared_artifacts, dict)
            or declared_artifacts != actual_artifacts
        ):
            return False
        if expected_build_root is not None:
            expected = read_strict_json(
                Path(expected_build_root) / _BUILD_MARKER,
                label="expected publication build marker",
            )
            if (
                expected.get("schema_version")
                != _BUILD_SCHEMA_VERSION
                or expected.get("build_key") != build["build_key"]
                or expected.get("inputs") != inputs
                or expected.get("artifact_checksums")
                != declared_artifacts
            ):
                return False
        return True
    except (OSError, UnicodeError, ValueError):
        return False


def publish_day(options: PublishOptions) -> PublishedRun:
    """Publish one already-finalized frozen run after binding all V1 inputs."""

    root = _validate_options(options)
    source = (
        root / "cache" / "pregame" / options.game_date.isoformat()
        / "staging" / options.run_id
    )
    _reject_symlinks(source)
    runtime_snapshots = {
        "fitted": _read_pinned_file(options.fitted_path),
        "config": _read_pinned_file(options.config_path),
    }
    run_payload = read_strict_json(source / "pipeline-run.json", label="pipeline run")
    _validate_run_payload(run_payload, options)
    analysis_packet_path = source / "analysis-packet.json"
    packet = read_strict_json(analysis_packet_path, label="analysis packet")
    game_ids = tuple(sorted(_packet_game_ids(packet)))
    if not game_ids:
        raise ValueError("publication requires at least one confirmed game")
    frozen_hash = packet.get("frozen_input_hash")
    if not isinstance(frozen_hash, str):
        raise ValueError("analysis packet frozen input hash is invalid")
    temporary = Path(
        tempfile.mkdtemp(
            prefix=f".publish-{options.run_id}-snapshot.",
            suffix=".tmp",
            dir=source.parent,
        )
    )
    preserve_failed_build = False
    try:
        snapshot_v1_root = temporary / "sources" / "v1"
        _snapshot_v1_inputs(
            options.v1_root, snapshot_v1_root, game_ids
        )
        v1_inputs = load_v1_root(
            snapshot_v1_root,
            game_ids=game_ids,
            frozen_input_hash=frozen_hash,
        )
        if v1_inputs.missing_game_ids:
            raise V1InputRequiredError(
                analysis_packet_path, v1_inputs.missing_game_ids
            )
        _validate_nested_bundle_checksum(source, required=True)
        game_identities = _publication_game_identities(
            source / "v2-input" / "final-snapshot.json",
            expected_game_ids=game_ids,
        )
        v1_inputs = load_v1_root(
            snapshot_v1_root,
            game_ids=game_ids,
            frozen_input_hash=frozen_hash,
            game_identities=game_identities,
        )
        first_pitches = tuple(
            datetime.fromisoformat(
                identity["scheduled_first_pitch"]
            )
            for identity in game_identities
        )
        input_contract = _build_input_contract(
            options=options,
            source=source,
            frozen_input_hash=frozen_hash,
            game_ids=game_ids,
            v1_root=snapshot_v1_root,
            runtime_snapshots=runtime_snapshots,
        )
        build_key = hashlib.sha256(
            canonical_json_bytes(input_contract)
        ).hexdigest()
        build_root = (
            source.parent
            / f"publish-{options.run_id}-{build_key[:20]}"
        )
        if build_root.exists():
            _validate_completed_build(
                build_root,
                build_key=build_key,
                input_contract=input_contract,
                game_ids=game_ids,
            )
            current_contract = _build_input_contract(
                options=options,
                source=source,
                frozen_input_hash=frozen_hash,
                game_ids=game_ids,
                v1_root=snapshot_v1_root,
                runtime_snapshots=runtime_snapshots,
            )
            if current_contract != input_contract:
                raise ValueError(
                    "publication inputs changed before build reuse"
                )
            shutil.rmtree(temporary)
        else:
            preserve_failed_build = True
            build_root = _materialize_publication_build(
                source=source,
                build_root=build_root,
                temporary=temporary,
                options=options,
                packet=packet,
                game_ids=game_ids,
                frozen_input_hash=frozen_hash,
                build_key=build_key,
                input_contract=input_contract,
                first_pitches=first_pitches,
                runtime_snapshots=runtime_snapshots,
                publication_v2_root=(
                    root
                    / "data"
                    / "pregame"
                    / options.game_date.isoformat()
                    / "final"
                    / "derived"
                    / "v2-output"
                ),
            )
    finally:
        if temporary.exists() and not preserve_failed_build:
            shutil.rmtree(temporary)
    completed_payload = read_strict_json(
        build_root / "pipeline-run.json",
        label="completed pipeline run",
    )
    run = _published_pipeline_run(
        build_root, options, completed_payload
    )
    return publish_run(
        run,
        repository_root=root,
        before_commit=lambda: _validate_publication_time(
            options.clock(), first_pitches
        ),
        prepare_commit=lambda temporary_root, destination: (
            _restamp_publication_for_commit(
                temporary_root,
                destination=destination,
                options=options,
                frozen_input_hash=frozen_hash,
                build_key=build_key,
                input_contract=input_contract,
                first_pitches=first_pitches,
            )
        ),
    )


def publish_run(
    run: PipelineRun,
    *,
    repository_root,
    before_commit=None,
    prepare_commit=None,
) -> PublishedRun:
    """Atomically publish a complete staging tree exactly once."""

    if not isinstance(run, PipelineRun):
        raise TypeError("run must be PipelineRun")
    root = _repository_root(repository_root)
    _validate_date(run.game_date)
    _validate_run_id(run.run_id)
    staging = Path(run.staging_root)
    _reject_symlinks(staging)
    _validate_staging_markers(staging)

    date_root = (
        root / "data" / "pregame" / run.game_date.isoformat()
    )
    destination = date_root / "final"
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    _reject_symlinks(parent)
    temporary = parent / f".final.{run.run_id}.tmp"
    if temporary.exists():
        raise FileExistsError(f"staging publication exists: {temporary}")
    preserve_conflict = False
    try:
        shutil.copytree(staging, temporary, symlinks=False)
        if prepare_commit is not None:
            prepare_commit(temporary, destination)
        checksums = _checksums_for(temporary)
        atomic_replace(temporary / "SHA256SUMS", _checksum_bytes(checksums))
        published_at = (run.publication or {}).get("published_at")
        pipeline_path = temporary / "pipeline-run.json"
        if pipeline_path.is_file():
            pipeline_payload = read_strict_json(
                pipeline_path, label="committed pipeline run"
            )
            publication = pipeline_payload.get("publication")
            if isinstance(publication, dict):
                published_at = publication.get("published_at")
        atomic_replace(
            temporary / "FINALIZED",
            canonical_json_bytes(
                {
                    "schema_version": "pregame-final-marker.v1",
                    "run_id": run.run_id,
                    "game_date": run.game_date.isoformat(),
                    "published_at": published_at,
                }
            ),
        )
        _fsync_tree(temporary)
        if destination.exists():
            destination_valid = verify_checksums(destination)
            if prepare_commit is not None:
                destination_valid = (
                    destination_valid
                    and _same_publication_build(
                        temporary, destination, run=run
                    )
                )
            else:
                destination_valid = (
                    destination_valid
                    and _checksums_for(destination) == checksums
                )
            if destination_valid:
                checksums = _checksums_for(destination)
                shutil.rmtree(temporary)
                return PublishedRun(destination, run.run_id, checksums)
            preserve_conflict = True
            raise FileExistsError("immutable FINAL output differs")
        if before_commit is not None:
            before_commit()
        os.rename(temporary, destination)
        _fsync_directory(parent)
        return PublishedRun(destination, run.run_id, checksums)
    except Exception:
        if temporary.exists() and not preserve_conflict:
            shutil.rmtree(temporary)
        raise


def _materialize_publication_build(
    *,
    source,
    build_root,
    temporary,
    options,
    packet,
    game_ids,
    frozen_input_hash,
    build_key,
    input_contract,
    first_pitches,
    runtime_snapshots,
    publication_v2_root,
):
    _build_publication_staging(
        source=source,
        build_root=temporary,
        options=options,
        packet=packet,
        game_ids=game_ids,
        runtime_snapshots=runtime_snapshots,
        publication_v2_root=publication_v2_root,
    )
    current_contract = _build_input_contract(
        options=options,
        source=source,
        frozen_input_hash=frozen_input_hash,
        game_ids=game_ids,
        v1_root=temporary / "sources" / "v1",
        runtime_snapshots=runtime_snapshots,
    )
    if current_contract != input_contract:
        raise ValueError("publication inputs changed during V2 build")
    published_at = options.clock()
    _validate_publication_time(published_at, first_pitches)
    _write_completed_pipeline_run(
        temporary,
        options=options,
        frozen_input_hash=frozen_input_hash,
        build_key=build_key,
        input_contract=input_contract,
        published_at=published_at,
        staging_root=build_root,
    )
    artifact_checksums = _tree_checksums(
        temporary, excluded_root_names={_BUILD_MARKER}
    )
    atomic_replace(
        temporary / _BUILD_MARKER,
        canonical_json_bytes(
            {
                "schema_version": _BUILD_SCHEMA_VERSION,
                "build_key": build_key,
                "inputs": input_contract,
                "artifact_checksums": artifact_checksums,
            }
        ),
    )
    _fsync_tree(temporary)
    if build_root.exists():
        _validate_completed_build(
            build_root,
            build_key=build_key,
            input_contract=input_contract,
            game_ids=game_ids,
        )
        shutil.rmtree(temporary)
        return build_root
    os.rename(temporary, build_root)
    _fsync_directory(build_root.parent)
    return build_root


def _build_publication_staging(
    *,
    source,
    build_root,
    options,
    packet,
    game_ids,
    runtime_snapshots,
    publication_v2_root,
):
    v2_input_snapshots = _copy_v2_input(
        source / "v2-input", build_root / "v2-input"
    )
    _copy_tree(source / "analysis-packet.json", build_root / "derived" / "analysis-packet.json")
    _copy_tree(source / "analysis-packet.md", build_root / "derived" / "analysis-packet.md")
    _copy_tree(source / "pipeline-run.json", build_root / "pipeline-run.json")
    atomic_replace(
        build_root / "final-snapshot.json",
        v2_input_snapshots["final-snapshot.json"],
    )
    v1_root = build_root / "sources" / "v1"
    runtime_root = build_root / "sources" / "runtime"
    fitted_path = runtime_root / "fitted-artifact.json"
    config_path = runtime_root / "config-snapshot.yaml"
    atomic_replace(fitted_path, runtime_snapshots["fitted"])
    atomic_replace(config_path, runtime_snapshots["config"])
    if options.precomputed_v2_result_path is None:
        v2_result = project_live_slate(
            manifest_path=build_root / "v2-input" / "manifest.json",
            fitted_path=fitted_path,
            config_path=config_path,
            repository_root=build_root / "v2-input",
            mode="prospective",
            output_root=build_root / "derived" / "v2-output",
            report_root=build_root / "derived" / "v2-reports",
            v1_root=v1_root,
            shadow_start_path=None,
        )
    else:
        v2_result = _copy_precomputed_v2_result(
            options.precomputed_v2_result_path,
            source=source,
            destination_root=build_root / "derived" / "v2-output",
            publication_root=publication_v2_root,
            bundle_root=build_root / "v2-input",
            fitted_path=fitted_path,
            config_path=config_path,
            game_date=options.game_date,
            game_ids=game_ids,
        )
    if int(v2_result.get("blocked", 0)):
        raise ValueError("validated V1 publication V2 projection blocked")
    short_window_signals = _publication_short_window_signals(
        v2_input_snapshots,
        game_ids=game_ids,
        config_bytes=runtime_snapshots["config"],
    )
    if short_window_signals is None:
        supplement = render_live_slate_report(v2_result)
    else:
        supplement = render_live_slate_report(
            v2_result,
            short_window_signals=short_window_signals,
        )
    atomic_replace(
        build_root / "v2-prospective-supplement.md", supplement.encode("utf-8")
    )
    if options.report_renderer is None:
        review = _final_review(packet, v1_root, game_ids, supplement)
    else:
        renderer_args = (packet, v1_root, game_ids, v2_result)
        if _accepts_short_window_signals(options.report_renderer):
            review = options.report_renderer(
                *renderer_args,
                short_window_signals=short_window_signals,
            )
        else:
            review = options.report_renderer(*renderer_args)
        if not isinstance(review, str):
            raise TypeError("report renderer must return str")
    atomic_replace(build_root / "final-review.md", review.encode("utf-8"))


def _publication_short_window_signals(
    v2_input_snapshots, *, game_ids, config_bytes
):
    from analysis_tools.model_v2.report import short_window_signals_by_game

    manifest = _publication_snapshot_json(
        v2_input_snapshots.get("manifest.json"),
        label="frozen V2 input manifest",
    )
    sources = manifest.get("sources")
    if sources is None:
        return None
    final_snapshot = _publication_source_snapshot(
        v2_input_snapshots,
        sources,
        kind="final_snapshot",
        label="frozen final snapshot",
    )
    baseball_evidence = _publication_source_snapshot(
        v2_input_snapshots,
        sources,
        kind="baseball_evidence",
        label="frozen baseball evidence",
    )
    final_games = _publication_game_index(
        final_snapshot, label="frozen final snapshot"
    )
    evidence_games = _publication_game_index(
        baseball_evidence, label="frozen baseball evidence"
    )
    config = load_config_bytes(
        config_bytes, source="publication configuration snapshot"
    )
    routes = {}
    for game_id in game_ids:
        try:
            final_game = final_games[game_id]
            evidence_game = evidence_games[game_id]
        except KeyError as error:
            raise ValueError(
                f"frozen reporting evidence is missing game {game_id}"
            ) from error
        teams = {}
        for side in ("away", "home"):
            team_key = f"{side}_team_id"
            team_id = final_game.get(team_key)
            if type(team_id) is not str or not team_id:
                raise ValueError(
                    f"frozen final snapshot {team_key} is invalid"
                )
            if evidence_game.get(team_key) != team_id:
                raise ValueError(
                    f"frozen reporting evidence team mismatch for {game_id}"
                )
            team_evidence = evidence_game.get(side)
            if not isinstance(team_evidence, Mapping):
                raise ValueError(
                    f"frozen reporting evidence {side} team is invalid"
                )
            cycle = team_evidence.get("batting_cycle")
            if not isinstance(cycle, Mapping):
                raise ValueError(
                    f"frozen reporting batting cycle is missing for {game_id}"
                )
            teams[team_id] = cycle
        game_routes = short_window_signals_by_game(
            ((game_id, final_game),),
            teams,
            minimum_plate_appearances=(
                config.live.cycle_minimum_plate_appearances
            ),
        )
        if game_id in game_routes:
            routes[game_id] = game_routes[game_id]
    return routes


def _accepts_short_window_signals(renderer):
    try:
        parameters = inspect.signature(renderer).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get("short_window_signals")
    if parameter is not None and parameter.kind is not inspect.Parameter.POSITIONAL_ONLY:
        return True
    return any(
        item.kind is inspect.Parameter.VAR_KEYWORD
        for item in parameters.values()
    )


def _publication_source_snapshot(snapshots, sources, *, kind, label):
    if not isinstance(sources, Sequence) or isinstance(
        sources, (str, bytes, bytearray)
    ):
        raise ValueError("frozen V2 input manifest sources are invalid")
    matches = [
        source
        for source in sources
        if isinstance(source, Mapping) and source.get("kind") == kind
    ]
    if len(matches) != 1:
        raise ValueError(f"{label} source must be unique")
    source = matches[0]
    path = source.get("path")
    if type(path) is not str or path not in snapshots:
        raise ValueError(f"{label} source path is invalid")
    data = snapshots[path]
    if source.get("sha256") != _hash_bytes(data):
        raise ValueError(f"{label} source hash mismatch")
    return _publication_snapshot_json(data, label=label)


def _publication_snapshot_json(data, *, label):
    if not isinstance(data, bytes):
        raise ValueError(f"{label} snapshot is unavailable")
    try:
        payload = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"{label} is invalid JSON") from error
    if not isinstance(payload, dict):
        raise ValueError(f"{label} root must be an object")
    return payload


def _publication_game_index(payload, *, label):
    games = payload.get("games")
    if not isinstance(games, Sequence) or isinstance(
        games, (str, bytes, bytearray)
    ):
        raise ValueError(f"{label} games must be a sequence")
    indexed = {}
    for game in games:
        if not isinstance(game, Mapping):
            raise ValueError(f"{label} game must be a mapping")
        game_id = game.get("game_id")
        if type(game_id) is not str or not game_id or game_id in indexed:
            raise ValueError(f"{label} game IDs must be unique strings")
        indexed[game_id] = game
    return indexed


def _copy_precomputed_v2_result(
    result_path,
    *,
    source,
    destination_root,
    publication_root,
    bundle_root,
    fitted_path,
    config_path,
    game_date,
    game_ids,
):
    source = Path(source).resolve(strict=True)
    expected_result = (
        source
        / "v2-output"
        / game_date.isoformat()
        / "slate.json"
    )
    result_path = Path(result_path).resolve(strict=True)
    if result_path != expected_result:
        raise ValueError(
            "precomputed V2 result must be the current run slate"
        )
    payload, artifacts, artifact_bytes = _validate_precomputed_v2_result(
        result_path,
        bundle_root=bundle_root,
        fitted_path=fitted_path,
        config_path=config_path,
        game_date=game_date,
        game_ids=game_ids,
    )
    games = payload["games"]
    destination_date_root = (
        Path(destination_root) / game_date.isoformat()
    )
    publication_root = Path(publication_root)
    publication_date_root = (
        publication_root / game_date.isoformat()
    )
    rewritten_games = {}
    render_games = {}
    for game_id in game_ids:
        row = games[game_id]
        artifact = artifacts[game_id]
        data = artifact_bytes[game_id]
        artifact_path = Path(str(row["artifact_path"]))
        destination = destination_date_root / artifact_path.name
        atomic_replace(destination, data)
        binding_hash = "sha256:" + hashlib.sha256(
            data
        ).hexdigest()
        rewritten_games[game_id] = {
            **row,
            "artifact_path": str(
                publication_date_root / artifact_path.name
            ),
            "artifact_schema_version": "v2-live-game.v1",
            "artifact_hash": binding_hash,
        }
        render_games[game_id] = {
            **row,
            "artifact_path": str(destination),
            "artifact_schema_version": "v2-live-game.v1",
            "artifact_hash": binding_hash,
        }

    rewritten = {
        **payload,
        "artifact_root": str(publication_root),
        "games": rewritten_games,
    }
    rewritten.pop("slate_path", None)
    rewritten["slate_hash"] = _hash_json(
        {
            key: value
            for key, value in rewritten.items()
            if key != "slate_hash"
        }
    )
    destination_result = destination_date_root / "slate.json"
    atomic_replace(
        destination_result, canonical_json_bytes(rewritten)
    )
    render_payload = {
        **rewritten,
        "artifact_root": str(destination_root),
        "games": render_games,
        "slate_path": str(destination_result),
    }
    render_payload["slate_hash"] = _hash_json(
        {
            key: value
            for key, value in render_payload.items()
            if key not in {"slate_hash", "slate_path"}
        }
    )
    return render_payload


def validate_precomputed_v2_authority(
    *,
    repository_root,
    staging_root,
    game_date,
    run_id,
    fitted_path,
    config_path,
):
    """Validate one immutable snapshot of the current prospective V2 run."""

    root = _repository_root(repository_root)
    _validate_date(game_date)
    _validate_run_id(run_id)
    declared_staging_path = Path(staging_root).absolute()
    expected_staging = (
        root
        / "cache"
        / "pregame"
        / game_date.isoformat()
        / "staging"
        / run_id
    )
    staging = Path(staging_root).resolve(strict=True)
    expected_staging = expected_staging.resolve(strict=True)
    if staging != expected_staging:
        raise ValueError("precomputed V2 staging identity is invalid")
    declared_staging_aliases = {
        declared_staging_path,
        staging.absolute(),
    }
    _reject_symlinks(staging)
    with tempfile.TemporaryDirectory(prefix=".v2-authority.") as temporary:
        snapshot_root = Path(temporary) / "staging"
        _snapshot_authority_staging(
            staging,
            snapshot_root,
            game_date=game_date,
        )
        pipeline_bytes, pipeline = _read_pinned_json(
            snapshot_root / "pipeline-run.json", label="pipeline run"
        )
        packet_bytes, packet = _read_pinned_json(
            snapshot_root / "analysis-packet.json",
            label="analysis packet",
        )
        if (
            canonical_json_bytes(pipeline) != pipeline_bytes
            or canonical_json_bytes(packet) != packet_bytes
        ):
            raise ValueError(
                "precomputed V2 authority must be canonical JSON"
            )
        identity = _RunIdentity(game_date=game_date, run_id=run_id)
        _validate_run_payload(pipeline, identity)
        declared_staging = Path(
            str(pipeline.get("staging_root"))
        ).absolute()
        if (
            declared_staging not in declared_staging_aliases
            and declared_staging.resolve(strict=False) != staging
        ):
            raise ValueError("pipeline run staging identity is invalid")
        declared_staging_aliases.add(declared_staging)
        if (
            packet.get("schema_version")
            != "pregame-analysis-packet.v1"
            or packet.get("game_date") != game_date.isoformat()
        ):
            raise ValueError("analysis packet identity is invalid")
        game_ids = tuple(sorted(_packet_game_ids(packet)))
        if not game_ids:
            raise ValueError(
                "analysis packet contains no confirmed games"
            )
        _validate_nested_bundle_checksum(
            snapshot_root, required=True
        )
        bundle_snapshot = snapshot_root / "v2-input"
        frozen_hash = _frozen_bundle_hash(bundle_snapshot)
        if packet.get("frozen_input_hash") != frozen_hash:
            raise ValueError("analysis packet frozen input hash is invalid")
        final_snapshot = _validated_final_snapshot_binding(
            bundle_snapshot / "final-snapshot.json",
            packet=packet,
            game_date=game_date,
        )
        _validate_packet_market_thresholds(
            packet,
            bundle_snapshot / "thresholds.json",
            game_ids=game_ids,
            game_date=game_date,
        )
        slate, artifacts, artifact_bytes = _validate_precomputed_v2_result(
            snapshot_root
            / "v2-output"
            / game_date.isoformat()
            / "slate.json",
            declared_result_path=tuple(
                alias
                / "v2-output"
                / game_date.isoformat()
                / "slate.json"
                for alias in declared_staging_aliases
            ),
            bundle_root=bundle_snapshot,
            fitted_path=fitted_path,
            config_path=config_path,
            game_date=game_date,
            game_ids=game_ids,
        )
        expected_v2_counts = validate_v2_count_contract(
            slate, game_ids=game_ids
        )
        if pipeline.get("v2_counts") != expected_v2_counts:
            raise ValueError("V2 count authority mismatch")
        packet_thresholds = packet.get("market_thresholds")
        run_thresholds = pipeline.get("threshold_hashes")
        if (
            not isinstance(packet_thresholds, dict)
            or set(packet_thresholds) != set(game_ids)
            or not isinstance(run_thresholds, dict)
            or set(run_thresholds) != set(game_ids)
        ):
            raise ValueError(
                "V2 threshold authority game set is invalid"
            )
        for game_id in game_ids:
            expected_hash = threshold_snapshot_hash(
                packet_thresholds[game_id]
            )
            artifact_hash = threshold_snapshot_hash(
                artifacts[game_id]["market_evaluation"][
                    "threshold_snapshot"
                ]
            )
            if (
                run_thresholds[game_id] != expected_hash
                or artifact_hash != expected_hash
            ):
                raise ValueError("V2 threshold authority mismatch")
    return ValidatedV2Authority(
        pipeline_run=pipeline,
        analysis_packet=packet,
        final_snapshot=final_snapshot,
        slate=slate,
        artifacts=artifacts,
        artifact_bytes=artifact_bytes,
        frozen_input_hash=frozen_hash,
    )


def _after_authority_staging_open(root_fd, expected_identity):
    """Test seam after the source staging root is pinned."""


def _snapshot_authority_staging(source, destination, *, game_date):
    source = Path(source)
    root_fd = os.open(
        source,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    opened = []
    try:
        root_stat = os.fstat(root_fd)
        if not stat.S_ISDIR(root_stat.st_mode):
            raise ValueError("authority staging root must be a directory")
        root_identity = (root_stat.st_dev, root_stat.st_ino)
        _after_authority_staging_open(root_fd, root_identity)
        destination.mkdir(parents=True)
        total_bytes = 0
        file_count = 0
        pipeline_bytes = _snapshot_file_from_fd(
            root_fd, "pipeline-run.json", destination
        )
        packet_bytes = _snapshot_file_from_fd(
            root_fd, "analysis-packet.json", destination
        )
        total_bytes += len(pipeline_bytes) + len(packet_bytes)
        file_count += 2
        packet = _json_object_bytes(
            packet_bytes, label="analysis packet"
        )
        packet_game_ids = tuple(sorted(_packet_game_ids(packet)))
        if not packet_game_ids:
            raise ValueError(
                "analysis packet contains no confirmed games"
            )
        bundle_fd = _open_directory_at(
            root_fd, "v2-input", label="frozen V2 bundle"
        )
        opened.append(bundle_fd)
        bundle_stat = os.fstat(bundle_fd)
        bundle_identity = (bundle_stat.st_dev, bundle_stat.st_ino)
        bundle_destination = destination / "v2-input"
        bundle_destination.mkdir()
        bundle_names = tuple(sorted(os.listdir(bundle_fd)))
        if (
            not bundle_names
            or len(bundle_names) + file_count > _MAX_AUTHORITY_FILES
            or any(
                name != "SHA256SUMS"
                and re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json",
                    name,
                )
                is None
                for name in bundle_names
            )
        ):
            raise ValueError("frozen bundle contains an invalid entry")
        for name in bundle_names:
            data = _snapshot_file_from_fd(
                bundle_fd, name, bundle_destination
            )
            total_bytes += len(data)
            file_count += 1
            if total_bytes > _MAX_AUTHORITY_BYTES:
                raise ValueError(
                    "authority staging snapshot exceeds size limits"
                )
        _before_v2_bundle_final_check(bundle_fd, bundle_identity)
        current_bundle = os.stat(
            "v2-input", dir_fd=root_fd, follow_symlinks=False
        )
        if (
            not stat.S_ISDIR(current_bundle.st_mode)
            or (current_bundle.st_dev, current_bundle.st_ino)
            != bundle_identity
        ):
            raise ValueError(
                "frozen bundle changed during validation"
            )
        output_fd = _open_directory_at(
            root_fd, "v2-output", label="V2 output root"
        )
        opened.append(output_fd)
        output_names = tuple(sorted(os.listdir(output_fd)))
        date_name = game_date.isoformat()
        if output_names != (date_name,):
            raise ValueError("V2 output root contains unexpected paths")
        date_fd = _open_directory_at(
            output_fd, date_name, label="V2 slate directory"
        )
        opened.append(date_fd)
        date_destination = destination / "v2-output" / date_name
        date_destination.mkdir(parents=True)
        result_names = tuple(sorted(os.listdir(date_fd)))
        expected_result_names = {
            "slate.json",
            *(f"{game_id}.json" for game_id in packet_game_ids),
        }
        if (
            set(result_names) != expected_result_names
            or len(result_names) + file_count > _MAX_AUTHORITY_FILES
            or any(
                re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json",
                    name,
                )
                is None
                for name in result_names
            )
        ):
            raise ValueError("V2 slate contains unexpected paths")
        for name in result_names:
            data = _snapshot_file_from_fd(
                date_fd, name, date_destination
            )
            total_bytes += len(data)
            file_count += 1
            if total_bytes > _MAX_AUTHORITY_BYTES:
                raise ValueError(
                    "authority staging snapshot exceeds size limits"
                )
        if (
            file_count > _MAX_AUTHORITY_FILES
            or total_bytes > _MAX_AUTHORITY_BYTES
        ):
            raise ValueError(
                "authority staging snapshot exceeds size limits"
            )
        _fsync_tree(destination)
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)
        os.close(root_fd)


def _open_directory_at(parent_fd, name, *, label):
    try:
        entry = os.stat(
            name, dir_fd=parent_fd, follow_symlinks=False
        )
    except FileNotFoundError as error:
        raise ValueError(f"{label} is missing") from error
    if not stat.S_ISDIR(entry.st_mode):
        raise ValueError(f"{label} must be a directory")
    descriptor = os.open(
        name,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=parent_fd,
    )
    opened = os.fstat(descriptor)
    if (
        not stat.S_ISDIR(opened.st_mode)
        or (opened.st_dev, opened.st_ino)
        != (entry.st_dev, entry.st_ino)
    ):
        os.close(descriptor)
        raise ValueError(f"{label} changed while being opened")
    return descriptor


def _snapshot_file_from_fd(parent_fd, name, destination):
    data = _read_pinned_file_at(
        parent_fd, name, label=f"authority staging entry {name}"
    )
    destination = Path(destination)
    descriptor = os.open(
        destination,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
    )
    try:
        output = os.open(
            name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=descriptor,
        )
        try:
            view = memoryview(data)
            while view:
                written = os.write(output, view)
                view = view[written:]
            os.fsync(output)
        finally:
            os.close(output)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return data


def _json_object_bytes(data, *, label):
    try:
        payload = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"{label} is invalid JSON") from error
    if not isinstance(payload, dict):
        raise ValueError(f"{label} root must be an object")
    return payload


def _before_v2_bundle_final_check(bundle_fd, expected_identity):
    """Test seam before final source-bundle pathname verification."""


def _snapshot_v2_bundle_pinned(source, destination):
    source = Path(source)
    descriptor = os.open(
        source,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        opened = os.fstat(descriptor)
        identity = (opened.st_dev, opened.st_ino)
        names = tuple(sorted(os.listdir(descriptor)))
        if not names or any(
            name != "SHA256SUMS"
            and re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json", name
            )
            is None
            for name in names
        ):
            raise ValueError("frozen bundle contains an invalid entry")
        snapshots = {
            name: _read_pinned_file_at(
                descriptor, name, label="frozen bundle entry"
            )
            for name in names
        }
        _before_v2_bundle_final_check(descriptor, identity)
        current = os.stat(source, follow_symlinks=False)
        if (
            not stat.S_ISDIR(current.st_mode)
            or (current.st_dev, current.st_ino) != identity
        ):
            raise ValueError("frozen bundle changed during validation")
        destination.mkdir(parents=True)
        for name, data in snapshots.items():
            atomic_replace(destination / name, data)
    finally:
        os.close(descriptor)


def _read_pinned_file_at(directory_fd, name, *, label):
    entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError(f"{label} must be a regular file")
    descriptor = os.open(
        name,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=directory_fd,
    )
    try:
        before = os.fstat(descriptor)
        if before.st_size > _MAX_PINNED_BYTES:
            raise ValueError(f"{label} is too large")
        chunks = []
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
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


def _frozen_bundle_hash(bundle_root):
    bundle = Path(bundle_root)
    marker_bytes = _read_pinned_file(bundle / "SHA256SUMS")
    declared = {}
    try:
        lines = marker_bytes.decode("ascii").splitlines()
    except UnicodeDecodeError as error:
        raise ValueError("frozen bundle checksum marker is invalid") from error
    for line in lines:
        parts = line.split("  ", 1)
        if len(parts) != 2:
            raise ValueError("frozen bundle checksum marker is invalid")
        digest, name = parts
        if (
            re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or name in declared
        ):
            raise ValueError("frozen bundle checksum marker is invalid")
        declared[name] = digest
    pairs = sorted(
        (name, "sha256:" + digest)
        for name, digest in declared.items()
        if name != "manifest.json"
    )
    return _hash_json(pairs)


def _validate_precomputed_v2_result(
    result_path,
    *,
    declared_result_path=None,
    bundle_root,
    fitted_path,
    config_path,
    game_date,
    game_ids,
):
    result_path = Path(result_path).resolve(strict=True)
    validate_declared_path = declared_result_path is not None
    if validate_declared_path:
        if isinstance(declared_result_path, (tuple, list, set)):
            declared_result_paths = {
                Path(path).absolute()
                for path in declared_result_path
            }
        else:
            declared_result_paths = {
                Path(declared_result_path).absolute()
            }
    else:
        declared_result_paths = {result_path}
    result_bytes, payload = _read_pinned_json(
        result_path, label="precomputed V2 result"
    )
    if canonical_json_bytes(payload) != result_bytes:
        raise ValueError("precomputed V2 result must be canonical JSON")
    hash_input = dict(payload)
    hash_input.pop("slate_hash", None)
    hash_input.pop("slate_path", None)
    if (
        payload.get("schema_version") != "v2-live-slate.v1"
        or payload.get("game_date") != game_date.isoformat()
        or payload.get("mode") != "prospective"
        or payload.get("slate_hash") != _hash_json(hash_input)
    ):
        raise ValueError("precomputed V2 result contract is invalid")
    validate_v2_count_contract(payload, game_ids=game_ids)
    games = payload.get("games")
    if not isinstance(games, dict) or set(games) != set(game_ids):
        raise ValueError("precomputed V2 result game set is invalid")

    expected_provenance = _expected_precomputed_provenance(
        bundle_root=bundle_root,
        fitted_path=fitted_path,
        config_path=config_path,
        game_ids=game_ids,
    )
    artifacts = {}
    bytes_by_game = {}
    for game_id in game_ids:
        row = games[game_id]
        if (
            not isinstance(row, dict)
            or row.get("game_id") != game_id
            or row.get("status") != "projected"
        ):
            raise ValueError("precomputed V2 result game is invalid")
        artifact_path = Path(str(row.get("artifact_path")))
        artifact_path = (
            artifact_path.absolute()
            if validate_declared_path
            else artifact_path.resolve(strict=True)
        )
        expected_declared = {
            path.parent / f"{game_id}.json"
            for path in declared_result_paths
        }
        if artifact_path not in expected_declared:
            raise ValueError(
                "precomputed V2 result artifact path is invalid"
            )
        snapshot_artifact_path = result_path.parent / f"{game_id}.json"
        data, artifact = _read_pinned_json(
            snapshot_artifact_path, label="precomputed V2 artifact"
        )
        if canonical_json_bytes(artifact) != data:
            raise ValueError(
                "precomputed V2 result artifact must be canonical JSON"
            )
        declared_hash = artifact.get("artifact_hash")
        actual_hash = _hash_json(
            {
                key: value
                for key, value in artifact.items()
                if key != "artifact_hash"
            }
        )
        market = artifact.get("market_evaluation")
        if (
            artifact.get("schema_version") != "v2-live-game.v1"
            or artifact.get("game_id") != game_id
            or artifact.get("game_date") != game_date.isoformat()
            or artifact.get("mode") != "prospective"
            or artifact.get("status") != "projected"
            or declared_hash != actual_hash
            or row.get("artifact_hash") != declared_hash
            or artifact.get("provenance") != expected_provenance[game_id]
            or not isinstance(market, dict)
            or "threshold_snapshot" not in market
        ):
            raise ValueError(
                "precomputed V2 result artifact contract is invalid"
            )
        artifacts[game_id] = artifact
        bytes_by_game[game_id] = data
    return payload, artifacts, bytes_by_game


def validate_v2_count_contract(payload, *, game_ids=None):
    """Recompute V2 slate counts from game rows and verify declarations."""

    counts = payload.get("counts")
    count_fields = ("projected", "blocked", "market_partial")
    games = payload.get("games")
    if not isinstance(games, Mapping):
        raise ValueError("precomputed V2 count contract is invalid")
    if game_ids is None:
        expected_game_ids = set(games)
    else:
        expected_game_ids = set(game_ids)
        if set(games) != expected_game_ids:
            raise ValueError("precomputed V2 count contract is invalid")
    recomputed = {key: 0 for key in count_fields}
    for game_id in sorted(expected_game_ids):
        row = games.get(game_id)
        if not isinstance(row, Mapping):
            raise ValueError("precomputed V2 count contract is invalid")
        status = row.get("status")
        if status == "projected":
            market_status = row.get("market_status")
            if not isinstance(market_status, str):
                raise ValueError("precomputed V2 count contract is invalid")
            recomputed["projected"] += 1
            if market_status != "available":
                recomputed["market_partial"] += 1
        elif status == "blocked":
            recomputed["blocked"] += 1
        else:
            raise ValueError("precomputed V2 count contract is invalid")
    if (
        not isinstance(counts, dict)
        or set(counts) != set(count_fields)
        or any(
            isinstance(payload.get(key), bool)
            or not isinstance(payload.get(key), int)
            or payload[key] < 0
            for key in count_fields
        )
        or any(
            isinstance(counts.get(key), bool)
            or not isinstance(counts.get(key), int)
            or counts[key] < 0
            for key in count_fields
        )
        or any(payload[key] != counts[key] for key in count_fields)
        or any(payload[key] != recomputed[key] for key in count_fields)
    ):
        raise ValueError("precomputed V2 count contract is invalid")
    return {key: recomputed[key] for key in count_fields}


def _validate_v2_count_contract(payload, *, game_ids):
    return validate_v2_count_contract(payload, game_ids=game_ids)


def _validated_final_snapshot_binding(
    snapshot_path, *, packet, game_date
):
    _bytes, snapshot = _read_pinned_json(
        snapshot_path, label="final snapshot"
    )
    games = snapshot.get("games")
    try:
        generated_at = datetime.fromisoformat(
            str(snapshot.get("generated_at"))
        )
    except ValueError as error:
        raise ValueError("final snapshot identity is invalid") from error
    if (
        snapshot.get("schema_version")
        != "kbo-pregame-snapshot.v1"
        or snapshot.get("game_date") != game_date.isoformat()
        or snapshot.get("phase") != "FINAL"
        or generated_at.utcoffset() is None
        or not isinstance(games, list)
        or not games
    ):
        raise ValueError("final snapshot identity is invalid")
    canonical = {}
    for raw in games:
        if not isinstance(raw, Mapping):
            raise ValueError("final snapshot game is invalid")
        game_id = raw.get("game_id")
        if type(game_id) is not str or game_id in canonical:
            raise ValueError("final snapshot game identity is invalid")
        if raw.get("game_date") != game_date.isoformat():
            raise ValueError("final snapshot game date is invalid")
        source_captured_at = raw.get("source_captured_at")
        scheduled_first_pitch = raw.get("scheduled_first_pitch")
        try:
            captured = datetime.fromisoformat(str(source_captured_at))
            first_pitch = datetime.fromisoformat(
                str(scheduled_first_pitch)
            )
        except ValueError as error:
            raise ValueError(
                "final snapshot timing identity is invalid"
            ) from error
        if captured.utcoffset() is None or first_pitch.utcoffset() is None:
            raise ValueError(
                "final snapshot timing identity is invalid"
            )
        away_team = _required_text(
            raw.get("away_team_id"), "away team ID"
        )
        home_team = _required_text(
            raw.get("home_team_id"), "home team ID"
        )
        canonical[game_id] = {
            "game_id": game_id,
            "away_team_id": away_team,
            "home_team_id": home_team,
            "away_starter": _packet_starter_from_snapshot(
                raw.get("away_starter"), away_team
            ),
            "home_starter": _packet_starter_from_snapshot(
                raw.get("home_starter"), home_team
            ),
            "away_lineup": _packet_lineup_from_snapshot(
                raw.get("away_lineup"), away_team
            ),
            "home_lineup": _packet_lineup_from_snapshot(
                raw.get("home_lineup"), home_team
            ),
            "scheduled_first_pitch": first_pitch.isoformat(),
            "venue": _required_text(
                raw.get("venue_id"), "venue identity"
            ),
        }
    if packet.get("confirmed_lineups") != canonical:
        raise ValueError(
            "analysis packet confirmed lineups do not match final snapshot"
        )
    return snapshot


def _packet_starter_from_snapshot(raw, team_id):
    if not isinstance(raw, Mapping) or raw.get("team_id") != team_id:
        raise ValueError("final snapshot starter identity is invalid")
    return {
        "player_id": _required_text(
            raw.get("player_id"), "starter player ID"
        ),
        "name": _required_text(raw.get("name"), "starter name"),
        "hand": _required_text(
            raw.get("handedness"), "starter handedness"
        ),
    }


def _packet_lineup_from_snapshot(raw, team_id):
    if (
        not isinstance(raw, Mapping)
        or raw.get("team_id") != team_id
        or raw.get("status") != "final"
        or raw.get("final_lineup") is not True
    ):
        raise ValueError("final snapshot lineup identity is invalid")
    players = raw.get("players")
    if not isinstance(players, list) or len(players) != 9:
        raise ValueError("final snapshot lineup identity is invalid")
    result = []
    for expected_slot, player in enumerate(players, start=1):
        if (
            not isinstance(player, Mapping)
            or player.get("team_id") != team_id
            or player.get("slot") != expected_slot
        ):
            raise ValueError("final snapshot lineup order is invalid")
        result.append(
            {
                "slot": expected_slot,
                "player_id": _required_text(
                    player.get("player_id"), "lineup player ID"
                ),
                "name": _required_text(
                    player.get("name"), "lineup player name"
                ),
                "position": _required_text(
                    player.get("position"), "lineup position"
                ),
                "bats": player.get("bats"),
            }
        )
    return result


def _validate_packet_market_thresholds(
    packet, threshold_path, *, game_ids, game_date
):
    _bytes, payload = _read_pinned_json(
        threshold_path, label="market thresholds bundle"
    )
    rows = payload.get("games")
    if (
        payload.get("schema_version")
        != "market-thresholds-bundle.v1"
        or payload.get("game_date") != game_date.isoformat()
        or not isinstance(rows, list)
    ):
        raise ValueError("market threshold bundle identity is invalid")
    thresholds = {}
    for raw in rows:
        if not isinstance(raw, Mapping):
            raise ValueError("market threshold row is invalid")
        game_id = raw.get("game_id")
        if (
            type(game_id) is not str
            or game_id in thresholds
            or raw.get("schema_version") != "market-thresholds.v1"
        ):
            raise ValueError("market threshold row identity is invalid")
        validate_market_authority(
            raw.get("thresholds"),
            raw.get("provenance"),
            game_id=game_id,
            away_team_id=raw.get("away_team_id"),
            home_team_id=raw.get("home_team_id"),
        )
        thresholds[game_id] = raw.get("thresholds")
    if (
        set(thresholds) != set(game_ids)
        or packet.get("market_thresholds") != thresholds
    ):
        raise ValueError(
            "analysis packet market thresholds do not match frozen bundle"
        )


def _required_text(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} is invalid")
    return value


def _expected_precomputed_provenance(
    *, bundle_root, fitted_path, config_path, game_ids
):
    bundle_root = Path(bundle_root)
    manifest_bytes = _read_pinned_file(bundle_root / "manifest.json")
    fitted_bytes = _read_pinned_file(fitted_path)
    config_bytes = _read_pinned_file(config_path)
    config = load_config_bytes(config_bytes, source=str(config_path))
    priors, _fitted_payload = load_live_prior_snapshot(
        fitted_bytes, config
    )
    bundle = load_live_source_manifest_bytes(
        manifest_bytes, bundle_root
    )
    final_payload = bundle.payload(
        bundle.manifest.final_snapshot_source_id
    )
    raw_games = final_payload.get("games")
    if not isinstance(raw_games, Sequence) or isinstance(
        raw_games, (str, bytes, bytearray)
    ):
        raise ValueError("precomputed V2 final snapshot games are invalid")
    games = {}
    for raw_game in raw_games:
        if not isinstance(raw_game, Mapping):
            raise ValueError(
                "precomputed V2 final snapshot games are invalid"
            )
        game_id = raw_game.get("game_id")
        if type(game_id) is not str or game_id in games:
            raise ValueError(
                "precomputed V2 final snapshot games are invalid"
            )
        games[game_id] = raw_game
    if set(games) != set(game_ids):
        raise ValueError("precomputed V2 final snapshot game set is invalid")

    global_provenance = {
        "manifest_hash": _hash_bytes(manifest_bytes),
        "config_hash": _hash_bytes(config_bytes),
        "feature_schema_hash": priors.feature_schema_hash,
        "parameter_hash": priors.parameter_hash,
        "fitted_artifact_hash": priors.fitted_artifact_hash,
        "fitted_artifact_revision": _hash_bytes(fitted_bytes),
    }
    result = {}
    for game_id in game_ids:
        compiled = compile_live_game(
            games[game_id], bundle, priors, config, "prospective"
        )
        result[game_id] = {
            **global_provenance,
            "source_hashes": list(compiled.source_hashes),
            "source_timestamps": _jsonable(
                compiled.source_timestamps
            ),
            "fitted": _jsonable(compiled.fitted_provenance),
        }
    return result


def _read_pinned_file(path):
    path = Path(path)
    _reject_symlinks(path)
    before = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"required artifact is not a regular file: {path.name}")
    if before.st_size > _MAX_PINNED_BYTES:
        raise ValueError(f"required artifact is too large: {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino)
            != (before.st_dev, before.st_ino)
        ):
            raise ValueError(
                f"required artifact changed while being pinned: {path.name}"
            )
        chunks = []
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(descriptor)
        named = os.stat(path, follow_symlinks=False)
        if (
            (after.st_dev, after.st_ino)
            != (before.st_dev, before.st_ino)
            or (named.st_dev, named.st_ino)
            != (before.st_dev, before.st_ino)
            or after.st_size != before.st_size
            or after.st_mtime_ns != before.st_mtime_ns
            or after.st_ctime_ns != before.st_ctime_ns
            or named.st_size != before.st_size
            or named.st_mtime_ns != before.st_mtime_ns
            or named.st_ctime_ns != before.st_ctime_ns
        ):
            raise ValueError(
                f"required artifact changed while being pinned: {path.name}"
            )
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _read_pinned_json(path, *, label):
    data = _read_pinned_file(path)
    try:
        payload = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"{label} is invalid JSON") from error
    if not isinstance(payload, dict):
        raise ValueError(f"{label} root must be an object")
    return data, payload


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def _jsonable(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {
            str(key): _jsonable(item)
            for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    return value


def _hash_bytes(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _published_pipeline_run(build_root, options, source_payload):
    return PipelineRun(
        status="complete",
        run_id=options.run_id,
        game_date=options.game_date,
        staging_root=build_root,
        games=dict(source_payload.get("games", {})),
        counts=dict(source_payload.get("counts", {})),
        metrics=dict(source_payload.get("metrics", {})),
        parity=dict(source_payload.get("parity", {})),
        baseball_hashes=dict(source_payload.get("baseball_hashes", {})),
        threshold_hashes=dict(source_payload.get("threshold_hashes", {})),
        v2_counts=dict(source_payload.get("v2_counts", {})),
        hitter_count=int(source_payload.get("hitter_count", 0)),
        generated_at=source_payload.get("generated_at"),
        publication=dict(source_payload.get("publication", {})),
    )


def _write_completed_pipeline_run(
    build_root,
    *,
    options,
    frozen_input_hash,
    build_key,
    input_contract,
    published_at,
    staging_root,
):
    path = Path(build_root) / "pipeline-run.json"
    payload = read_strict_json(path, label="pipeline run")
    payload["status"] = "complete"
    payload["staging_root"] = str(staging_root)
    payload["publication"] = {
        "published_at": published_at.isoformat(),
        "immutable_root": (
            f"data/pregame/{options.game_date.isoformat()}/final"
        ),
        "frozen_input_hash": frozen_input_hash,
        "build_key": build_key,
        "build_input_hash": "sha256:" + hashlib.sha256(
            canonical_json_bytes(input_contract)
        ).hexdigest(),
        "source_tree_hash": input_contract["source_tree_hash"],
        "v1_capture_hashes": input_contract["v1_capture_hashes"],
        "fitted_artifact_hash": input_contract[
            "fitted_artifact_hash"
        ],
        "config_hash": input_contract["config_hash"],
    }
    atomic_replace(path, canonical_json_bytes(payload))


def _restamp_publication_for_commit(
    root,
    *,
    destination,
    options,
    frozen_input_hash,
    build_key,
    input_contract,
    first_pitches,
):
    published_at = None
    if destination.exists() and _same_publication_identity(
        root,
        destination,
        run_id=options.run_id,
        game_date=options.game_date,
    ):
        existing_marker = read_strict_json(
            Path(destination) / "FINALIZED",
            label="final publication marker",
        )
        published_at = datetime.fromisoformat(
            existing_marker["published_at"]
        )
    if published_at is None:
        published_at = options.clock()
    _validate_publication_time(published_at, first_pitches)
    _write_completed_pipeline_run(
        root,
        options=options,
        frozen_input_hash=frozen_input_hash,
        build_key=build_key,
        input_contract=input_contract,
        published_at=published_at,
        staging_root=destination,
    )
    marker_path = Path(root) / _BUILD_MARKER
    marker = read_strict_json(
        marker_path, label="publication build marker"
    )
    marker["artifact_checksums"] = _tree_checksums(
        root, excluded_root_names={_BUILD_MARKER}
    )
    atomic_replace(marker_path, canonical_json_bytes(marker))


def _same_publication_identity(
    left,
    right,
    *,
    run_id,
    game_date,
):
    try:
        left_marker = read_strict_json(
            Path(left) / _BUILD_MARKER,
            label="publication build marker",
        )
        right_marker = read_strict_json(
            Path(right) / _BUILD_MARKER,
            label="publication build marker",
        )
    except (OSError, UnicodeError, ValueError):
        return False
    return (
        left_marker.get("schema_version") == _BUILD_SCHEMA_VERSION
        and left_marker.get("build_key")
        == right_marker.get("build_key")
        and left_marker.get("inputs") == right_marker.get("inputs")
        and verify_publication_binding(
            right,
            run_id=run_id,
            game_date=game_date,
        )
    )


def _same_publication_build(left, right, *, run):
    try:
        left_marker = read_strict_json(
            Path(left) / _BUILD_MARKER,
            label="publication build marker",
        )
    except (OSError, UnicodeError, ValueError):
        return False
    return (
        left_marker.get("schema_version") == _BUILD_SCHEMA_VERSION
        and verify_checksums(left)
        and verify_publication_binding(
            right,
            run_id=run.run_id,
            game_date=run.game_date,
            expected_build_root=left,
        )
    )


def _final_review(packet, v1_root, game_ids, supplement):
    lines = ["# Confirmed Lineup Final Review", ""]
    for game_id in game_ids:
        payload = read_strict_json(v1_root / f"{game_id}.json", label="validated V1 capture")
        lines.extend((f"## {game_id} Validated V1 Narrative", "", "```json"))
        lines.append(_pretty_json(payload.get("narrative", {})))
        lines.extend(("```", "", f"## {game_id} Validated V1 Products", "", "```json"))
        lines.append(_pretty_json(payload.get("categorical", {})))
        lines.extend(("```", ""))
    lines.extend(("## Generated Evidence Tables", "", "| Game | Away response | Home response |", "| --- | --- | --- |"))
    aggregates = packet.get("response_aggregates", {})
    for game_id in game_ids:
        game = aggregates.get(game_id, {}) if isinstance(aggregates, dict) else {}
        lines.append(
            f"| {game_id} | {_response_summary(game.get('away'))} | "
            f"{_response_summary(game.get('home'))} |"
        )
    lines.extend(("", "## Generated Evidence Detail", "", "```json", _pretty_json({
        "response_aggregates": packet.get("response_aggregates", {}),
        "market_thresholds": packet.get("market_thresholds", {}),
    }), "```", "", "## V2 Prospective Supplement", "", supplement.rstrip(), ""))
    return "\n".join(lines)


def _pretty_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _response_summary(value):
    if not isinstance(value, dict):
        return "unavailable"
    all_rows = value.get("all")
    top_six = value.get("top_six")
    if not isinstance(all_rows, dict) or not isinstance(top_six, dict):
        return "unavailable"
    try:
        return (
            f"all {float(all_rows['pitch_avg']):.3f}/{float(all_rows['velocity_avg']):.3f}; "
            f"top six {float(top_six['pitch_avg']):.3f}/{float(top_six['velocity_avg']):.3f}"
        )
    except (KeyError, TypeError, ValueError):
        return "unavailable"


def _snapshot_v1_inputs(source_root, destination, game_ids):
    destination = Path(destination)
    destination.mkdir(parents=True)
    paths = _v1_capture_paths(source_root, game_ids, allow_missing=True)
    for game_id, source in paths.items():
        target = destination / f"{game_id}.json"
        before = os.stat(source, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("V1 captures must be regular files")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(source, flags)
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino)
                != (before.st_dev, before.st_ino)
            ):
                raise ValueError("V1 capture changed while being snapshotted")
            chunks = []
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            os.close(descriptor)
        atomic_replace(target, b"".join(chunks))
        os.chmod(
            target,
            stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH,
        )
    _fsync_tree(destination)


def _copy_tree(source, destination):
    source = Path(source)
    _reject_symlinks(source)
    if source.is_dir():
        shutil.copytree(source, destination)
    elif source.is_file():
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    else:
        raise ValueError(f"required staging artifact is missing: {source.name}")


def _copy_v2_input(source, destination):
    source = Path(source)
    _reject_symlinks(source)
    if not source.is_dir():
        raise ValueError("required staging artifact is missing: v2-input")
    marker_bytes = _read_pinned_file(source / "SHA256SUMS")
    declared = _parse_checksum_bytes(
        marker_bytes, label="frozen bundle checksum marker"
    )
    children = tuple(source.iterdir())
    if (
        {path.name for path in children}
        != {*declared, "SHA256SUMS"}
        or any(path.is_symlink() or not path.is_file() for path in children)
    ):
        raise ValueError("frozen bundle checksum marker does not match bundle")
    snapshots = {
        name: _read_pinned_file(source / name)
        for name in sorted(declared)
    }
    actual = {
        name: hashlib.sha256(data).hexdigest()
        for name, data in snapshots.items()
    }
    if actual != declared:
        raise ValueError("frozen bundle checksum marker does not match bundle")
    destination.mkdir(parents=True)
    for name, data in snapshots.items():
        atomic_replace(destination / name, data)
    atomic_replace(destination / "SHA256SUMS", _checksum_bytes(actual))
    return snapshots


def _parse_checksum_bytes(data, *, label):
    try:
        lines = data.decode("ascii").splitlines()
    except UnicodeDecodeError as error:
        raise ValueError(f"{label} is invalid") from error
    declared = {}
    for line in lines:
        try:
            digest, name = line.split("  ", 1)
        except ValueError as error:
            raise ValueError(f"{label} is invalid") from error
        if (
            not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json", name
            )
            or name in declared
        ):
            raise ValueError(f"{label} is invalid")
        declared[name] = digest
    return declared


def _build_input_contract(
    *,
    options,
    source,
    frozen_input_hash,
    game_ids,
    v1_root,
    runtime_snapshots=None,
):
    if runtime_snapshots is None:
        runtime_snapshots = {
            "fitted": _read_pinned_file(options.fitted_path),
            "config": _read_pinned_file(options.config_path),
        }
    v1_hashes = {
        game_id: _hash_file(path)
        for game_id, path in _v1_capture_paths(
            v1_root, game_ids
        ).items()
    }
    contract = {
        "schema_version": "pregame-publication-inputs.v1",
        "game_date": options.game_date.isoformat(),
        "run_id": options.run_id,
        "source_tree_hash": _hash_json(_tree_checksums(source)),
        "v1_capture_hashes": v1_hashes,
        "frozen_input_hash": frozen_input_hash,
        "fitted_artifact_hash": _hash_bytes(
            runtime_snapshots["fitted"]
        ),
        "config_hash": _hash_bytes(runtime_snapshots["config"]),
    }
    if options.report_renderer is not None:
        contract["report_renderer"] = _report_renderer_contract(
            options.report_renderer
        )
    return contract


def _report_renderer_contract(renderer):
    identity = getattr(renderer, "publication_identity", None)
    if identity is None:
        module = getattr(renderer, "__module__", None)
        qualname = getattr(renderer, "__qualname__", None)
        if isinstance(module, str) and isinstance(qualname, str):
            identity = f"{module}.{qualname}"
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError(
            "custom report renderer requires a stable publication identity"
        )
    missing = object()
    config = getattr(renderer, "publication_config", missing)
    config_explicit = config is not missing
    revision = _publication_revision(renderer)
    stateful = not _is_plain_module_function(renderer)
    if stateful and revision is None:
        raise ValueError(
            "stateful report renderer requires a stable "
            "publication revision"
        )
    if config is missing:
        if not stateful:
            config = {}
        else:
            raise ValueError(
                "stateful report renderer requires an explicit "
                "publication config"
            )
    if not isinstance(config, Mapping):
        raise ValueError("report renderer publication config must be a mapping")
    try:
        normalized_config = _strict_publication_config(config)
        json.dumps(
            normalized_config,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except _CyclicContainerError as error:
        raise ValueError(str(error)) from error
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(
            "report renderer publication config must be canonical JSON"
        ) from error
    explicit_authority = revision is not None and config_explicit
    implementation = _renderer_implementation_contract(
        renderer,
        revision=revision,
        explicit_authority=explicit_authority,
    )
    contract = {
        "identity": identity.strip(),
        "config": normalized_config,
        "implementation": implementation,
    }
    dependencies = _renderer_dependency_contract(renderer)
    if dependencies:
        contract["dependencies"] = dependencies
    return contract


def _strict_publication_config(value, *, _active=None):
    if _active is None:
        _active = set()
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("publication config number must be finite")
        return value
    if isinstance(value, list):
        identity = id(value)
        if identity in _active:
            raise _CyclicContainerError(
                "publication config contains a cyclic container"
            )
        _active.add(identity)
        try:
            return [
                _strict_publication_config(item, _active=_active)
                for item in value
            ]
        finally:
            _active.remove(identity)
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in _active:
            raise _CyclicContainerError(
                "publication config contains a cyclic container"
            )
        _active.add(identity)
        try:
            keys = list(value)
            for key in keys:
                if not isinstance(key, str):
                    raise ValueError(
                        "publication config keys must be strings"
                    )
            normalized = {}
            for key in sorted(keys):
                normalized[key] = _strict_publication_config(
                    value[key],
                    _active=_active,
                )
            return normalized
        finally:
            _active.remove(identity)
    raise TypeError("publication config contains a non-JSON value")


def _publication_revision(renderer):
    missing = object()
    revision = getattr(renderer, "publication_revision", missing)
    if revision is missing:
        return None
    if (
        not isinstance(revision, str)
        or not revision.strip()
        or len(revision.strip()) > 512
        or any(ord(character) < 32 for character in revision.strip())
    ):
        raise ValueError(
            "report renderer publication revision must be stable"
        )
    return revision.strip()


def _renderer_implementation_contract(
    renderer,
    *,
    revision,
    explicit_authority,
):
    try:
        runtime_sha256 = _loaded_callable_fingerprint(
            renderer,
            allow_unsupported=explicit_authority,
        )
    except _UnsupportedRuntimeState as error:
        if revision is None:
            raise ValueError(
                "report renderer runtime state requires a stable "
                "publication revision and explicit publication config"
            ) from error
        raise ValueError(
            "report renderer runtime state requires an explicit "
            "publication config"
        ) from error
    implementation = {}
    if runtime_sha256 is not None:
        implementation["runtime_sha256"] = runtime_sha256
    if revision is not None:
        implementation["publication_revision"] = revision
    if not implementation:
        raise ValueError(
            "report renderer without loaded Python code requires a stable "
            "publication revision"
        )
    return implementation


def _is_plain_module_function(renderer):
    return bool(
        inspect.isfunction(renderer)
        and renderer.__name__ != "<lambda>"
        and "<locals>" not in renderer.__qualname__
        and renderer.__closure__ is None
    )


class _UnsupportedRuntimeState(ValueError):
    pass


class _CyclicContainerError(ValueError):
    pass


def _loaded_callable_fingerprint(renderer, *, allow_unsupported):
    function, kind = _loaded_python_callable(renderer)
    if function is None:
        return None
    payload = {
        "kind": kind,
        "runtime": _python_function_graph(
            function,
            allow_unsupported=allow_unsupported,
        ),
    }
    return _hash_bytes(_canonical_runtime_bytes(payload))


def _loaded_python_callable(renderer):
    if inspect.isfunction(renderer):
        return renderer, "function"
    if inspect.ismethod(renderer):
        return renderer.__func__, "bound_method"
    if isinstance(renderer, functools.partial):
        function, _kind = _loaded_python_callable(renderer.func)
        return function, "partial"
    call = inspect.getattr_static(type(renderer), "__call__", None)
    if inspect.isfunction(call):
        return call, "callable_instance"
    return None, None


def _python_function_graph(function, *, allow_unsupported):
    root_module = getattr(function, "__module__", None)
    if not isinstance(root_module, str) or not root_module:
        raise _UnsupportedRuntimeState(
            "Python function module identity is unavailable"
        )
    nodes = {}
    objects = {}

    def visit(candidate):
        identity = _runtime_object_identity(candidate)
        existing = objects.get(identity)
        if existing is not None:
            if existing is not candidate:
                raise _UnsupportedRuntimeState(
                    "multiple loaded functions share one runtime identity"
                )
            return identity
        objects[identity] = candidate
        nodes[identity] = {"pending": True}
        if (
            _code_reads_runtime_annotations(candidate.__code__)
            and not allow_unsupported
        ):
            raise _UnsupportedRuntimeState(
                "runtime annotation reads require explicit authority"
            )
        globals_snapshot = {}
        for name in sorted(_code_global_names(candidate.__code__)):
            if name not in candidate.__globals__:
                continue
            value = candidate.__globals__[name]
            if (
                inspect.isfunction(value)
                and getattr(value, "__module__", None) == root_module
            ):
                globals_snapshot[name] = {
                    "function": visit(value),
                }
                continue
            try:
                globals_snapshot[name] = {
                    "json": _runtime_state_snapshot(
                        value,
                        allow_unsupported=allow_unsupported,
                    ),
                }
            except _UnsupportedRuntimeState:
                if not allow_unsupported:
                    raise _UnsupportedRuntimeState(
                        f"global {name!r} cannot be snapshotted"
                    )
                globals_snapshot[name] = {
                    "authorized_reference": _stable_runtime_reference(
                        value
                    ),
                }
        closure = None
        if candidate.__closure__:
            if not allow_unsupported:
                raise _UnsupportedRuntimeState(
                    "function closure cannot be snapshotted"
                )
            closure = [
                {
                    "name": name,
                    "authorized_reference": _stable_runtime_reference(
                        cell.cell_contents
                    ),
                }
                for name, cell in zip(
                    candidate.__code__.co_freevars,
                    candidate.__closure__,
                    strict=True,
                )
            ]
        node = {
            "code_sha256": _hash_bytes(
                marshal.dumps(
                    _canonical_code_object(candidate.__code__)
                )
            ),
            "defaults": _runtime_default_snapshot(
                candidate.__defaults__,
                allow_unsupported=allow_unsupported,
            ),
            "kwdefaults": _runtime_default_snapshot(
                candidate.__kwdefaults__,
                allow_unsupported=allow_unsupported,
            ),
            "attributes": _runtime_metadata_snapshot(
                candidate.__dict__,
                allow_unsupported=allow_unsupported,
            ),
            "annotations": _runtime_annotation_snapshot(
                candidate.__annotations__,
                allow_unsupported=allow_unsupported,
            ),
            "globals": globals_snapshot,
        }
        if closure is not None:
            node["closure"] = closure
        nodes[identity] = node
        return identity

    entry = visit(function)
    return {
        "entry": entry,
        "functions": {
            identity: nodes[identity] for identity in sorted(nodes)
        },
    }


def _canonical_code_object(code):
    constants = tuple(
        _canonical_code_object(value)
        if isinstance(value, types.CodeType)
        else value
        for value in code.co_consts
    )
    replacements = {
        "co_consts": constants,
        "co_filename": "<loaded-runtime>",
        "co_firstlineno": 1,
    }
    if hasattr(code, "co_linetable"):
        replacements["co_linetable"] = b""
    return code.replace(**replacements)


def _code_global_names(code):
    names = {
        instruction.argval
        for instruction in dis.get_instructions(code)
        if instruction.opname
        in {"LOAD_GLOBAL", "STORE_GLOBAL", "DELETE_GLOBAL"}
        and isinstance(instruction.argval, str)
    }
    for constant in code.co_consts:
        if isinstance(constant, types.CodeType):
            names.update(_code_global_names(constant))
    return names


def _code_reads_runtime_annotations(code):
    if "__annotations__" in code.co_names:
        return True
    return any(
        _code_reads_runtime_annotations(constant)
        for constant in code.co_consts
        if isinstance(constant, types.CodeType)
    )


def _runtime_json_snapshot(value):
    return _runtime_state_snapshot(value, allow_unsupported=False)


def _runtime_default_snapshot(value, *, allow_unsupported):
    return _runtime_metadata_snapshot(
        value, allow_unsupported=allow_unsupported
    )


def _runtime_annotation_snapshot(value, *, allow_unsupported):
    return _runtime_metadata_snapshot(
        value,
        allow_unsupported=allow_unsupported,
        allow_type_identity=True,
    )


def _runtime_metadata_snapshot(
    value,
    *,
    allow_unsupported,
    allow_type_identity=False,
):
    try:
        return _runtime_state_snapshot(
            value,
            allow_unsupported=allow_unsupported,
            _allow_type_identity=allow_type_identity,
        )
    except _UnsupportedRuntimeState:
        if not allow_unsupported:
            raise
        return {
            "authorized_reference": _stable_runtime_reference(value),
        }


def _runtime_state_snapshot(
    value,
    *,
    allow_unsupported,
    _active=None,
    _allow_type_identity=False,
):
    if _active is None:
        _active = set()
    if value is None or type(value) in {str, bool, int}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("runtime state number must be finite")
        return value
    if type(value) is bytes:
        return {"bytes": value.hex()}
    if isinstance(value, type) and _allow_type_identity:
        return {"runtime_type": _runtime_object_identity(value)}
    if isinstance(value, type):
        if allow_unsupported:
            return {
                "authorized_reference": _stable_runtime_reference(value),
            }
        raise _UnsupportedRuntimeState(
            "executable runtime type state cannot be snapshotted"
        )
    if isinstance(value, types.ModuleType):
        if allow_unsupported:
            return {
                "authorized_reference": _stable_runtime_reference(value),
            }
        raise _UnsupportedRuntimeState(
            "executable runtime module state cannot be snapshotted"
        )
    if isinstance(value, types.GenericAlias):
        if not _allow_type_identity:
            if allow_unsupported:
                return {
                    "authorized_reference": _stable_runtime_reference(value),
                }
            raise _UnsupportedRuntimeState(
                "executable generic type state cannot be snapshotted"
            )
        return {
            "generic_alias": {
                "origin": _runtime_state_snapshot(
                    value.__origin__,
                    allow_unsupported=allow_unsupported,
                    _active=_active,
                    _allow_type_identity=True,
                ),
                "arguments": _runtime_state_snapshot(
                    value.__args__,
                    allow_unsupported=allow_unsupported,
                    _active=_active,
                    _allow_type_identity=True,
                ),
            }
        }
    if isinstance(value, types.UnionType):
        if not _allow_type_identity:
            if allow_unsupported:
                return {
                    "authorized_reference": _stable_runtime_reference(value),
                }
            raise _UnsupportedRuntimeState(
                "executable union type state cannot be snapshotted"
            )
        return {
            "union_type": _runtime_state_snapshot(
                value.__args__,
                allow_unsupported=allow_unsupported,
                _active=_active,
                _allow_type_identity=True,
            )
        }
    if (
        getattr(value, "__module__", None) == "typing"
        and isinstance(getattr(value, "__qualname__", None), str)
    ):
        if not _allow_type_identity:
            if allow_unsupported:
                return {
                    "authorized_reference": _stable_runtime_reference(value),
                }
            raise _UnsupportedRuntimeState(
                "executable typing state cannot be snapshotted"
            )
        arguments = getattr(value, "__args__", ())
        snapshot = {
            "identity": _runtime_object_identity(value),
        }
        if arguments:
            snapshot["arguments"] = _runtime_state_snapshot(
                arguments,
                allow_unsupported=allow_unsupported,
                _active=_active,
                _allow_type_identity=True,
            )
        return {"typing_object": snapshot}
    value_type = type(value)
    if value_type in {tuple, list, dict, set, frozenset}:
        identity = id(value)
        if identity in _active:
            raise _CyclicContainerError(
                "runtime state contains a cyclic container"
            )
        _active.add(identity)
        try:
            if value_type is tuple:
                return {
                    "tuple": [
                        _runtime_state_snapshot(
                            item,
                            allow_unsupported=allow_unsupported,
                            _active=_active,
                            _allow_type_identity=_allow_type_identity,
                        )
                        for item in value
                    ]
                }
            if value_type is list:
                return {
                    "list": [
                        _runtime_state_snapshot(
                            item,
                            allow_unsupported=allow_unsupported,
                            _active=_active,
                            _allow_type_identity=_allow_type_identity,
                        )
                        for item in value
                    ]
                }
            if value_type is dict:
                keys = list(value)
                if any(type(key) is not str for key in keys):
                    raise _UnsupportedRuntimeState(
                        "runtime state keys must be strings"
                    )
                return {
                    "dict": {
                        key: _runtime_state_snapshot(
                            value[key],
                            allow_unsupported=allow_unsupported,
                            _active=_active,
                            _allow_type_identity=_allow_type_identity,
                        )
                        for key in sorted(keys)
                    }
                }
            items = [
                _runtime_state_snapshot(
                    item,
                    allow_unsupported=allow_unsupported,
                    _active=_active,
                    _allow_type_identity=_allow_type_identity,
                )
                for item in value
            ]
            return {
                value_type.__name__: sorted(
                    items,
                    key=_canonical_runtime_bytes,
                )
            }
        finally:
            _active.remove(identity)
    if allow_unsupported:
        return {
            "authorized_reference": _stable_runtime_reference(value),
        }
    raise _UnsupportedRuntimeState(
        "runtime state cannot be snapshotted"
    )


def _runtime_object_identity(value):
    module = getattr(value, "__module__", None)
    qualname = getattr(value, "__qualname__", None)
    if isinstance(module, str) and isinstance(qualname, str):
        return f"{module}.{qualname}"
    raise _UnsupportedRuntimeState(
        "runtime object lacks a stable identity"
    )


def _stable_runtime_reference(value):
    if isinstance(value, types.ModuleType):
        return {"kind": "module", "identity": value.__name__}
    try:
        identity = _runtime_object_identity(value)
    except _UnsupportedRuntimeState:
        value_type = type(value)
        identity = (
            f"{value_type.__module__}.{value_type.__qualname__}"
        )
    return {"kind": "authorized", "identity": identity}


def _canonical_runtime_bytes(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _renderer_dependency_contract(renderer):
    dependencies = getattr(renderer, "publication_dependencies", ())
    if dependencies is None:
        return []
    if not isinstance(dependencies, Sequence) or isinstance(
        dependencies, (str, bytes, bytearray)
    ):
        raise ValueError(
            "report renderer publication dependencies must be a sequence"
        )
    pinned = {}
    for dependency in dependencies:
        identity, digest = _pin_renderer_dependency(dependency)
        if identity in pinned and pinned[identity] != digest:
            raise ValueError(
                "report renderer publication dependency identities "
                "must be unique"
            )
        pinned[identity] = digest
    return [
        {"identity": identity, "sha256": pinned[identity]}
        for identity in sorted(pinned)
    ]


def _pin_renderer_dependency(dependency):
    if isinstance(dependency, Mapping):
        if set(dependency) == {"identity", "sha256"}:
            identity = dependency.get("identity")
            digest = dependency.get("sha256")
            if (
                not isinstance(identity, str)
                or not identity.strip()
                or not _is_sha256(digest)
            ):
                raise ValueError(
                    "pinned report renderer dependency is invalid"
                )
            return identity.strip(), digest
        if set(dependency) == {"identity", "revision"}:
            return _revision_only_dependency(dependency)
        if set(dependency) == {"identity", "object", "revision"}:
            identity, revision = _dependency_identity_revision(
                dependency
            )
            runtime = _dependency_runtime_fingerprint(
                dependency["object"],
                allow_unsupported=True,
            )
            return identity, _hash_bytes(
                _canonical_runtime_bytes(
                    {
                        "publication_revision": revision,
                        "runtime_sha256": runtime,
                    }
                )
            )
        raise ValueError(
            "pinned report renderer dependency must contain "
            "identity and sha256, identity and revision, or "
            "identity, object, and revision"
        )
    if isinstance(dependency, Path):
        raise ValueError(
            "report renderer publication dependency must be a loaded "
            "Python object, not a path"
        )
    if inspect.isfunction(dependency) or isinstance(
        dependency, types.ModuleType
    ):
        identity = _dependency_object_identity(dependency)
        return identity, _dependency_runtime_fingerprint(
            dependency,
            allow_unsupported=False,
        )
    if not isinstance(dependency, str) or not dependency.strip():
        raise ValueError("report renderer publication dependency is invalid")
    value = dependency.strip()
    if _is_sha256(value):
        return value, value
    if Path(value).is_file():
        raise ValueError(
            "report renderer publication dependency must be a loaded "
            "Python object, not a path"
        )
    try:
        loaded = importlib.import_module(value)
    except (ImportError, AttributeError, ValueError) as error:
        raise ValueError(
            "report renderer publication dependency cannot be resolved"
        ) from error
    return value, _dependency_runtime_fingerprint(
        loaded,
        allow_unsupported=False,
    )


def _revision_only_dependency(dependency):
    identity, revision = _dependency_identity_revision(dependency)
    return identity, _hash_bytes(
        _canonical_runtime_bytes(
            {"publication_revision": revision}
        )
    )


def _dependency_identity_revision(dependency):
    identity = dependency.get("identity")
    revision = dependency.get("revision")
    if (
        not isinstance(identity, str)
        or not identity.strip()
        or not isinstance(revision, str)
        or not revision.strip()
        or len(revision.strip()) > 512
        or any(ord(character) < 32 for character in revision.strip())
    ):
        raise ValueError(
            "report renderer dependency revision is invalid"
        )
    return identity.strip(), revision.strip()


def _dependency_object_identity(dependency):
    if isinstance(dependency, types.ModuleType):
        return dependency.__name__
    return _runtime_object_identity(dependency)


def _dependency_runtime_fingerprint(
    dependency,
    *,
    allow_unsupported,
):
    if inspect.isfunction(dependency):
        payload = {
            "kind": "python_function",
            "runtime": _python_function_graph(
                dependency,
                allow_unsupported=allow_unsupported,
            ),
        }
    elif isinstance(dependency, types.ModuleType):
        payload = _python_module_snapshot(
            dependency,
            allow_unsupported=allow_unsupported,
        )
    elif allow_unsupported:
        payload = {
            "kind": "authorized_object",
            "identity": _stable_runtime_reference(dependency),
        }
    else:
        raise ValueError(
            "unsupported report renderer dependency requires an "
            "explicit deterministic dependency revision"
        )
    return _hash_bytes(_canonical_runtime_bytes(payload))


def _python_module_snapshot(module, *, allow_unsupported):
    functions = {}
    classes = {}
    constants = {}
    for name, value in sorted(vars(module).items()):
        if (
            inspect.isfunction(value)
            and getattr(value, "__module__", None) == module.__name__
        ):
            functions[name] = _python_function_graph(
                value,
                allow_unsupported=allow_unsupported,
            )
            continue
        if (
            inspect.isclass(value)
            and getattr(value, "__module__", None) == module.__name__
        ):
            methods = {}
            for method_name, method in sorted(vars(value).items()):
                if inspect.isfunction(method):
                    methods[method_name] = _python_function_graph(
                        method,
                        allow_unsupported=allow_unsupported,
                    )
            classes[name] = methods
            continue
        if name.isupper():
            try:
                constants[name] = _runtime_json_snapshot(value)
            except _UnsupportedRuntimeState:
                if not allow_unsupported:
                    raise ValueError(
                        "unsupported report renderer dependency state "
                        "requires an explicit deterministic dependency "
                        "revision"
                    )
                constants[name] = {
                    "authorized_reference": _stable_runtime_reference(
                        value
                    )
                }
    return {
        "kind": "python_module",
        "identity": module.__name__,
        "functions": functions,
        "classes": classes,
        "constants": constants,
    }

def _is_sha256(value):
    return bool(
        isinstance(value, str)
        and re.fullmatch(r"sha256:[0-9a-f]{64}", value)
    )


def _validate_completed_build(
    root, *, build_key, input_contract, game_ids
):
    root = Path(root)
    _reject_symlinks(root)
    try:
        marker = read_strict_json(
            root / _BUILD_MARKER, label="publication build marker"
        )
    except (OSError, UnicodeError, ValueError) as error:
        raise FileExistsError(
            "existing publication build is incomplete or invalid"
        ) from error
    if (
        set(marker)
        != {
            "schema_version",
            "build_key",
            "inputs",
            "artifact_checksums",
        }
        or marker.get("schema_version") != _BUILD_SCHEMA_VERSION
        or marker.get("build_key") != build_key
        or marker.get("inputs") != input_contract
    ):
        raise FileExistsError(
            "existing publication build is incomplete or invalid"
        )
    declared = marker.get("artifact_checksums")
    if not isinstance(declared, dict) or declared != _tree_checksums(
        root, excluded_root_names={_BUILD_MARKER}
    ):
        raise FileExistsError(
            "existing publication build is incomplete or invalid"
        )
    required = (
        root / "final-snapshot.json",
        root / "final-review.md",
        root / "v2-prospective-supplement.md",
        root / "pipeline-run.json",
        root / "derived" / "analysis-packet.json",
        root / "derived" / "analysis-packet.md",
        root / "v2-input" / "manifest.json",
        root / "sources" / "runtime" / "fitted-artifact.json",
        root / "sources" / "runtime" / "config-snapshot.yaml",
        *(root / "sources" / "v1" / f"{game_id}.json" for game_id in game_ids),
    )
    if any(not path.is_file() for path in required):
        raise FileExistsError(
            "existing publication build is incomplete or invalid"
        )


def _v1_capture_paths(source_root, game_ids, *, allow_missing=False):
    source = Path(source_root).absolute()
    _reject_symlinks(source)
    result = {}
    for game_id in game_ids:
        candidates = [
            source / f"{game_id}.json",
            *source.glob(f"*/{game_id}.json"),
        ]
        existing = [path for path in candidates if path.is_file()]
        if not existing and allow_missing:
            continue
        if len(existing) != 1:
            raise ValueError(
                f"{game_id}: V1 capture is no longer uniquely available"
            )
        result[game_id] = existing[0]
    return result


def _tree_checksums(root, *, excluded_root_names=frozenset()):
    root = Path(root)
    _reject_symlinks(root)
    checksums = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if len(relative.parts) == 1 and relative.name in excluded_root_names:
            continue
        checksums[relative.as_posix()] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    return checksums


def _hash_file(path):
    path = Path(path)
    _reject_symlinks(path)
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _hash_json(value):
    return "sha256:" + hashlib.sha256(
        canonical_json_bytes(value)
    ).hexdigest()


def _validate_staging_markers(root):
    root = Path(root)
    allowed = root / "v2-input" / "SHA256SUMS"
    markers = [path for path in root.rglob("*") if path.name in _PUBLICATION_MARKERS]
    if any(path != allowed for path in markers):
        raise ValueError("staging artifacts must not contain publication markers")
    _validate_nested_bundle_checksum(root)


def _validate_nested_bundle_checksum(root, *, required=False):
    bundle = Path(root) / "v2-input"
    marker = bundle / "SHA256SUMS"
    if not marker.exists():
        if required:
            raise ValueError("frozen bundle checksum marker is missing")
        return
    if not marker.is_file():
        raise ValueError("frozen bundle checksum marker is invalid")
    declared = {}
    for line in marker.read_text(encoding="ascii").splitlines():
        digest, name = line.split("  ", 1)
        if (
            not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json", name)
            or name in declared
        ):
            raise ValueError("frozen bundle checksum marker is invalid")
        declared[name] = digest
    actual = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in bundle.iterdir()
        if path.is_file() and path.name != "SHA256SUMS"
    }
    if declared != actual:
        raise ValueError("frozen bundle checksum marker does not match bundle")


def _packet_game_ids(packet):
    games = packet.get("confirmed_lineups")
    if not isinstance(games, dict) or not all(isinstance(key, str) for key in games):
        raise ValueError("analysis packet confirmed lineups are invalid")
    return games


def _publication_game_identities(
    snapshot_path, *, expected_game_ids
):
    snapshot = read_strict_json(
        Path(snapshot_path), label="final snapshot"
    )
    games = snapshot.get("games")
    if not isinstance(games, list) or not games:
        raise ValueError(
            "publication requires scheduled first pitches"
        )
    identities = []
    seen = set()
    for game in games:
        if not isinstance(game, dict):
            raise ValueError("final snapshot game is invalid")
        game_id = game.get("game_id")
        away_team_id = game.get("away_team_id")
        home_team_id = game.get("home_team_id")
        if (
            not isinstance(game_id, str)
            or not isinstance(away_team_id, str)
            or not away_team_id
            or not isinstance(home_team_id, str)
            or not home_team_id
            or game_id in seen
        ):
            raise ValueError("final snapshot game identity is invalid")
        try:
            first_pitch = datetime.fromisoformat(
                str(game["scheduled_first_pitch"])
            )
        except (KeyError, ValueError) as error:
            raise ValueError(
                "publication requires scheduled first pitches"
            ) from error
        if first_pitch.utcoffset() is None:
            raise ValueError(
                "publication first pitch must be timezone-aware"
            )
        seen.add(game_id)
        identities.append(
            {
                "game_id": game_id,
                "away_team_id": away_team_id,
                "home_team_id": home_team_id,
                "scheduled_first_pitch": first_pitch.isoformat(),
            }
        )
    if seen != set(expected_game_ids):
        raise ValueError(
            "final snapshot games do not match analysis packet"
        )
    return tuple(identities)


def _validate_publication_time(value, first_pitches):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(
            "publication clock must return an aware datetime"
        )
    if any(value >= first_pitch for first_pitch in first_pitches):
        raise ValueError(
            "publication time must be strictly before first pitch"
        )


def _validate_run_payload(payload, options):
    if payload.get("schema_version") != "pregame-pipeline-run.v1":
        raise ValueError("pipeline run schema is invalid")
    if payload.get("run_id") != options.run_id or payload.get("game_date") != options.game_date.isoformat():
        raise ValueError("pipeline run identity is invalid")
    if payload.get("status") not in {"complete", "v1_input_required"}:
        raise ValueError("pipeline run is not publishable")
    parity = payload.get("parity")
    if not isinstance(parity, dict) or parity.get("status") not in {"passed", "not_required"}:
        raise ValueError("pipeline run parity is not eligible for publication")
    counts = payload.get("counts")
    if not isinstance(counts, dict) or counts.get("blocked", 0) or counts.get("partial", 0):
        raise ValueError("pipeline run contains blocked games")


def _validate_options(options):
    if not isinstance(options, PublishOptions):
        raise TypeError("options must be PublishOptions")
    root = _repository_root(options.repository_root)
    _validate_date(options.game_date)
    _validate_run_id(options.run_id)
    if not callable(options.clock):
        raise ValueError("publication clock must be callable")
    if options.report_renderer is not None:
        if not callable(options.report_renderer):
            raise ValueError("report renderer must be callable")
        _report_renderer_contract(options.report_renderer)
    for label, path in (
        ("V1 root", options.v1_root),
        ("fitted artifact", options.fitted_path),
        ("configuration", options.config_path),
    ):
        candidate = Path(path).absolute()
        expected = candidate.is_dir() if label == "V1 root" else candidate.is_file()
        if candidate.is_symlink() or not expected:
            raise ValueError(f"{label} must be a real existing path")
    return root


def _repository_root(value):
    root = Path(value).absolute()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("repository root must be a real directory")
    return root.resolve(strict=True)


def _validate_date(value):
    if type(value) is not date or date.fromisoformat(value.isoformat()) != value:
        raise ValueError("game_date must be a canonical date")


def _validate_run_id(value):
    if not isinstance(value, str) or not _SAFE_RUN_ID.fullmatch(value):
        raise ValueError("unsafe run_id")


def _reject_symlinks(root):
    root = Path(root)
    try:
        mode = os.lstat(root).st_mode
    except OSError as error:
        raise ValueError(f"staging artifact is unavailable: {root}") from error
    if stat.S_ISLNK(mode):
        raise ValueError("symlink is not allowed in publication artifacts")
    if stat.S_ISREG(mode):
        return
    if not stat.S_ISDIR(mode):
        raise ValueError("publication artifacts must be regular files or directories")
    for path in root.rglob("*"):
        mode = os.lstat(path).st_mode
        if stat.S_ISLNK(mode):
            raise ValueError("symlink is not allowed in publication artifacts")
        if not stat.S_ISREG(mode) and not stat.S_ISDIR(mode):
            raise ValueError("publication artifacts must be regular files or directories")


def _fsync_tree(root):
    root = Path(root)
    _reject_symlinks(root)
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_file():
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
        elif path.is_dir():
            _fsync_directory(path)
    _fsync_directory(root)


def _fsync_directory(path):
    descriptor = os.open(Path(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
