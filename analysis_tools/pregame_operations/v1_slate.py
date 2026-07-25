"""Materialize one authoritative V1 slate as validated per-game captures."""

from __future__ import annotations

from collections.abc import Mapping
import ctypes
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import errno
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys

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
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_RFC3339 = re.compile(
    r"\d{4}-\d{2}-\d{2}T"
    r"\d{2}:\d{2}:\d{2}(?:\.\d{6})?"
    r"[+-]\d{2}:\d{2}"
)
_SIDE_PRIORITY_PRODUCTS = {
    "full_game_side",
    "moneyline",
    "side",
}
_FIRST_FIVE_PRIORITY_PRODUCTS = {
    "first_five",
    "first_five_side",
}
_RUN_LINE_PRIORITY_PRODUCTS = {
    "full_game_handicap",
    "run_line",
}
_TOTAL_PRIORITY_PRODUCTS = {"first_five_total", "full_game_total"}
_PRIORITY_PRODUCTS = (
    _SIDE_PRIORITY_PRODUCTS
    | _FIRST_FIVE_PRIORITY_PRODUCTS
    | _RUN_LINE_PRIORITY_PRODUCTS
    | _TOTAL_PRIORITY_PRODUCTS
)
_RENAME_EXCL = 0x00000004
_RENAME_NOREPLACE = 0x00000001
V1_ARTIFACT_STORE_REVISION = (
    "sha256:706ed98b3d0accb58738756169e5e4a23062993c6db5775c5fa7f57e2c0819bc"
)


@dataclass(frozen=True)
class RecoveryReference:
    """Descriptor-anchored identity for content intentionally left in place."""

    parent_identity: tuple[int, int]
    entry_name: str
    entry_identity: tuple[int, int]
    path: Path | None = None

    def __str__(self):
        if self.path is not None:
            return os.fspath(self.path)
        parent_device, parent_inode = self.parent_identity
        entry_device, entry_inode = self.entry_identity
        return (
            "<descriptor-anchored recovery reference "
            f"parent={parent_device}:{parent_inode} "
            f"entry={self.entry_name!r} "
            f"inode={entry_device}:{entry_inode}>"
        )


@dataclass(frozen=True)
class _RecoveryReport:
    message: str
    references: tuple[RecoveryReference, ...]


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


def v1_slate_freeze_hash(payload):
    """Hash the complete canonical one-shot slate without dropping fields."""

    if not isinstance(payload, Mapping):
        raise ValueError("V1 slate must be an object")
    _validate_finite_json(payload)
    return canonical_json_hash(payload)


def build_v1_captures(payload, binding, *, stored_at):
    slate = validate_v1_slate(payload, binding)
    generated = _kst_timestamp(
        slate["generated_at"], "V1 slate generated_at"
    )
    stored = _kst_timestamp(stored_at, "V1 capture stored_at")
    if stored < generated:
        raise ValueError("V1 capture stored_at cannot be before generated_at")
    for game_id, value in binding.items():
        identity = _binding_identity(value, game_id)
        first_pitch = _kst_timestamp(
            identity["scheduled_first_pitch"],
            f"{game_id}: scheduled first pitch",
        )
        if stored >= first_pitch:
            raise ValueError(
                "V1 capture stored_at must be before every first pitch"
            )
    artifacts = []
    for row in sorted(slate["games"], key=lambda item: item["game_id"]):
        game_id = row["game_id"]
        identity = _binding_identity(binding[game_id], game_id)
        artifact = _capture(row, slate, identity, stored_at)
        validate_v1_binding(
            artifact,
            game_identity=identity,
            frozen_input_hash=identity["frozen_input_hash"],
        )
        artifacts.append(artifact)
    return tuple(artifacts)


