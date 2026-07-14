import hashlib
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import analysis_tools.model_v2.snapshots as snapshots
from analysis_tools.model_v2.schemas import (
    AuditArtifact,
    FittedArtifact,
    PostgameArtifact,
    PregameArtifact,
)
from analysis_tools.model_v2.snapshots import ArtifactStore
from tests.model_v2.test_schemas import (
    HASH_A,
    HASH_B,
    HASH_C,
    HASH_D,
    minimal_audit_payload,
    minimal_fitted_payload,
    minimal_postgame_payload,
    minimal_pregame_payload,
)


KST = timezone(timedelta(hours=9))
FIXED_NOW = datetime(2026, 7, 14, 23, 45, 12, tzinfo=KST)


def canonical_bytes(artifact):
    payload = artifact.model_dump(mode="json")
    return (
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def manifest_rows(root, kind):
    path = root / "manifests" / f"{kind}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def write_manifest_row(root, kind, row):
    path = root / "manifests" / f"{kind}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            row,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )


def canonical_bytes_for_row(row):
    return (
        json.dumps(
            row,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


class ArtifactStoreTest(unittest.TestCase):
    def make_store(self, root):
        return ArtifactStore(root, clock=lambda: FIXED_NOW)

    def test_identical_canonical_write_is_idempotent(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)

            first = store.write("pregame", artifact)
            modified_ns = first.path.stat().st_mtime_ns
            same = store.write("pregame", artifact)

            self.assertEqual(first, same)
            self.assertEqual(first.revision, same.revision)
            self.assertEqual(first.path.stat().st_mtime_ns, modified_ns)
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)
            self.assertTrue(first.path.is_relative_to(root))
            self.assertEqual(
                first.path,
                root / "pregame" / "2026-07-14" / f"{artifact.game_id}.json",
            )
            self.assertFalse((root / "data").exists())
            with self.assertRaises(FrozenInstanceError):
                first.revision = HASH_A

    def test_canonical_file_uses_sorted_compact_unicode_json_and_exact_hash(self):
        payload = minimal_pregame_payload()
        payload["home_team"]["name"] = "수원 위즈"
        artifact = PregameArtifact.model_validate(payload)
        expected = canonical_bytes(artifact)

        with tempfile.TemporaryDirectory() as tmp:
            stored = self.make_store(Path(tmp)).write("pregame", artifact)

            self.assertEqual(stored.path.read_bytes(), expected)
            self.assertEqual(
                stored.revision,
                "sha256:" + hashlib.sha256(expected).hexdigest(),
            )
            self.assertIn("수원 위즈".encode(), expected)
            self.assertTrue(expected.endswith(b"\n"))
            self.assertNotIn(b": ", expected)

    def test_changed_canonical_is_rejected_and_correction_preserves_original(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        changed = artifact.model_copy(update={"model_version": "kbo-v2.0.1"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            first = store.write("pregame", artifact)

            with self.assertRaises(FileExistsError):
                store.write("pregame", changed)

            revision = store.write("pregame", changed, correction=True)
            same_revision = store.write("pregame", changed, correction=True)

            self.assertTrue(first.path.exists())
            self.assertEqual(first.path.read_bytes(), canonical_bytes(artifact))
            self.assertNotEqual(first.path, revision.path)
            self.assertEqual(revision, same_revision)
            self.assertTrue(revision.correction)
            self.assertEqual(revision.original_revision, first.revision)
            self.assertEqual(
                revision.path.name,
                f"{artifact.game_id}.rev-{revision.revision[7:19]}.json",
            )
            rows = manifest_rows(root, "pregame")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]["original_revision"], first.revision)

    def test_correction_equal_to_original_returns_canonical(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            first = store.write("pregame", artifact)

            same = store.write("pregame", artifact, correction=True)

            self.assertEqual(same, first)
            self.assertFalse(same.correction)
            self.assertEqual(list(first.path.parent.glob("*.rev-*.json")), [])
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)

    def test_correction_requires_an_existing_valid_original(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                self.make_store(Path(tmp)).write(
                    "pregame", artifact, correction=True
                )

    def test_correction_prefix_collision_fails_closed(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        changed = artifact.model_copy(update={"model_version": "kbo-v2.0.1"})
        colliding = artifact.model_copy(update={"model_version": "kbo-v2.0.2"})
        changed_digest = hashlib.sha256(canonical_bytes(changed)).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            original = store.write("pregame", artifact)
            collision_path = original.path.with_name(
                f"{artifact.game_id}.rev-{changed_digest[:12]}.json"
            )
            collision_path.write_bytes(canonical_bytes(colliding))

            with self.assertRaises(FileExistsError):
                store.write("pregame", changed, correction=True)

            self.assertEqual(collision_path.read_bytes(), canonical_bytes(colliding))
            self.assertEqual(original.path.read_bytes(), canonical_bytes(artifact))

    def test_source_hashes_are_complete_sorted_unique_in_result_and_manifest(self):
        cases = (
            (
                "pregame",
                PregameArtifact.model_validate(minimal_pregame_payload()),
                (HASH_A, HASH_B),
            ),
            (
                "postgame",
                PostgameArtifact.model_validate(minimal_postgame_payload()),
                (HASH_C, HASH_D),
            ),
            (
                "audits",
                AuditArtifact.model_validate(minimal_audit_payload()),
                (HASH_A, HASH_B, HASH_D),
            ),
        )
        for kind, artifact, expected in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                stored = self.make_store(root).write(kind, artifact)
                row = manifest_rows(root, kind)[0]

                self.assertEqual(stored.source_hashes, expected)
                self.assertEqual(row["source_hashes"], list(expected))
                self.assertEqual(
                    set(row),
                    {
                        "correction",
                        "game_date",
                        "game_id",
                        "kind",
                        "original_revision",
                        "path",
                        "revision",
                        "source_hashes",
                        "stored_at",
                    },
                )

    def test_manifest_is_canonical_jsonl_and_uses_injected_kst_clock(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stored = self.make_store(root).write("pregame", artifact)
            manifest = root / "manifests" / "pregame.jsonl"
            row = manifest_rows(root, "pregame")[0]

            self.assertEqual(stored.stored_at, FIXED_NOW)
            self.assertEqual(row["stored_at"], FIXED_NOW.isoformat())
            self.assertEqual(row["path"], stored.path.relative_to(root).as_posix())
            self.assertEqual(
                row["path"], f"pregame/2026-07-14/{artifact.game_id}.json"
            )
            expected_line = (
                json.dumps(
                    row,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode()
            self.assertEqual(manifest.read_bytes(), expected_line)

    def test_kind_type_and_date_boundaries_are_enforced(self):
        pregame = PregameArtifact.model_validate(minimal_pregame_payload())
        postgame = PostgameArtifact.model_validate(minimal_postgame_payload())
        fitted = FittedArtifact.model_validate(minimal_fitted_payload())
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(Path(tmp))
            for kind in ("../pregame", "unknown", "", "pregame/other"):
                with self.subTest(kind=kind), self.assertRaises(ValueError):
                    store.write(kind, pregame)
            with self.assertRaises(TypeError):
                store.write("postgame", pregame)
            with self.assertRaises(TypeError):
                store.write("pregame", fitted)
            with self.assertRaises(ValueError):
                store.write(
                    "postgame",
                    postgame.model_copy(update={"game_id": "not-date-bearing"}),
                )

            audit = AuditArtifact.model_validate(minimal_audit_payload())
            with self.assertRaises(ValueError):
                store.write(
                    "audits",
                    audit.model_copy(update={"game_id": "20260230-LG-KT"}),
                )

    def test_pregame_uses_scheduled_kst_date_while_other_kinds_use_game_id(self):
        pregame = PregameArtifact.model_validate(minimal_pregame_payload()).model_copy(
            update={
                "scheduled_first_pitch": datetime(2026, 7, 15, 0, 30, tzinfo=KST),
                "generated_at": datetime(2026, 7, 14, 23, 30, tzinfo=KST),
            }
        )
        postgame = PostgameArtifact.model_validate(minimal_postgame_payload())
        audit = AuditArtifact.model_validate(minimal_audit_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)

            pre = store.write("pregame", pregame)
            post = store.write("postgame", postgame)
            audited = store.write("audits", audit)

            self.assertEqual(pre.game_date.isoformat(), "2026-07-15")
            self.assertIn("2026-07-15", pre.path.parts)
            self.assertEqual(post.game_date.isoformat(), "2026-07-14")
            self.assertEqual(audited.game_date.isoformat(), "2026-07-14")

    def test_naive_clock_is_rejected_before_manifest_append(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            store = ArtifactStore(
                Path(tmp), clock=lambda: datetime(2026, 7, 14, 23, 45)
            )
            with self.assertRaises(ValueError):
                store.write("pregame", artifact)

    def test_symlink_directory_and_hard_link_targets_are_rejected(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        expected = canonical_bytes(artifact)
        target_cases = ("symlink", "directory", "hard-link")
        for target_case in target_cases:
            with self.subTest(target=target_case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = (
                    root
                    / "pregame"
                    / "2026-07-14"
                    / f"{artifact.game_id}.json"
                )
                target.parent.mkdir(parents=True)
                external = root / "external.json"
                external.write_bytes(expected)
                if target_case == "symlink":
                    target.symlink_to(external)
                elif target_case == "directory":
                    target.mkdir()
                else:
                    os.link(external, target)

                with self.assertRaises((FileExistsError, ValueError, OSError)):
                    self.make_store(root).write("pregame", artifact)

                self.assertEqual(external.read_bytes(), expected)

    def test_symlinked_store_subdirectory_is_rejected(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            (root / "pregame").symlink_to(outside, target_is_directory=True)

            with self.assertRaises((FileExistsError, ValueError, OSError)):
                self.make_store(root).write("pregame", artifact)

            self.assertEqual(list(outside.iterdir()), [])

    def test_existing_noncanonical_or_tampered_bytes_are_conflicts(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        payload = artifact.model_dump(mode="json")
        noncanonical = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = (
                root
                / "pregame"
                / "2026-07-14"
                / f"{artifact.game_id}.json"
            )
            target.parent.mkdir(parents=True)
            target.write_bytes(noncanonical)

            with self.assertRaises(FileExistsError):
                self.make_store(root).write("pregame", artifact)

            self.assertEqual(target.read_bytes(), noncanonical)

    def test_concurrent_identical_writers_publish_once_and_share_revision(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            barrier = threading.Barrier(8)

            def write_once(_):
                barrier.wait()
                return self.make_store(root).write("pregame", artifact)

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(write_once, range(8)))

            self.assertEqual(len({result.revision for result in results}), 1)
            self.assertEqual(len({result.path for result in results}), 1)
            self.assertEqual(results[0].path.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)

    def test_concurrent_different_writers_never_overwrite(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        changed = artifact.model_copy(update={"model_version": "kbo-v2.0.1"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            barrier = threading.Barrier(2)

            def write_once(candidate):
                barrier.wait()
                try:
                    return self.make_store(root).write("pregame", candidate)
                except FileExistsError as error:
                    return error

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(write_once, (artifact, changed)))

            successes = [result for result in results if not isinstance(result, Exception)]
            failures = [result for result in results if isinstance(result, Exception)]
            self.assertEqual(len(successes), 1)
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], FileExistsError)
            self.assertIn(
                successes[0].path.read_bytes(),
                (canonical_bytes(artifact), canonical_bytes(changed)),
            )
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)

    def test_interrupted_temp_publication_leaves_no_partial_and_retry_works(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)

            with mock.patch(
                "analysis_tools.model_v2.snapshots.os.link",
                side_effect=OSError("injected publication interruption"),
            ):
                with self.assertRaises(OSError):
                    store.write("pregame", artifact)

            date_dir = root / "pregame" / "2026-07-14"
            final = date_dir / f"{artifact.game_id}.json"
            self.assertFalse(final.exists())
            self.assertEqual(list(date_dir.glob(".artifact-tmp-*")), [])

            stored = store.write("pregame", artifact)
            self.assertEqual(stored.path, final)
            self.assertEqual(final.read_bytes(), canonical_bytes(artifact))

    def test_interrupted_temp_write_is_cleaned_before_retry(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)

            with mock.patch(
                "analysis_tools.model_v2.snapshots.os.write",
                side_effect=OSError("injected temp write interruption"),
            ):
                with self.assertRaises(OSError):
                    store.write("pregame", artifact)

            date_dir = root / "pregame" / "2026-07-14"
            final = date_dir / f"{artifact.game_id}.json"
            self.assertFalse(final.exists())
            self.assertEqual(list(date_dir.glob(".artifact-tmp-*")), [])

            stored = store.write("pregame", artifact)
            self.assertEqual(stored.path, final)
            self.assertEqual(final.read_bytes(), canonical_bytes(artifact))

    def test_malformed_manifest_is_rejected_without_duplicate_append(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            stored = store.write("pregame", artifact)
            manifest = root / "manifests" / "pregame.jsonl"
            manifest.write_bytes(manifest.read_bytes() + b"{broken\n")
            before = manifest.read_bytes()

            with self.assertRaises(ValueError):
                store.write("pregame", artifact)

            self.assertEqual(stored.path.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(manifest.read_bytes(), before)

    def test_malformed_manifest_prevents_artifact_publication(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "manifests" / "pregame.jsonl"
            manifest.parent.mkdir()
            manifest.write_bytes(b"{broken\n")
            final = root / "pregame" / "2026-07-14" / f"{artifact.game_id}.json"

            with self.assertRaises(ValueError):
                self.make_store(root).write("pregame", artifact)

            self.assertFalse(final.exists())
            self.assertFalse((root / "pregame").exists())
            self.assertEqual(list(root.rglob(f"{artifact.game_id}.json")), [])
            self.assertEqual(manifest.read_bytes(), b"{broken\n")

    def test_existing_artifact_without_manifest_row_is_repaired_once(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            final = root / "pregame" / "2026-07-14" / f"{artifact.game_id}.json"
            final.parent.mkdir(parents=True)
            final.write_bytes(canonical_bytes(artifact))
            manifest = root / "manifests" / "pregame.jsonl"
            manifest.parent.mkdir()
            manifest.write_bytes(b"")
            store = self.make_store(root)

            first = store.write("pregame", artifact)
            second = store.write("pregame", artifact)

            self.assertEqual(first, second)
            self.assertEqual(first.path, final)
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)

    def test_manifest_path_replacement_before_publication_fails_closed(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "manifests" / "pregame.jsonl"
            manifest.parent.mkdir()
            manifest.write_bytes(b"")
            date_dir = root / "pregame" / "2026-07-14"
            final = date_dir / f"{artifact.game_id}.json"
            original_validate = snapshots._validate_manifest_file
            replaced = False

            def replace_path_then_validate(*args):
                nonlocal replaced
                if not replaced and date_dir.exists():
                    manifest.unlink()
                    manifest.write_bytes(b"")
                    replaced = True
                return original_validate(*args)

            with mock.patch(
                "analysis_tools.model_v2.snapshots._validate_manifest_file",
                side_effect=replace_path_then_validate,
            ):
                with self.assertRaises(FileExistsError):
                    self.make_store(root).write("pregame", artifact)

            self.assertTrue(replaced)
            self.assertFalse(final.exists())
            self.assertEqual(manifest.read_bytes(), b"")

    def test_manifest_path_replacement_after_append_is_repaired_on_retry(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "manifests" / "pregame.jsonl"
            final = root / "pregame" / "2026-07-14" / f"{artifact.game_id}.json"
            original_fsync_directory = snapshots._fsync_directory
            replaced = False

            def replace_after_manifest_fsync(fd):
                nonlocal replaced
                original_fsync_directory(fd)
                if (
                    not replaced
                    and final.exists()
                    and manifest.exists()
                    and manifest.stat().st_size > 0
                    and manifest.parent.exists()
                    and os.fstat(fd).st_ino == manifest.parent.stat().st_ino
                ):
                    manifest.unlink()
                    manifest.write_bytes(b"")
                    replaced = True

            with mock.patch(
                "analysis_tools.model_v2.snapshots._fsync_directory",
                side_effect=replace_after_manifest_fsync,
            ):
                with self.assertRaises(FileExistsError):
                    self.make_store(root).write("pregame", artifact)

            self.assertTrue(replaced)
            self.assertEqual(final.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(manifest.read_bytes(), b"")

            stored = self.make_store(root).write("pregame", artifact)
            self.assertEqual(stored.path, final)
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)

    def test_swapped_temp_path_is_not_published_as_success_or_deleted(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        raced_bytes = b"raced temp replacement\n"
        original_link = os.link

        def swap_before_link(source, destination, **kwargs):
            source_fd = kwargs["src_dir_fd"]
            os.unlink(source, dir_fd=source_fd)
            replacement_fd = os.open(
                source,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o644,
                dir_fd=source_fd,
            )
            try:
                os.write(replacement_fd, raced_bytes)
                os.fsync(replacement_fd)
            finally:
                os.close(replacement_fd)
            return original_link(source, destination, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            final = root / "pregame" / "2026-07-14" / f"{artifact.game_id}.json"

            with mock.patch(
                "analysis_tools.model_v2.snapshots.os.link",
                side_effect=swap_before_link,
            ):
                with self.assertRaises(FileExistsError):
                    self.make_store(root).write("pregame", artifact)

            replacements = list(root.rglob(".artifact-tmp-*"))
            self.assertEqual(len(replacements), 1)
            self.assertTrue(final.exists())
            self.assertEqual(replacements[0].read_bytes(), raced_bytes)
            self.assertEqual(final.read_bytes(), raced_bytes)
            self.assertTrue(replacements[0].samefile(final))

    def test_postgame_and_audit_manifest_dates_must_match_game_ids(self):
        cases = (
            (
                "postgame",
                PostgameArtifact.model_validate(minimal_postgame_payload()),
                {"game_date": "2026-07-15"},
            ),
            (
                "audits",
                AuditArtifact.model_validate(minimal_audit_payload()),
                {"game_id": "not-date-bearing"},
            ),
        )
        for kind, artifact, updates in cases:
            with (
                self.subTest(kind=kind),
                tempfile.TemporaryDirectory() as source_tmp,
                tempfile.TemporaryDirectory() as target_tmp,
            ):
                source_root = Path(source_tmp)
                self.make_store(source_root).write(kind, artifact)
                row = dict(manifest_rows(source_root, kind)[0])
                row.update(updates)
                row["path"] = (
                    f"{kind}/{row['game_date']}/{row['game_id']}.json"
                )
                target_root = Path(target_tmp)
                write_manifest_row(target_root, kind, row)
                final = (
                    target_root
                    / kind
                    / "2026-07-14"
                    / f"{artifact.game_id}.json"
                )

                with self.assertRaises(ValueError):
                    self.make_store(target_root).write(kind, artifact)

                self.assertFalse(final.exists())

    def test_correction_manifest_must_reference_same_game_canonical_row(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        changed = artifact.model_copy(update={"model_version": "kbo-v2.0.1"})
        with (
            tempfile.TemporaryDirectory() as source_tmp,
            tempfile.TemporaryDirectory() as target_tmp,
        ):
            source_root = Path(source_tmp)
            store = self.make_store(source_root)
            store.write("pregame", artifact)
            store.write("pregame", changed, correction=True)
            rows = manifest_rows(source_root, "pregame")
            rows[1]["original_revision"] = HASH_D

            target_root = Path(target_tmp)
            manifest = target_root / "manifests" / "pregame.jsonl"
            manifest.parent.mkdir()
            manifest.write_bytes(
                b"".join(canonical_bytes_for_row(row) for row in rows)
            )

            with self.assertRaisesRegex(ValueError, "original"):
                self.make_store(target_root).write(
                    "pregame", changed, correction=True
                )

            self.assertFalse((target_root / "pregame").exists())

    def test_duplicate_conflicting_manifest_record_is_rejected(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            store.write("pregame", artifact)
            manifest = root / "manifests" / "pregame.jsonl"
            row = manifest_rows(root, "pregame")[0]
            conflicting = dict(row, revision="sha256:" + "e" * 64)
            manifest.write_text(
                manifest.read_text(encoding="utf-8")
                + json.dumps(
                    conflicting,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n",
                encoding="utf-8",
            )
            before = manifest.read_bytes()

            with self.assertRaises(FileExistsError):
                store.write("pregame", artifact)

            self.assertEqual(manifest.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
