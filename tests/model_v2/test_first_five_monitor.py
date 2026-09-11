from copy import deepcopy
from contextlib import nullcontext as _nullcontext, redirect_stdout
from datetime import datetime
import hashlib
from io import StringIO
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from analysis_tools.model_v2 import first_five_monitor as monitor_module
from analysis_tools.model_v2.first_five_monitor import (
    FirstFiveMonitorError,
    build_first_five_monitor_rows,
    first_five_total_monitor,
    load_first_five_monitor_build,
    validate_first_five_monitor_row,
)
from analysis_tools.model_v2.schemas import PostgameArtifact
from analysis_tools.model_v2.snapshots import ArtifactStore
from analysis_tools.model_v2.cli import main
from analysis_tools.pregame_pipeline import publisher
from tests.model_v2.test_schemas import minimal_postgame_payload


GAME_ID = "20260714-LG-KT"
GAME_DATE = "2026-07-14"
FIRST_PITCH = "2026-07-14T18:30:00+09:00"
ROW_FIELDS = {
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


def _json_bytes(value):
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        + "\n"
    ).encode("utf-8")


def _sha256(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _v2_timing_reason(artifact):
    return monitor_module._v2_artifact_timing_reason(
        artifact,
        {
            "scheduled_first_pitch": datetime.fromisoformat(FIRST_PITCH),
            "scheduled_first_pitch_raw": FIRST_PITCH,
        },
    )


def _row(
    model,
    direction,
    *,
    predicted_first=5.0,
    predicted_full=9.0,
    actual_first=4,
    actual_full=8,
    line=4.5,
    over=0.6,
    under=0.4,
    push=0.0,
    suffix="",
):
    if direction == "under":
        over, under = under, over
    if direction is None and line is not None:
        over = under = (1.0 - push) / 2.0
    return {
        "schema_version": "first-five-monitor-row.v1",
        "game_id": f"20260714-LG-KT{suffix}",
        "game_date": GAME_DATE,
        "model": model,
        "pregame_artifact_sha256": "sha256:" + "a" * 64,
        "market_line": line,
        "over_probability": None if line is None else over,
        "under_probability": None if line is None else under,
        "push_probability": None if line is None else push,
        "selected_direction": direction,
        "predicted_first_five_total": predicted_first,
        "predicted_full_game_total": predicted_full,
        "actual_first_five_total": actual_first,
        "actual_full_game_total": actual_full,
        "official_result_sha256": "sha256:" + "b" * 64,
    }


def _build_envelope():
    rows = [_row("v1", "over"), _row("v2", "over")]
    return {
        "schema_version": "first-five-monitor-build.v1",
        "candidate_n": 2,
        "eligible_n": 2,
        "excluded_n": 0,
        "reasons": {},
        "exclusions": [],
        "rows": rows,
    }


class ImmutableMonitorFixture:
    def __init__(self, root):
        self.root = Path(root)
        self.final_root = (
            self.root / "data" / "pregame" / GAME_DATE / "final"
        )
        self.artifact_root = self.root / "artifacts"
        self.staging_root = self.final_root
        self.final_root.mkdir(parents=True)
        (self.final_root / "sources" / "v1").mkdir(parents=True)
        self.v2_root = (
            self.final_root / "derived" / "v2-output" / GAME_DATE
        )
        self.v2_root.mkdir(parents=True)

        self.snapshot = {
            "schema_version": "kbo-pregame-snapshot.v1",
            "game_date": GAME_DATE,
            "games": [
                {
                    "game_id": GAME_ID,
                    "game_date": GAME_DATE,
                    "scheduled_first_pitch": FIRST_PITCH,
                    "away_team_id": "LG",
                    "home_team_id": "KT",
                }
            ],
        }
        self.v1 = {
            "schema_version": "v1-capture.v1",
            "game_id": GAME_ID,
            "scheduled_first_pitch": FIRST_PITCH,
            "away_team_id": "LG",
            "home_team_id": "KT",
            "generated_at": "2026-07-14T17:00:00+09:00",
            "categorical": {"totals": {"first_five": "under"}},
        }
        self.v2 = {
            "schema_version": "v2-live-game.v2",
            "game_id": GAME_ID,
            "game_date": GAME_DATE,
            "scheduled_first_pitch": FIRST_PITCH,
            "status": "projected",
            "provenance": {
                "manifest_hash": "sha256:" + "1" * 64,
                "config_hash": "sha256:" + "2" * 64,
                "feature_schema_hash": "sha256:" + "3" * 64,
                "parameter_hash": "sha256:" + "4" * 64,
                "fitted_artifact_hash": "sha256:" + "5" * 64,
                "fitted_artifact_revision": "sha256:" + "6" * 64,
                "source_hashes": [
                    "sha256:" + "a" * 64,
                    "sha256:" + "b" * 64,
                ],
                "source_timestamps": {
                    "manifest": {
                        "generated_at": "2026-07-14T17:00:00+09:00",
                    },
                    "sources": {
                        "sha256:" + "a" * 64: {
                            "captured_at": "2026-07-14T16:45:00+09:00",
                        },
                        "sha256:" + "b" * 64: {
                            "captured_at": "2026-07-14T16:46:00+09:00",
                        },
                    },
                    "snapshot": {
                        "source_captured_at": "2026-07-14T16:50:00+09:00",
                    },
                    "components": {
                        "/baseball_evidence/away/hitters/players/0": {
                            "updated_at": "2026-07-14T16:55:00+09:00",
                        },
                    },
                },
                "fitted": {},
            },
            "baseball_projection": {
                "score_summary": {
                    "first_five_total": {"mean": 5.1},
                    "full_game_total": {"mean": 8.9},
                },
                "full_game": {"away_team": "LG", "home_team": "KT"},
                "first_five": {"away_team": "LG", "home_team": "KT"},
            },
            "market_evaluation": {
                "products": {
                    "first_five_total": {
                        "available": True,
                        "line": 4.5,
                        "probabilities": {
                            "over": 0.55,
                            "under": 0.40,
                            "push": 0.05,
                        },
                    }
                }
            },
        }
        self.postgame = minimal_postgame_payload()
        self.write()

    def write(self, *, published_at="2026-07-14T17:30:00+09:00"):
        files = {
            "final-snapshot.json": self.snapshot,
            f"sources/v1/{GAME_ID}.json": self.v1,
            f"derived/v2-output/{GAME_DATE}/{GAME_ID}.json": self.v2,
        }
        for relative, value in files.items():
            path = self.final_root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(_json_bytes(value))

        input_contract = {
            "run_id": "run-1",
            "game_date": GAME_DATE,
            "frozen_input_hash": "sha256:" + "c" * 64,
            "source_tree_hash": "sha256:" + "d" * 64,
            "v1_capture_hashes": {
                GAME_ID: _sha256((self.final_root / f"sources/v1/{GAME_ID}.json").read_bytes())
            },
            "fitted_artifact_hash": "sha256:" + "e" * 64,
            "config_hash": "sha256:" + "f" * 64,
        }
        build_key = hashlib.sha256(_json_bytes(input_contract)).hexdigest()
        pipeline = {
            "schema_version": "pregame-pipeline-run.v1",
            "status": "complete",
            "run_id": "run-1",
            "game_date": GAME_DATE,
            "staging_root": str(self.staging_root),
            "publication": {
                "published_at": published_at,
                "immutable_root": f"data/pregame/{GAME_DATE}/final",
                "frozen_input_hash": input_contract["frozen_input_hash"],
                "build_key": build_key,
                "build_input_hash": _sha256(_json_bytes(input_contract)),
                "source_tree_hash": input_contract["source_tree_hash"],
                "v1_capture_hashes": input_contract["v1_capture_hashes"],
                "fitted_artifact_hash": input_contract["fitted_artifact_hash"],
                "config_hash": input_contract["config_hash"],
            },
        }
        files["pipeline-run.json"] = pipeline
        (self.final_root / "pipeline-run.json").write_bytes(_json_bytes(pipeline))
        artifact_checksums = {
            relative: hashlib.sha256((self.final_root / relative).read_bytes()).hexdigest()
            for relative in sorted(files)
        }
        build_marker = {
            "schema_version": "pregame-publication-build.v1",
            "build_key": build_key,
            "inputs": input_contract,
            "artifact_checksums": artifact_checksums,
        }
        (self.final_root / "PUBLICATION-BUILD.json").write_bytes(
            _json_bytes(build_marker)
        )
        (self.final_root / "FINALIZED").write_bytes(
            _json_bytes(
                {
                    "schema_version": "pregame-final-marker.v1",
                    "run_id": "run-1",
                    "game_date": GAME_DATE,
                    "published_at": published_at,
                }
            )
        )
        checksum_lines = []
        for relative in sorted((*files, "PUBLICATION-BUILD.json")):
            digest = hashlib.sha256((self.final_root / relative).read_bytes()).hexdigest()
            checksum_lines.append(f"{digest}  {relative}")
        (self.final_root / "SHA256SUMS").write_text(
            "\n".join(checksum_lines) + "\n", encoding="ascii"
        )
        artifact = PostgameArtifact.model_validate(self.postgame)
        store = ArtifactStore(
            self.artifact_root,
            clock=lambda: datetime.fromisoformat("2026-07-14T23:00:00+09:00"),
        )
        try:
            self.stored_postgame = store.write("postgame", artifact)
        except FileExistsError:
            self.stored_postgame = store.write(
                "postgame", artifact, correction=True
            )
        self.postgame_root = self.artifact_root


class FirstFivePublicationIntegrityTest(unittest.TestCase):
    def test_preserves_final_marker_reason_for_date_identity_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            marker_path = fixture.final_root / "FINALIZED"
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            marker["game_date"] = "2026-07-15"
            marker_path.write_bytes(_json_bytes(marker))

            with self.assertRaisesRegex(
                FirstFiveMonitorError, "final_marker_invalid"
            ):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

    def test_accepts_equivalent_descriptor_anchored_staging_root(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.staging_root = (
                fixture.final_root.parent / "ignored" / ".." / "final"
            )
            fixture.write()

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

            self.assertEqual(result["eligible_n"], 1)

    def test_preserves_binding_reason_for_malformed_build_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            build_path = fixture.final_root / "PUBLICATION-BUILD.json"
            build_path.write_bytes(b"{")
            checksum_path = fixture.final_root / "SHA256SUMS"
            lines = checksum_path.read_text(encoding="ascii").splitlines()
            checksum_path.write_text(
                "\n".join(
                    (
                        f"{hashlib.sha256(build_path.read_bytes()).hexdigest()}  "
                        "PUBLICATION-BUILD.json"
                        if line.endswith("  PUBLICATION-BUILD.json")
                        else line
                    )
                    for line in lines
                )
                + "\n",
                encoding="ascii",
            )

            with self.assertRaisesRegex(
                FirstFiveMonitorError, "publication_binding_invalid"
            ):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

    def test_preserves_nested_bundle_member_name_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            bundle = fixture.final_root / "v2-input"
            bundle.mkdir()
            payload = b"not a JSON member"
            (bundle / "bad.txt").write_bytes(payload)
            nested_checksum = (
                f"{hashlib.sha256(payload).hexdigest()}  bad.txt\n"
            ).encode("ascii")
            (bundle / "SHA256SUMS").write_bytes(nested_checksum)
            root_checksum = fixture.final_root / "SHA256SUMS"
            root_checksum.write_text(
                root_checksum.read_text(encoding="ascii")
                + f"{hashlib.sha256(nested_checksum).hexdigest()}  "
                "v2-input/SHA256SUMS\n"
                + f"{hashlib.sha256(payload).hexdigest()}  v2-input/bad.txt\n",
                encoding="ascii",
            )

            with self.assertRaisesRegex(
                FirstFiveMonitorError, "publication_checksums_invalid"
            ):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

    def test_accepts_publisher_valid_empty_nested_bundle_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            bundle = fixture.final_root / "v2-input"
            bundle.mkdir()
            nested_marker = bundle / "SHA256SUMS"
            nested_marker.write_bytes(b"")
            build_path = fixture.final_root / "PUBLICATION-BUILD.json"
            build = json.loads(build_path.read_text(encoding="utf-8"))
            build["artifact_checksums"]["v2-input/SHA256SUMS"] = (
                hashlib.sha256(b"").hexdigest()
            )
            build_path.write_bytes(_json_bytes(build))
            root_marker = fixture.final_root / "SHA256SUMS"
            lines = root_marker.read_text(encoding="ascii").splitlines()
            lines = [
                (
                    f"{hashlib.sha256(build_path.read_bytes()).hexdigest()}  "
                    "PUBLICATION-BUILD.json"
                    if line.endswith("  PUBLICATION-BUILD.json")
                    else line
                )
                for line in lines
            ]
            lines.append(
                f"{hashlib.sha256(b'').hexdigest()}  v2-input/SHA256SUMS"
            )
            root_marker.write_text("\n".join(lines) + "\n", encoding="ascii")

            self.assertTrue(publisher.verify_checksums(fixture.final_root))
            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

            self.assertEqual(result["eligible_n"], 1)

    def test_preserves_binding_reason_for_invalid_published_at(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.write(published_at="not-a-timestamp")

            with self.assertRaisesRegex(
                FirstFiveMonitorError, "publication_binding_invalid"
            ):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

    def test_rejects_oversized_final_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            marker = fixture.final_root / "FINALIZED"
            marker.write_bytes(marker.read_bytes() + b" " * 4096)

            with mock.patch.object(
                monitor_module,
                "_MAX_PUBLICATION_MARKER_BYTES",
                1024,
                create=True,
            ), self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

    def test_rejects_oversized_publication_member(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.v2["padding"] = "x" * 4096
            fixture.write()

            with mock.patch.object(
                monitor_module,
                "_MAX_PUBLICATION_MEMBER_BYTES",
                1024,
                create=True,
            ), self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

    def test_rejects_hardlinked_publication_member(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            artifact = fixture.v2_root / f"{GAME_ID}.json"
            os.link(artifact, fixture.root / "outside-hardlink.json")

            with self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

    def test_rejects_same_size_in_place_rewrite_during_read(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            artifact = fixture.v2_root / f"{GAME_ID}.json"
            original = artifact.read_bytes()
            replacement = bytes([original[0] ^ 1]) + original[1:]
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "after_read_file" and relative == (
                    f"derived/v2-output/{GAME_DATE}/{GAME_ID}.json"
                ):
                    attacked = True
                    artifact.write_bytes(replacement)

            with mock.patch.object(
                monitor_module,
                "_publication_snapshot_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

            self.assertTrue(attacked)

    def test_rejects_file_replacement_during_read(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            artifact = fixture.v2_root / f"{GAME_ID}.json"
            replacement = fixture.root / "replacement.json"
            replacement.write_bytes(artifact.read_bytes())
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "after_read_file" and relative == (
                    f"derived/v2-output/{GAME_DATE}/{GAME_ID}.json"
                ):
                    attacked = True
                    os.replace(replacement, artifact)

            with mock.patch.object(
                monitor_module,
                "_publication_snapshot_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

            self.assertTrue(attacked)

    def test_rejects_file_replacement_between_stat_and_open(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            artifact = fixture.v2_root / f"{GAME_ID}.json"
            replacement = fixture.root / "replacement.json"
            replacement.write_bytes(artifact.read_bytes())
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "after_lstat_file" and relative == (
                    f"derived/v2-output/{GAME_DATE}/{GAME_ID}.json"
                ):
                    attacked = True
                    os.replace(replacement, artifact)

            with mock.patch.object(
                monitor_module,
                "_publication_snapshot_hook",
                side_effect=attack,
            ), self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

            self.assertTrue(attacked)

    def test_rejects_symlink_and_fifo_publication_members_without_blocking(self):
        for kind in ("symlink", "fifo"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                artifact = fixture.v2_root / f"{GAME_ID}.json"
                original = artifact.read_bytes()
                artifact.unlink()
                if kind == "symlink":
                    outside = fixture.root / "outside.json"
                    outside.write_bytes(original)
                    artifact.symlink_to(outside)
                else:
                    os.mkfifo(artifact)

                with self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                    build_first_five_monitor_rows(
                        fixture.final_root, fixture.postgame_root
                    )

    def test_rejects_root_replacement_during_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            replacement = fixture.root / "replacement-final"
            displaced = fixture.root / "displaced-final"
            shutil.copytree(fixture.final_root, replacement)
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "before_final_verify":
                    attacked = True
                    fixture.final_root.rename(displaced)
                    replacement.rename(fixture.final_root)

            with mock.patch.object(
                monitor_module,
                "_publication_snapshot_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

            self.assertTrue(attacked)

    def test_rejects_nested_directory_replacement_during_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            sources = fixture.final_root / "sources"
            replacement = fixture.root / "replacement-sources"
            displaced = fixture.root / "displaced-sources"
            shutil.copytree(sources, replacement)
            attacked = False

            def attack(stage, root, relative):
                nonlocal attacked
                if stage == "after_read_file" and relative.startswith("sources/"):
                    attacked = True
                    sources.rename(displaced)
                    replacement.rename(sources)

            with mock.patch.object(
                monitor_module,
                "_publication_snapshot_hook",
                side_effect=attack,
                create=True,
            ), self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

            self.assertTrue(attacked)

    def test_snapshot_closes_every_opened_descriptor_on_success_and_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                opened = []
                closed = []
                real_open = os.open
                real_close = os.close

                def recording_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                def recording_close(descriptor):
                    closed.append(descriptor)
                    return real_close(descriptor)

                def attack(stage, root, relative):
                    if fail and stage == "after_read_file":
                        raise OSError("synthetic read failure")

                context = (
                    self.assertRaises(FirstFiveMonitorError)
                    if fail
                    else _nullcontext()
                )
                with mock.patch.object(
                    monitor_module,
                    "_publication_snapshot_hook",
                    side_effect=attack,
                    create=True,
                ), mock.patch.object(
                    monitor_module.os, "open", side_effect=recording_open
                ), mock.patch.object(
                    monitor_module.os, "close", side_effect=recording_close
                ), context:
                    build_first_five_monitor_rows(
                        fixture.final_root, fixture.postgame_root
                    )

                self.assertTrue(opened)
                self.assertEqual(sorted(opened), sorted(closed))

    def test_snapshot_closes_new_directory_if_fstat_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            opened = []
            closed = []
            directory_descriptors = set()
            real_open = os.open
            real_close = os.close
            real_fstat = os.fstat
            failed = False

            def recording_open(*args, **kwargs):
                descriptor = real_open(*args, **kwargs)
                opened.append(descriptor)
                if args[0] == "sources":
                    directory_descriptors.add(descriptor)
                return descriptor

            def recording_close(descriptor):
                closed.append(descriptor)
                return real_close(descriptor)

            def failing_fstat(descriptor):
                nonlocal failed
                if descriptor in directory_descriptors and not failed:
                    failed = True
                    raise OSError("synthetic directory fstat failure")
                return real_fstat(descriptor)

            with mock.patch.object(
                monitor_module.os, "open", side_effect=recording_open
            ), mock.patch.object(
                monitor_module.os, "close", side_effect=recording_close
            ), mock.patch.object(
                monitor_module.os, "fstat", side_effect=failing_fstat
            ), self.assertRaises(FirstFiveMonitorError):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

            self.assertTrue(failed)
            self.assertEqual(sorted(opened), sorted(closed))


class FirstFiveMonitorRowTest(unittest.TestCase):
    def test_builds_exact_v2_row_and_counts_categorical_only_v1(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            self.assertNotIn("game_date", fixture.v1)
            self.assertEqual(fixture.v2["scheduled_first_pitch"], FIRST_PITCH)
            self.assertEqual(fixture.v2["schema_version"], "v2-live-game.v2")
            self.assertNotIn("generated_at", fixture.v2)
            self.assertNotIn("stored_at", fixture.v2)

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )
            date_result = build_first_five_monitor_rows(
                fixture.final_root,
                fixture.artifact_root / "postgame" / GAME_DATE,
            )

        self.assertEqual(result["schema_version"], "first-five-monitor-build.v1")
        self.assertEqual(result["candidate_n"], 2)
        self.assertEqual(result["eligible_n"], 1)
        self.assertEqual(result["excluded_n"], 1)
        self.assertEqual(result["reasons"], {"v1_required_fields_missing": 1})
        self.assertEqual(
            result["exclusions"],
            [
                {
                    "game_id": GAME_ID,
                    "game_date": GAME_DATE,
                    "model": "v1",
                    "reason": "v1_required_fields_missing",
                }
            ],
        )
        self.assertEqual(len(result["rows"]), 1)
        row = result["rows"][0]
        self.assertEqual(set(row), ROW_FIELDS)
        self.assertEqual(
            row,
            {
                "schema_version": "first-five-monitor-row.v1",
                "game_id": GAME_ID,
                "game_date": GAME_DATE,
                "model": "v2",
                "pregame_artifact_sha256": row["pregame_artifact_sha256"],
                "market_line": 4.5,
                "over_probability": 0.55,
                "under_probability": 0.4,
                "push_probability": 0.05,
                "selected_direction": "over",
                "predicted_first_five_total": 5.1,
                "predicted_full_game_total": 8.9,
                "actual_first_five_total": 4,
                "actual_full_game_total": 7,
                "official_result_sha256": row["official_result_sha256"],
            },
        )
        self.assertRegex(row["pregame_artifact_sha256"], r"^sha256:[0-9a-f]{64}$")
        self.assertRegex(row["official_result_sha256"], r"^sha256:[0-9a-f]{64}$")

        monitor = first_five_total_monitor(result)
        self.assertEqual(
            monitor["source_build"],
            {
                "schema_version": "first-five-monitor-build.v1",
                "candidate_n": 2,
                "eligible_n": 1,
                "excluded_n": 1,
                "reasons": {"v1_required_fields_missing": 1},
                "exclusions": result["exclusions"],
            },
        )

        self.assertEqual(date_result, result)

    def test_builder_uses_latest_manifest_recorded_postgame_correction(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.postgame["model_version"] = "kbo-v2.0.1"
            fixture.write()

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.artifact_root
            )

        self.assertTrue(fixture.stored_postgame.correction)
        self.assertEqual(result["eligible_n"], 1)
        self.assertEqual(
            result["rows"][0]["official_result_sha256"],
            fixture.stored_postgame.revision,
        )

    def test_strict_row_rejects_unknown_partial_invalid_and_nonfinite_values(self):
        valid = _row("v2", "over")
        cases = {
            "unknown": {**valid, "unexpected": True},
            "bad hash": {**valid, "pregame_artifact_sha256": "sha256:bad"},
            "partial market": {**valid, "push_probability": None},
            "probability bounds": {**valid, "over_probability": 1.1},
            "probability sum": {**valid, "push_probability": 0.1},
            "wrong direction": {**valid, "selected_direction": "under"},
            "nonfinite": {**valid, "predicted_first_five_total": math.inf},
            "predicted first exceeds full": {
                **valid,
                "predicted_first_five_total": 9.1,
            },
            "actual first exceeds full": {
                **valid,
                "actual_first_five_total": 9,
            },
        }
        for name, row in cases.items():
            with self.subTest(name=name), self.assertRaises(FirstFiveMonitorError):
                validate_first_five_monitor_row(row)

    def test_rejects_identity_missing_innings_post_pitch_and_hash_mismatch(self):
        cases = {}
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.postgame["away_team"] = {"team_id": "KT", "name": "KT Wiz"}
            fixture.postgame["home_team"] = {"team_id": "LG", "name": "LG Twins"}
            for field in (
                "starter_lines",
                "reliever_lines",
                "team_lines",
                "base_runs",
                "re24",
            ):
                for row in fixture.postgame[field]:
                    row["team_id"] = "LG" if row["team_id"] == "KT" else "KT"
            fixture.write()
            cases["identity_mismatch"] = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.postgame.update(
                completed_at=None,
                final_score=None,
                first_five_score=None,
                inning_scores=[],
                starter_lines=[],
                reliever_lines=[],
                team_lines=[],
                base_runs=[],
                re24=None,
                exclusion_reasons=["incomplete_official_innings"],
            )
            fixture.write()
            cases["missing_official_innings"] = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.write(published_at=FIRST_PITCH)
            cases["post_first_pitch_artifact"] = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            path = fixture.v2_root / f"{GAME_ID}.json"
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaisesRegex(FirstFiveMonitorError, "publication"):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

        for reason, result in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(result["eligible_n"], 0)
                self.assertGreater(result["reasons"].get(reason, 0), 0)

    def test_rejects_finalized_timestamp_tampering_against_pipeline_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            marker_path = fixture.final_root / "FINALIZED"
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            marker["published_at"] = "2026-07-14T17:31:00+09:00"
            marker_path.write_bytes(_json_bytes(marker))

            with self.assertRaisesRegex(
                FirstFiveMonitorError, "publication_binding_invalid"
            ):
                build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

    def test_postgame_artifact_requires_manifest_revision_bound_exact_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            path = fixture.stored_postgame.path
            path.write_bytes(path.read_bytes() + b" ")

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        self.assertEqual(result["eligible_n"], 0)
        self.assertEqual(result["reasons"], {"official_result_hash_mismatch": 2})
        self.assertEqual(
            {(row["model"], row["reason"]) for row in result["exclusions"]},
            {
                ("v1", "official_result_hash_mismatch"),
                ("v2", "official_result_hash_mismatch"),
            },
        )

    def test_postgame_artifact_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            path = fixture.stored_postgame.path
            outside = fixture.root / "outside-postgame.json"
            outside.write_bytes(path.read_bytes())
            path.unlink()
            path.symlink_to(outside)

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        self.assertEqual(result["eligible_n"], 0)
        self.assertEqual(
            result["reasons"], {"official_result_corrupt": 2}
        )

    def test_manifest_selected_postgame_disappearance_is_corrupt_not_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.stored_postgame.path.unlink()

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        self.assertEqual(result["eligible_n"], 0)
        self.assertEqual(result["reasons"], {"official_result_corrupt": 2})

    def test_requires_v1_source_first_pitch_and_pre_pitch_source_timestamp(self):
        cases = (
            (
                "v1 missing first pitch",
                lambda fixture: fixture.v1.pop("scheduled_first_pitch"),
                "source_scheduled_first_pitch_missing",
            ),
            (
                "v1 missing source timestamp",
                lambda fixture: fixture.v1.pop("generated_at"),
                "source_timestamp_missing",
            ),
            (
                "v1 generated at first pitch",
                lambda fixture: fixture.v1.update(generated_at=FIRST_PITCH),
                "post_first_pitch_source",
            ),
        )
        for name, mutate, expected_reason in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                mutate(fixture)
                fixture.write()

                result = build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

                self.assertEqual(result["reasons"].get(expected_reason), 1)

    def test_requires_v2_source_first_pitch_identity(self):
        cases = (
            (
                "missing",
                lambda fixture: fixture.v2.pop("scheduled_first_pitch"),
                "source_scheduled_first_pitch_missing",
            ),
            (
                "mismatched",
                lambda fixture: fixture.v2.update(
                    scheduled_first_pitch="2026-07-14T09:30:00Z"
                ),
                "source_scheduled_first_pitch_mismatch",
            ),
        )
        for name, mutate, expected_reason in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                mutate(fixture)
                fixture.write()

                result = build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

                self.assertEqual(result["reasons"].get(expected_reason), 1)
                self.assertNotIn(
                    "v2", {row["model"] for row in result["rows"]}
                )

    def test_requires_complete_v2_source_timestamp_structure(self):
        source_hash = "sha256:" + "a" * 64
        second_source_hash = "sha256:" + "b" * 64
        component_path = "/baseball_evidence/away/hitters/players/0"
        cases = (
            ("provenance", lambda fixture: fixture.v2.pop("provenance")),
            (
                "source timestamps",
                lambda fixture: fixture.v2["provenance"].pop("source_timestamps"),
            ),
            (
                "manifest",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"].pop(
                    "manifest"
                ),
            ),
            (
                "manifest generated_at",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "manifest"
                ].pop("generated_at"),
            ),
            (
                "sources",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"].pop(
                    "sources"
                ),
            ),
            (
                "empty sources",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"].update(
                    sources={}
                ),
            ),
            (
                "source hashes",
                lambda fixture: fixture.v2["provenance"].pop("source_hashes"),
            ),
            (
                "source timestamp hash coverage",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "sources"
                ].pop(second_source_hash),
            ),
            (
                "source captured_at",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "sources"
                ][source_hash].pop("captured_at"),
            ),
            (
                "snapshot",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"].pop(
                    "snapshot"
                ),
            ),
            (
                "components",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"].pop(
                    "components"
                ),
            ),
            (
                "top-level generated_at null",
                lambda fixture: fixture.v2.update(generated_at=None),
            ),
            (
                "top-level stored_at null",
                lambda fixture: fixture.v2.update(stored_at=None),
            ),
            (
                "snapshot timestamp null",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "snapshot"
                ].update(source_captured_at=None),
            ),
            (
                "component timestamp null",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "components"
                ][component_path].update(updated_at=None),
            ),
            (
                "empty component timestamp object",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "components"
                ].update({component_path: {}}),
            ),
        )
        for name, mutate in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                mutate(fixture)
                fixture.write()

                result = build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

                self.assertEqual(result["reasons"].get("source_timestamp_missing"), 1)
                self.assertNotIn(
                    "v2", {row["model"] for row in result["rows"]}
                )

    def test_accepts_legitimate_empty_v2_snapshot_and_components(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.v2["provenance"]["source_timestamps"].update(
                snapshot={},
                components={},
            )
            fixture.write()

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        self.assertIn("v2", {row["model"] for row in result["rows"]})

    def test_rejects_noncanonical_v2_source_hashes(self):
        source_hash = "sha256:" + "a" * 64

        def replace_bound_hash(fixture, replacement):
            provenance = fixture.v2["provenance"]
            provenance["source_hashes"] = [
                replacement if value == source_hash else value
                for value in provenance["source_hashes"]
            ]
            sources = provenance["source_timestamps"]["sources"]
            sources[replacement] = sources.pop(source_hash)

        cases = (
            (
                "not a hash",
                lambda fixture: replace_bound_hash(fixture, "not-a-hash"),
            ),
            (
                "uppercase hash",
                lambda fixture: replace_bound_hash(
                    fixture, "sha256:" + "A" * 64
                ),
            ),
            (
                "malformed source mapping key",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "sources"
                ].update(
                    {
                        "sha256:short": fixture.v2["provenance"][
                            "source_timestamps"
                        ]["sources"].pop(source_hash)
                    }
                ),
            ),
            (
                "duplicate provenance hash",
                lambda fixture: fixture.v2["provenance"].update(
                    source_hashes=[source_hash, source_hash]
                ),
            ),
        )
        for name, mutate in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                mutate(fixture)
                fixture.write()

                result = build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

                self.assertEqual(result["reasons"].get("source_timestamp_invalid"), 1)
                self.assertNotIn(
                    "v2", {row["model"] for row in result["rows"]}
                )

    def test_rejects_unknown_v2_source_timestamp_area(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.v2["provenance"]["source_timestamps"]["hidden"] = {
                "captured_at": "2026-07-14T18:31:00+09:00",
            }
            fixture.write()

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        self.assertEqual(result["reasons"].get("source_timestamp_invalid"), 1)
        self.assertNotIn("v2", {row["model"] for row in result["rows"]})

    def test_rejects_unexpected_v2_manifest_or_source_timestamp_keys(self):
        def add_manifest_key(fixture):
            fixture.v2["provenance"]["source_timestamps"]["manifest"][
                "captured_at"
            ] = "2026-07-14T17:15:00+09:00"

        cases = [("manifest", add_manifest_key)]
        for source_hash in ("sha256:" + "a" * 64, "sha256:" + "b" * 64):
            def add_source_key(fixture, source_hash=source_hash):
                fixture.v2["provenance"]["source_timestamps"]["sources"][
                    source_hash
                ]["generated_at"] = "2026-07-14T17:15:00+09:00"

            cases.append((f"source {source_hash}", add_source_key))

        for name, mutate in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                mutate(fixture)
                fixture.write()

                result = build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

                self.assertEqual(
                    result["reasons"].get("source_timestamp_invalid"), 1
                )
                self.assertNotIn(
                    "v2", {row["model"] for row in result["rows"]}
                )

    def test_rejects_unsorted_or_nonlist_v2_source_hashes(self):
        with self.subTest(name="reversed"), tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.v2["provenance"]["source_hashes"].reverse()
            fixture.write()

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

            self.assertEqual(
                result["reasons"].get("source_timestamp_invalid"), 1
            )
            self.assertNotIn("v2", {row["model"] for row in result["rows"]})

        for name, replacement in (
            ("tuple", ("sha256:" + "a" * 64, "sha256:" + "b" * 64)),
            ("mapping", {"sha256:" + "a" * 64: True}),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                fixture.v2["provenance"]["source_hashes"] = replacement

                self.assertEqual(
                    _v2_timing_reason(fixture.v2), "source_timestamp_invalid"
                )

    def test_rejects_bounded_or_cyclic_v2_timestamp_structures(self):
        component_path = "/baseball_evidence/away/hitters/players/0"

        class RecursingValuesDict(dict):
            def values(self):
                raise RecursionError("synthetic mapping recursion")

        def nested_timestamp(depth):
            value = "2026-07-14T17:00:00+09:00"
            for _ in range(depth):
                value = {"updated_at": value}
            return value

        def apply_cycle(fixture):
            cycle = {}
            cycle["updated_at"] = cycle
            fixture.v2["provenance"]["source_timestamps"]["components"][
                component_path
            ] = cycle

        def apply_shared_container(fixture):
            shared = {"updated_at": "2026-07-14T17:00:00+09:00"}
            fixture.v2["provenance"]["source_timestamps"]["components"] = {
                "/component/a": shared,
                "/component/b": shared,
            }

        def apply_shared_empty_top_level(fixture):
            shared = {}
            timestamps = fixture.v2["provenance"]["source_timestamps"]
            timestamps["snapshot"] = shared
            timestamps["components"] = shared

        def apply_recursing_source_mapping(fixture):
            timestamps = fixture.v2["provenance"]["source_timestamps"]
            timestamps["sources"] = RecursingValuesDict(timestamps["sources"])

        cases = (
            (
                "depth overflow",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "components"
                ].update({component_path: nested_timestamp(66)}),
            ),
            (
                "node overflow",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "components"
                ].update(
                    {
                        component_path: {
                            "updated_at": [
                                "2026-07-14T17:00:00+09:00"
                            ]
                            * 10_001
                        }
                    }
                ),
            ),
            ("cycle", apply_cycle),
            ("repeated container identity", apply_shared_container),
            ("repeated empty top-level identity", apply_shared_empty_top_level),
            ("mapping recursion", apply_recursing_source_mapping),
        )
        for name, mutate in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                mutate(fixture)

                self.assertEqual(
                    _v2_timing_reason(fixture.v2), "source_timestamp_invalid"
                )

    def test_json_decoding_recursion_excludes_v2_row_stably(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            original_loads = json.loads

            def recursive_v2_decode(raw, *args, **kwargs):
                if '"schema_version":"v2-live-game.v2"' in raw:
                    raise RecursionError("synthetic JSON recursion")
                return original_loads(raw, *args, **kwargs)

            with mock.patch.object(
                monitor_module.json,
                "loads",
                side_effect=recursive_v2_decode,
            ):
                result = build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

        self.assertEqual(
            result["reasons"],
            {
                "v1_required_fields_missing": 1,
                "v2_artifact_invalid": 1,
            },
        )

    def test_rejects_invalid_v2_timestamps_at_every_source_depth(self):
        source_hash = "sha256:" + "a" * 64
        component_path = "/baseball_evidence/away/hitters/players/0"
        cases = (
            (
                "malformed manifest",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "manifest"
                ].update(generated_at="not-a-timestamp"),
            ),
            (
                "naive source",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "sources"
                ][source_hash].update(captured_at="2026-07-14T17:00:00"),
            ),
            (
                "malformed snapshot",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "snapshot"
                ].update(source_captured_at="not-a-timestamp"),
            ),
            (
                "naive component",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "components"
                ][component_path].update(updated_at="2026-07-14T17:00:00"),
            ),
        )
        for name, mutate in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                mutate(fixture)
                fixture.write()

                result = build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

                self.assertEqual(result["reasons"].get("source_timestamp_invalid"), 1)
                self.assertNotIn(
                    "v2", {row["model"] for row in result["rows"]}
                )

    def test_rejects_v2_timestamps_at_or_after_first_pitch(self):
        source_hash = "sha256:" + "a" * 64
        component_path = "/baseball_evidence/away/hitters/players/0"
        cases = (
            (
                "manifest exact boundary",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "manifest"
                ].update(generated_at=FIRST_PITCH),
            ),
            (
                "source after pitch",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "sources"
                ][source_hash].update(captured_at="2026-07-14T18:30:01+09:00"),
            ),
            (
                "snapshot exact boundary",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "snapshot"
                ].update(source_captured_at=FIRST_PITCH),
            ),
            (
                "component after pitch",
                lambda fixture: fixture.v2["provenance"]["source_timestamps"][
                    "components"
                ][component_path].update(
                    updated_at="2026-07-14T18:31:00+09:00"
                ),
            ),
            (
                "top-level generated at boundary",
                lambda fixture: fixture.v2.update(generated_at=FIRST_PITCH),
            ),
            (
                "top-level stored after pitch",
                lambda fixture: fixture.v2.update(
                    stored_at="2026-07-14T18:31:00+09:00"
                ),
            ),
        )
        for name, mutate in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = ImmutableMonitorFixture(directory)
                mutate(fixture)
                fixture.write()

                result = build_first_five_monitor_rows(
                    fixture.final_root, fixture.postgame_root
                )

                self.assertEqual(result["reasons"].get("post_first_pitch_source"), 1)
                self.assertNotIn(
                    "v2", {row["model"] for row in result["rows"]}
                )

    def test_accepts_causal_v2_top_level_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            fixture.v2.update(
                generated_at="2026-07-14T17:01:00+09:00",
                stored_at="2026-07-14T17:02:00+09:00",
            )
            fixture.write()

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        self.assertIn("v2", {row["model"] for row in result["rows"]})

    def test_monitor_rejects_duplicate_game_model_identity(self):
        row = _row("v2", "over")

        with self.assertRaisesRegex(FirstFiveMonitorError, "duplicate"):
            first_five_total_monitor([row, deepcopy(row)])

    def test_build_envelope_requires_exact_v1_v2_attribution_per_game(self):
        rows = [
            _row("v1", "over", suffix="-1"),
            _row("v2", "over", suffix="-2"),
        ]
        build = {
            "schema_version": "first-five-monitor-build.v1",
            "candidate_n": 2,
            "eligible_n": 2,
            "excluded_n": 0,
            "reasons": {},
            "exclusions": [],
            "rows": rows,
        }

        with self.assertRaisesRegex(FirstFiveMonitorError, "attribution"):
            first_five_total_monitor(build)

    def test_build_envelope_requires_shared_official_outcome_per_game(self):
        v1 = _row("v1", "over")
        cases = {
            "hash": {
                **_row("v2", "over"),
                "official_result_sha256": "sha256:" + "c" * 64,
            },
            "first five": {
                **_row("v2", "over"),
                "actual_first_five_total": 5,
            },
            "full game": {
                **_row("v2", "over"),
                "actual_full_game_total": 9,
            },
        }
        for name, v2 in cases.items():
            build = {
                "schema_version": "first-five-monitor-build.v1",
                "candidate_n": 2,
                "eligible_n": 2,
                "excluded_n": 0,
                "reasons": {},
                "exclusions": [],
                "rows": [v1, v2],
            }
            with self.subTest(name=name), self.assertRaisesRegex(
                FirstFiveMonitorError, "official outcome"
            ):
                first_five_total_monitor(build)

    def test_monitor_rejects_aggregate_overflow(self):
        rows = [
            _row(
                "v2",
                "over",
                predicted_first=1e308,
                predicted_full=1e308,
                actual_first=0,
                actual_full=0,
                suffix=f"-{index}",
            )
            for index in range(2)
        ]

        with self.assertRaisesRegex(FirstFiveMonitorError, "aggregate"):
            first_five_total_monitor(rows)

    def test_build_command_writes_canonical_envelope_from_artifact_store(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)
            output = Path(directory) / "monitor-build.json"
            with redirect_stdout(StringIO()):
                code = main(
                    [
                        "build-first-five-monitor",
                        "--final-root",
                        str(fixture.final_root),
                        "--artifact-root",
                        str(fixture.artifact_root),
                        "--output",
                        str(output),
                    ]
                )

            self.assertEqual(code, 0)
            payload = json.loads(output.read_text(encoding="utf-8"))
            expected = _json_bytes(payload)
            self.assertEqual(output.read_bytes(), expected)
            self.assertEqual(payload["eligible_n"], 1)
            self.assertEqual(
                payload["rows"][0]["official_result_sha256"],
                fixture.stored_postgame.revision,
            )

    def test_load_build_rejects_symlink_and_hard_link_sources(self):
        build = _build_envelope()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target.json"
            target.write_bytes(_json_bytes(build))
            sources = {
                "symlink": root / "symlink.json",
                "hard link": root / "hard-link.json",
            }
            sources["symlink"].symlink_to(target)
            os.link(target, sources["hard link"])

            for name, source in sources.items():
                with self.subTest(name=name), self.assertRaises(
                    FirstFiveMonitorError
                ):
                    load_first_five_monitor_build(source)

    def test_load_build_reads_retained_descriptor_during_path_swap(self):
        build = _build_envelope()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "monitor-build.json"
            moved = Path(directory) / "monitor-build.original.json"
            source.write_bytes(_json_bytes(build))
            original_read = os.read
            swapped = False

            def swap_path(fd, size):
                nonlocal swapped
                if not swapped:
                    swapped = True
                    source.rename(moved)
                    source.write_bytes(b'{}\n')
                return original_read(fd, size)

            with mock.patch.object(
                Path,
                "read_bytes",
                side_effect=AssertionError("build path was reopened"),
            ), mock.patch("os.read", side_effect=swap_path):
                try:
                    loaded = load_first_five_monitor_build(source)
                except FirstFiveMonitorError:
                    pass
                else:
                    self.assertEqual(loaded, build)
            self.assertTrue(swapped)