def materialize_v1_captures(payload, binding, output, *, stored_at):
    artifacts = build_v1_captures(
        payload,
        binding,
        stored_at=stored_at,
    )
    root = Path(output)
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
        )
        if product not in _PRIORITY_PRODUCTS:
            raise ValueError("unsupported V1 priority product")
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
        selected_team = None
        if product in (
            _SIDE_PRIORITY_PRODUCTS | _FIRST_FIVE_PRIORITY_PRODUCTS
        ):
            selected_team = _winner_priority_team(selection, teams)
            expected_team = (
                first_five
                if product in {"first_five", "first_five_side"}
                else side
            )
            if selected_team != expected_team:
                raise ValueError("opposite winning sides in priority")
        elif product in _RUN_LINE_PRIORITY_PRODUCTS:
            selected_team, selected_line = _run_line_priority(
                selection, teams
            )
            if selected_team != run_line_team:
                raise ValueError("opposite winning sides in priority")
            if selected_line != float(line):
                raise ValueError("V1 priority run line mismatch")
        else:
            _total_priority(selection)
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


def _capture(row, slate, identity, stored_at):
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
            "stored_at": stored_at,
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
    root = Path(os.path.abspath(os.fspath(root)))
    if root.name in {"", ".", ".."}:
        raise ValueError("V1 capture root must name a directory")
    root.parent.mkdir(parents=True, exist_ok=True)
    parent_fd = os.open(
        root.parent,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    staging_fd = -1
    staging_name = None
    staging_identity = None
    published = False
    try:
        _verify_parent_path(parent_fd, root.parent)
        parent_opened = os.fstat(parent_fd)
        parent_identity = (parent_opened.st_dev, parent_opened.st_ino)
        if _entry_exists(parent_fd, root.name):
            raise FileExistsError(
                f"V1 capture root already exists: {root}"
            )
        staging_name = _create_staging_directory(parent_fd, root.name)
        staging_fd = os.open(
            staging_name,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_fd,
        )
        opened = os.fstat(staging_fd)
        if not stat.S_ISDIR(opened.st_mode):
            raise OSError("V1 staging path is not a directory")
        staging_identity = (opened.st_dev, opened.st_ino)
        for artifact in artifacts:
            write_v1_capture(
                Path(f"{artifact['game_id']}.json"),
                artifact,
                root_fd=staging_fd,
            )
        os.fsync(staging_fd)
        _verify_publish_paths(
            parent_fd, root.parent, staging_name, staging_identity
        )
        _atomic_noreplace_directory(
            parent_fd,
            staging_fd,
            root.parent,
            parent_identity,
            staging_name,
            staging_identity,
            root.name,
        )
        published = True
    finally:
        active_error = sys.exception()
        cleanup_report = None
        if (
            not published
            and staging_name is not None
            and staging_identity is not None
        ):
            try:
                cleanup_report = _remove_owned_staging(
                    parent_fd,
                    staging_fd,
                    root.parent,
                    staging_name,
                    staging_identity,
                )
            except OSError as cleanup_error:
                reference = _recovery_reference(
                    parent_fd,
                    root.parent,
                    staging_name,
                    staging_identity,
                )
                cleanup_report = _RecoveryReport(
                    "V1 staging cleanup failed unexpectedly; "
                    f"recovery reference: {reference}; "
                    f"error: {cleanup_error}",
                    (reference,),
                )
        if staging_fd >= 0:
            os.close(staging_fd)
        os.close(parent_fd)
        if cleanup_report is not None:
            if active_error is None:
                raise _publication_error(
                    cleanup_report.message,
                    cleanup_report.references,
                )
            active_error.add_note(cleanup_report.message)
            _attach_recovery_references(
                active_error, cleanup_report.references
            )


def _entry_exists(directory_fd, name):
    try:
        os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _create_staging_directory(parent_fd, destination_name):
    for _attempt in range(32):
        name = (
            f".{destination_name}.{secrets.token_hex(16)}.staging"
        )
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            continue
        return name
    raise FileExistsError("cannot allocate private V1 staging directory")


def _verify_parent_path(parent_fd, parent):
    opened = os.fstat(parent_fd)
    try:
        lexical = os.stat(parent, follow_symlinks=False)
    except FileNotFoundError as error:
        raise OSError("V1 publication parent directory changed") from error
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(lexical.st_mode)
        or (opened.st_dev, opened.st_ino)
        != (lexical.st_dev, lexical.st_ino)
    ):
        raise OSError("V1 publication parent directory changed")


