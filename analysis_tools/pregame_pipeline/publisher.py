"""Immutable publication for confirmed-lineup pregame runs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any

from analysis_tools.model_v2.live_pipeline import project_live_slate
from analysis_tools.model_v2.live_report import render_live_slate_report

from .orchestrator import PipelineRun
from .prepared_cache import atomic_replace, canonical_json_bytes, read_strict_json
from .v1_adapter import load_v1_root


_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PUBLICATION_MARKERS = frozenset({"FINALIZED", "SHA256SUMS"})


@dataclass(frozen=True)
class PublishedRun:
    root: Path
    run_id: str
    checksums: dict[str, str]


@dataclass(frozen=True)
class PublishOptions:
    repository_root: Path
    game_date: date
    run_id: str
    v1_root: Path
    fitted_path: Path
    config_path: Path


class V1InputRequiredError(ValueError):
    """A final publication cannot replace a missing V1 production pick."""

    def __init__(self, analysis_packet: Path, missing_game_ids: tuple[str, ...]):
        super().__init__("validated V1 input is required")
        self.analysis_packet = analysis_packet
        self.missing_game_ids = missing_game_ids


def _checksums_for(root):
    root = Path(root)
    _reject_symlinks(root)
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name not in _PUBLICATION_MARKERS
    }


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


def publish_day(options: PublishOptions) -> PublishedRun:
    """Publish one already-finalized frozen run after binding all V1 inputs."""

    root = _validate_options(options)
    source = (
        root / "cache" / "pregame" / options.game_date.isoformat()
        / "staging" / options.run_id
    )
    _reject_symlinks(source)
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
    v1_inputs = load_v1_root(
        options.v1_root,
        game_ids=game_ids,
        frozen_input_hash=frozen_hash,
    )
    if v1_inputs.missing_game_ids:
        raise V1InputRequiredError(analysis_packet_path, v1_inputs.missing_game_ids)

    build_root = source.parent / (
        f"publish-{options.run_id}-{_v1_capture_key(options.v1_root, game_ids)}"
    )
    if build_root.exists():
        _reject_symlinks(build_root)
        run = _published_pipeline_run(build_root, options, run_payload)
        return publish_run(run, repository_root=root)
    try:
        _build_publication_staging(
            source=source,
            build_root=build_root,
            options=options,
            packet=packet,
            game_ids=game_ids,
        )
        run = _published_pipeline_run(build_root, options, run_payload)
        return publish_run(run, repository_root=root)
    except Exception:
        # The incomplete build is forensic input; publication never cleans it up.
        raise


def publish_run(run: PipelineRun, *, repository_root) -> PublishedRun:
    """Atomically publish a complete staging tree exactly once."""

    if not isinstance(run, PipelineRun):
        raise TypeError("run must be PipelineRun")
    root = _repository_root(repository_root)
    _validate_date(run.game_date)
    _validate_run_id(run.run_id)
    staging = Path(run.staging_root)
    _reject_symlinks(staging)
    _validate_staging_markers(staging)

    destination = root / "data" / "pregame" / run.game_date.isoformat()
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    _reject_symlinks(parent)
    temporary = parent / f".{run.game_date.isoformat()}.{run.run_id}.tmp"
    if temporary.exists():
        raise FileExistsError(f"staging publication exists: {temporary}")
    shutil.copytree(staging, temporary, symlinks=False)
    checksums = _checksums_for(temporary)
    atomic_replace(temporary / "SHA256SUMS", _checksum_bytes(checksums))
    atomic_replace(
        temporary / "FINALIZED",
        canonical_json_bytes(
            {
                "schema_version": "pregame-final-marker.v1",
                "run_id": run.run_id,
                "game_date": run.game_date.isoformat(),
            }
        ),
    )
    _fsync_tree(temporary)
    if destination.exists():
        if verify_checksums(destination) and _checksums_for(destination) == checksums:
            shutil.rmtree(temporary)
            return PublishedRun(destination, run.run_id, checksums)
        raise FileExistsError("immutable FINAL output differs")
    os.rename(temporary, destination)
    _fsync_directory(parent)
    return PublishedRun(destination, run.run_id, checksums)


def _build_publication_staging(*, source, build_root, options, packet, game_ids):
    build_root.mkdir(parents=True)
    _copy_v2_input(source / "v2-input", build_root / "v2-input")
    _copy_tree(source / "analysis-packet.json", build_root / "derived" / "analysis-packet.json")
    _copy_tree(source / "analysis-packet.md", build_root / "derived" / "analysis-packet.md")
    _copy_tree(source / "pipeline-run.json", build_root / "pipeline-run.json")
    _copy_tree(
        source / "v2-input" / "final-snapshot.json",
        build_root / "final-snapshot.json",
    )
    v1_root = build_root / "sources" / "v1"
    _copy_validated_v1(options.v1_root, v1_root, game_ids)
    v2_result = project_live_slate(
        manifest_path=build_root / "v2-input" / "manifest.json",
        fitted_path=options.fitted_path,
        config_path=options.config_path,
        repository_root=options.repository_root,
        mode="prospective",
        output_root=build_root / "derived" / "v2-output",
        report_root=build_root / "derived" / "v2-reports",
        v1_root=v1_root,
        shadow_start_path=None,
    )
    if int(v2_result.get("blocked", 0)):
        raise ValueError("validated V1 publication V2 projection blocked")
    supplement = render_live_slate_report(v2_result)
    atomic_replace(
        build_root / "v2-prospective-supplement.md", supplement.encode("utf-8")
    )
    review = _final_review(packet, v1_root, game_ids, supplement)
    atomic_replace(build_root / "final-review.md", review.encode("utf-8"))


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


def _copy_validated_v1(source_root, destination, game_ids):
    source = Path(source_root).absolute()
    _reject_symlinks(source)
    destination.mkdir(parents=True)
    for game_id in game_ids:
        candidates = [source / f"{game_id}.json", *source.glob(f"*/{game_id}.json")]
        existing = [path for path in candidates if path.is_file()]
        if len(existing) != 1:
            raise ValueError(f"{game_id}: V1 capture is no longer uniquely available")
        shutil.copy2(existing[0], destination / f"{game_id}.json")


def _v1_capture_key(source_root, game_ids):
    source = Path(source_root).absolute()
    _reject_symlinks(source)
    digests = {}
    for game_id in game_ids:
        candidates = [source / f"{game_id}.json", *source.glob(f"*/{game_id}.json")]
        existing = [path for path in candidates if path.is_file()]
        if len(existing) != 1:
            raise ValueError(f"{game_id}: V1 capture is no longer uniquely available")
        digests[game_id] = hashlib.sha256(existing[0].read_bytes()).hexdigest()
    return hashlib.sha256(canonical_json_bytes(digests)).hexdigest()[:20]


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
    shutil.copytree(
        source,
        destination,
        ignore=shutil.ignore_patterns("SHA256SUMS"),
    )
    payloads = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in destination.iterdir()
        if path.is_file()
    }
    atomic_replace(destination / "SHA256SUMS", _checksum_bytes(payloads))


def _validate_staging_markers(root):
    root = Path(root)
    allowed = root / "v2-input" / "SHA256SUMS"
    markers = [path for path in root.rglob("*") if path.name in _PUBLICATION_MARKERS]
    if any(path != allowed for path in markers):
        raise ValueError("staging artifacts must not contain publication markers")
    _validate_nested_bundle_checksum(root)


def _validate_nested_bundle_checksum(root):
    bundle = Path(root) / "v2-input"
    marker = bundle / "SHA256SUMS"
    if not marker.exists():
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