class DirectionAwareMonitorTest(unittest.TestCase):
    def setUp(self):
        self.rows = [
            _row("v1", "over", actual_first=6, actual_full=9, suffix="-1"),
            _row("v1", "under", actual_first=3, actual_full=7, suffix="-2"),
            _row(
                "v1",
                "over",
                predicted_first=0,
                predicted_full=0,
                actual_first=0,
                actual_full=0,
                suffix="-3",
            ),
            _row("v2", "over", actual_first=5, line=5.0, suffix="-4"),
            _row("v2", "under", actual_first=6, suffix="-5"),
            _row("v2", None, actual_first=4, suffix="-6"),
            _row("v2", None, line=None, suffix="-7"),
        ]

    def test_reports_all_models_and_directions_with_independent_denominators(self):
        result = first_five_total_monitor(self.rows)

        self.assertEqual(result["schema_version"], "first_five_total_monitor.v1")
        self.assertEqual(
            list(result["groups"]), ["v1", "v2"]
        )
        self.assertEqual(
            list(result["groups"]["v2"]), ["over", "under", "all"]
        )
        expected_metrics = {
            "sample_size",
            "direction_share",
            "hit_rate",
            "mean_predicted_first_five_total",
            "mean_actual_first_five_total",
            "signed_error",
            "mae",
            "predicted_first_five_to_full_share",
            "actual_first_five_to_full_share",
            "brier",
        }
        for model_groups in result["groups"].values():
            for group in model_groups.values():
                self.assertEqual(set(group), expected_metrics)
                for metric in group.values():
                    self.assertEqual(
                        set(metric), {"value", "eligible_n", "excluded_n", "reasons"}
                    )

        v2_all = result["groups"]["v2"]["all"]
        self.assertEqual(v2_all["sample_size"]["eligible_n"], 4)
        self.assertEqual(v2_all["mean_actual_first_five_total"]["eligible_n"], 4)
        self.assertEqual(v2_all["direction_share"]["eligible_n"], 2)
        self.assertEqual(
            v2_all["direction_share"]["reasons"],
            {"direction_tied": 1, "market_line_unavailable": 1},
        )
        self.assertEqual(v2_all["hit_rate"]["eligible_n"], 1)
        self.assertEqual(
            v2_all["hit_rate"]["reasons"],
            {
                "direction_tied": 1,
                "market_line_unavailable": 1,
                "push": 1,
            },
        )
        self.assertEqual(v2_all["brier"]["eligible_n"], 1)

    def test_push_tie_missing_line_and_zero_share_denominators_are_local(self):
        result = first_five_total_monitor(self.rows)

        v1_all = result["groups"]["v1"]["all"]
        self.assertEqual(v1_all["hit_rate"]["eligible_n"], 3)
        self.assertEqual(v1_all["mean_predicted_first_five_total"]["eligible_n"], 3)
        self.assertEqual(
            v1_all["predicted_first_five_to_full_share"]["eligible_n"], 2
        )
        self.assertEqual(
            v1_all["predicted_first_five_to_full_share"]["reasons"],
            {"zero_predicted_full_game_total": 1},
        )
        self.assertEqual(
            v1_all["actual_first_five_to_full_share"]["eligible_n"], 2
        )
        self.assertEqual(
            v1_all["actual_first_five_to_full_share"]["reasons"],
            {"zero_actual_full_game_total": 1},
        )

        v2_over = result["groups"]["v2"]["over"]
        self.assertEqual(v2_over["sample_size"]["value"], 1.0)
        self.assertEqual(v2_over["mean_actual_first_five_total"]["eligible_n"], 1)
        self.assertEqual(v2_over["hit_rate"]["eligible_n"], 0)
        self.assertEqual(v2_over["hit_rate"]["reasons"]["push"], 1)
        self.assertEqual(v2_over["brier"]["eligible_n"], 0)


if __name__ == "__main__":
    unittest.main()