def _verify_publish_paths(
    parent_fd, parent, staging_name, staging_identity
):
    _verify_parent_path(parent_fd, parent)
    try:
        named = os.stat(
            staging_name, dir_fd=parent_fd, follow_symlinks=False
        )
    except FileNotFoundError as error:
        raise OSError("V1 staging directory changed") from error
    if (
        not stat.S_ISDIR(named.st_mode)
        or (named.st_dev, named.st_ino) != staging_identity
    ):
        raise OSError("V1 staging directory changed")


def _named_directory_identity(parent_fd, name, changed_message):
    try:
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError as error:
        raise OSError(changed_message) from error
    if not stat.S_ISDIR(named.st_mode):
        raise OSError(changed_message)
    return named.st_dev, named.st_ino


def _atomic_noreplace_directory(
    parent_fd,
    staging_fd,
    parent,
    parent_identity,
    staging_name,
    staging_identity,
    destination_name,
):
    _verify_parent_path(parent_fd, parent)
    if _descriptor_identity(parent_fd) != parent_identity:
        raise OSError("V1 publication parent directory changed")
    if _descriptor_identity(staging_fd) != staging_identity:
        raise OSError("V1 staging directory descriptor changed")
    if (
        _named_directory_identity(
            parent_fd, staging_name, "V1 staging directory changed"
        )
        != staging_identity
    ):
        raise OSError("V1 staging directory changed")

    try:
        _native_noreplace_directory(
            parent_fd, staging_name, destination_name
        )
    except FileExistsError as error:
        raise FileExistsError(
            error.errno,
            f"V1 capture root already exists: "
            f"{Path(parent) / destination_name}",
        ) from error
    _verify_promoted_directory(
        parent_fd,
        parent,
        destination_name,
        staging_identity,
        "published V1 capture root changed",
    )
    os.fsync(parent_fd)
    _before_final_destination_check(
        parent_fd,
        destination_name,
        staging_identity,
    )
    _verify_final_destination(
        parent_fd,
        parent,
        parent_identity,
        destination_name,
        staging_identity,
    )


def _before_final_destination_check(
    parent_fd, destination_name, expected_identity
):
    """Test seam before final returned-path ownership verification."""


def _before_returned_destination_open(
    parent_fd, returned_path, expected_identity
):
    """Test seam immediately before the success-linearizing path open."""


def _verify_final_destination(
    parent_fd,
    parent,
    parent_identity,
    destination_name,
    expected_identity,
):
    """Linearize success on one open of the complete returned pathname.

    Success means that this final path resolution opens the expected owned
    capture directory inode. The parent pathname and inode may have changed
    before this syscall if the complete returned path still resolves to that
    exact leaf. Cross-platform pathname APIs cannot atomically freeze both
    ancestry and leaf identity beyond this observation.
    """

    try:
        _verify_parent_path(parent_fd, parent)
        if _descriptor_identity(parent_fd) != parent_identity:
            raise OSError("V1 publication parent directory changed")
    except OSError as error:
        recovery = _quarantine_entry(
            parent_fd,
            parent,
            destination_name,
            expected_identity,
        )
        raise _publication_error(
            f"{error}; published content recovery reference: {recovery}",
            (recovery,),
        ) from error

    returned_path = Path(parent) / destination_name
    _before_returned_destination_open(
        parent_fd,
        returned_path,
        expected_identity,
    )
    destination_fd = -1
    try:
        destination_fd = os.open(
            returned_path,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(destination_fd)
    except OSError as error:
        references = _final_check_recovery_references(
            parent_fd,
            parent,
            destination_name,
            expected_identity,
        )
        raise _publication_error(
            "published V1 capture root changed at final check; "
            f"owned staging recovery reference: {references[-1]}",
            references,
        ) from error
    finally:
        if destination_fd >= 0:
            os.close(destination_fd)

    destination_identity = (opened.st_dev, opened.st_ino)
    if (
        stat.S_ISDIR(opened.st_mode)
        and destination_identity == expected_identity
    ):
        return

    references = _final_check_recovery_references(
        parent_fd,
        parent,
        destination_name,
        expected_identity,
    )
    raise _publication_error(
        "published V1 capture root changed at final check; "
        f"owned staging recovery reference: {references[-1]}",
        references,
    )


def _final_check_recovery_references(
    parent_fd,
    parent,
    destination_name,
    expected_identity,
):
    try:
        current_identity = _named_directory_identity(
            parent_fd,
            destination_name,
            "published V1 capture root changed at final check",
        )
    except OSError:
        return (
            _find_identity_reference(
                parent_fd, parent, expected_identity
            ),
        )

    if current_identity == expected_identity:
        return (
            _recovery_reference(
                parent_fd,
                parent,
                destination_name,
                expected_identity,
            ),
        )

    references = []
    try:
        references.append(
            _quarantine_entry(
                parent_fd,
                parent,
                destination_name,
                current_identity,
            )
        )
    except OSError as error:
        references.extend(
            getattr(error, "recovery_references", ())
        )
    references.append(
        _find_identity_reference(
            parent_fd,
            parent,
            expected_identity,
        )
    )
    return tuple(references)


def _native_noreplace_directory(parent_fd, source_name, destination_name):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        try:
            rename = libc.renameatx_np
        except AttributeError as error:
            raise OSError(
                errno.ENOTSUP,
                "atomic no-replace directory rename is unsupported",
            ) from error
        rename.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        rename.restype = ctypes.c_int
        ctypes.set_errno(0)
        result = rename(
            parent_fd,
            os.fsencode(source_name),
            parent_fd,
            os.fsencode(destination_name),
            _RENAME_EXCL,
        )
    elif sys.platform.startswith("linux"):
        try:
            rename = libc.renameat2
        except AttributeError as error:
            raise OSError(
                errno.ENOTSUP,
                "atomic no-replace directory rename is unsupported",
            ) from error
        rename.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        rename.restype = ctypes.c_int
        ctypes.set_errno(0)
        result = rename(
            parent_fd,
            os.fsencode(source_name),
            parent_fd,
            os.fsencode(destination_name),
            _RENAME_NOREPLACE,
        )
    else:
        raise OSError(
            errno.ENOTSUP,
            "atomic no-replace directory rename is unsupported",
        )
    if result == 0:
        return
    error_number = ctypes.get_errno()
    if error_number in {errno.EEXIST, errno.ENOTEMPTY}:
        raise FileExistsError(
            error_number,
            f"V1 capture root already exists: {destination_name}",
        )
    raise OSError(
        error_number,
        os.strerror(error_number),
        os.fspath(destination_name),
    )


def _verify_promoted_directory(
    parent_fd,
    parent,
    destination_name,
    staging_identity,
    changed_message,
):
    try:
        _verify_parent_path(parent_fd, parent)
    except OSError as error:
        recovery = _quarantine_entry(
            parent_fd,
            parent,
            destination_name,
            staging_identity,
        )
        raise _publication_error(
            f"{error}; published content recovery path: {recovery}",
            (recovery,),
        ) from error
    try:
        destination_identity = _named_directory_identity(
            parent_fd, destination_name, changed_message
        )
    except OSError as error:
        owned = _find_identity_reference(
            parent_fd, parent, staging_identity
        )
        raise _publication_error(
            f"{changed_message}; owned staging recovery path: {owned}",
            (owned,),
        ) from error
    if destination_identity != staging_identity:
        recovery = _quarantine_entry(
            parent_fd,
            parent,
            destination_name,
            destination_identity,
        )
        owned = _find_identity_reference(
            parent_fd, parent, staging_identity
        )
        raise _publication_error(
            f"{changed_message}; substituted content recovery path: "
            f"{recovery}; owned staging recovery path: {owned}",
            (recovery, owned),
        )


def _remove_owned_staging(
    parent_fd, staging_fd, parent, staging_name, staging_identity
):
    if _descriptor_identity(staging_fd) != staging_identity:
        return _RecoveryReport(
            "V1 staging cleanup stopped: pinned descriptor changed",
            (),
        )
    try:
        named_identity = _named_directory_identity(
            parent_fd, staging_name, "V1 staging directory changed"
        )
    except OSError:
        owned = _find_identity_reference(
            parent_fd, parent, staging_identity
        )
        return _RecoveryReport(
            "V1 staging cleanup preserved missing named entry; "
            f"owned staging recovery path: {owned}",
            (owned,),
        )
    if named_identity != staging_identity:
        named = _recovery_reference(
            parent_fd, parent, staging_name, named_identity
        )
        owned = _find_identity_reference(
            parent_fd, parent, staging_identity
        )
        return _RecoveryReport(
            f"V1 staging cleanup preserved unowned entry: {named}; "
            f"owned staging recovery path: {owned}",
            (named, owned),
        )

    recovery_name = _recovery_name(staging_name)
    try:
        _native_noreplace_directory(
            parent_fd, staging_name, recovery_name
        )
    except OSError as error:
        staging = _recovery_reference(
            parent_fd, parent, staging_name, staging_identity
        )
        return _RecoveryReport(
            f"V1 staging cleanup failed; recovery path: {staging}; "
            f"error: {error}",
            (staging,),
        )
    try:
        recovered_identity = _named_directory_identity(
            parent_fd,
            recovery_name,
            "V1 staging cleanup quarantine changed",
        )
    except OSError as error:
        owned = _find_identity_reference(
            parent_fd, parent, staging_identity
        )
        return _RecoveryReport(
            "V1 staging cleanup quarantine changed; "
            f"owned staging recovery path: {owned}; error: {error}",
            (owned,),
        )
    if recovered_identity != staging_identity:
        substituted = _recovery_reference(
            parent_fd, parent, recovery_name, recovered_identity
        )
        owned = _find_identity_reference(
            parent_fd, parent, staging_identity
        )
        return _RecoveryReport(
            "V1 staging cleanup preserved substituted cleanup entry: "
            f"{substituted}; owned staging recovery path: {owned}",
            (substituted, owned),
        )
    recovery = _recovery_reference(
        parent_fd, parent, recovery_name, staging_identity
    )
    if recovery.path is None:
        owned = _find_identity_reference(
            parent_fd, parent, staging_identity
        )
        substituted = _current_entry_reference(
            parent_fd, parent, recovery_name
        )
        references = tuple(
            reference
            for reference in (substituted, owned)
            if reference is not None
        )
        return _RecoveryReport(
            "V1 staging cleanup preserved substituted cleanup entry; "
            f"cleanup recovery reference: {owned}",
            references,
        )
    return _RecoveryReport(
        "V1 staging cleanup quarantined and preserved owned content; "
        f"cleanup recovery reference: {recovery}",
        (recovery,),
    )


def _quarantine_entry(parent_fd, parent, entry_name, entry_identity):
    recovery_name = _recovery_name(entry_name)
    try:
        _native_noreplace_directory(
            parent_fd, entry_name, recovery_name
        )
    except OSError as error:
        entry = _recovery_reference(
            parent_fd, parent, entry_name, entry_identity
        )
        raise _publication_error(
            f"V1 publication recovery reference: {entry}",
            (entry,),
        ) from error
    try:
        recovered_identity = _named_directory_identity(
            parent_fd,
            recovery_name,
            "V1 publication recovery entry changed",
        )
    except OSError as error:
        owned = _find_identity_reference(
            parent_fd, parent, entry_identity
        )
        raise _publication_error(
            f"V1 publication recovery reference: {owned}",
            (owned,),
        ) from error
    if recovered_identity != entry_identity:
        substituted = _recovery_reference(
            parent_fd, parent, recovery_name, recovered_identity
        )
        owned = _find_identity_reference(
            parent_fd, parent, entry_identity
        )
        raise _publication_error(
            "V1 publication recovery identity changed; "
            f"substituted recovery reference: {substituted}; "
            f"owned recovery reference: {owned}",
            (substituted, owned),
        )
    recovery = _recovery_reference(
        parent_fd, parent, recovery_name, entry_identity
    )
    if recovery.path is not None:
        return recovery
    owned = _find_identity_reference(parent_fd, parent, entry_identity)
    if owned.entry_name != recovery_name:
        return owned
    return recovery


def _recovery_name(entry_name):
    return f".{entry_name}.{secrets.token_hex(16)}.recovery"


def _descriptor_identity(descriptor):
    opened = os.fstat(descriptor)
    if not stat.S_ISDIR(opened.st_mode):
        raise OSError("V1 pinned publication descriptor is not a directory")
    return opened.st_dev, opened.st_ino


def _find_identity_reference(parent_fd, parent, expected_identity):
    for name in os.listdir(parent_fd):
        try:
            named = os.stat(
                name, dir_fd=parent_fd, follow_symlinks=False
            )
        except FileNotFoundError:
            continue
        if (
            stat.S_ISDIR(named.st_mode)
            and (named.st_dev, named.st_ino) == expected_identity
        ):
            return _recovery_reference(
                parent_fd, parent, name, expected_identity
            )
    return RecoveryReference(
        parent_identity=_descriptor_identity(parent_fd),
        entry_name="<unlinked>",
        entry_identity=expected_identity,
    )


def _current_entry_reference(parent_fd, parent, name):
    try:
        identity = _named_directory_identity(
            parent_fd, name, "V1 recovery entry changed"
        )
    except OSError:
        return None
    return _recovery_reference(parent_fd, parent, name, identity)


def _recovery_reference(parent_fd, parent, name, entry_identity):
    path = None
    try:
        _verify_parent_path(parent_fd, parent)
        current = _named_directory_identity(
            parent_fd, name, "V1 recovery entry changed"
        )
        if current == entry_identity:
            path = Path(parent) / name
    except OSError:
        pass
    return RecoveryReference(
        parent_identity=_descriptor_identity(parent_fd),
        entry_name=name,
        entry_identity=entry_identity,
        path=path,
    )


def _publication_error(message, references):
    error = OSError(message)
    _attach_recovery_references(error, references)
    return error


def _attach_recovery_references(error, references):
    existing = tuple(getattr(error, "recovery_references", ()))
    unique = []
    seen = set()
    for reference in existing + tuple(references):
        key = (
            reference.parent_identity,
            reference.entry_name,
            reference.entry_identity,
        )
        if key not in seen:
            seen.add(key)
            unique.append(reference)
    error.recovery_references = tuple(unique)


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
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise ValueError(
            "V1 slate game date must be canonical YYYY-MM-DD"
        )
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ValueError(
            "V1 slate game date must be canonical YYYY-MM-DD"
        ) from error
    if parsed.isoformat() != value:
        raise ValueError(
            "V1 slate game date must be canonical YYYY-MM-DD"
        )
    return parsed


def _kst_timestamp(value, label):
    if not isinstance(value, str) or not _RFC3339.fullmatch(value):
        raise ValueError(
            f"{label} must be a canonical RFC3339 KST timestamp"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"{label} must be a canonical RFC3339 KST timestamp"
        ) from error
    if (
        parsed.utcoffset() != timedelta(hours=9)
        or parsed.isoformat() != value
    ):
        raise ValueError(
            f"{label} must be a canonical RFC3339 KST timestamp"
        )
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


def _winner_priority_team(selection, teams):
    for team in teams:
        if selection in {
            team,
            f"{team} 승",
            f"{team}승",
            f"{team} win",
            f"{team} 5이닝 승",
        }:
            return team
    raise ValueError("V1 priority selection is invalid")


def _run_line_priority(selection, teams):
    for team in teams:
        for line in (-1.5, 1.5):
            sign = "+" if line > 0 else ""
            if selection == f"{team} {sign}{line:.1f}":
                return team, line
    raise ValueError("V1 priority selection is invalid")


def _total_priority(selection):
    if selection not in {"over", "under", "오버", "언더"}:
        raise ValueError("V1 priority selection is invalid")


__all__ = ["materialize_v1_captures", "validate_v1_slate"]
