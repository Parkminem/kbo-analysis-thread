import gc
import hashlib
import json
import multiprocessing
import os
import shutil
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import FrozenInstanceError
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import analysis_tools.model_v2.snapshots as snapshots
from analysis_tools.model_v2.schemas import (
    AuditArtifact,
    FittedArtifact,
    PostgameArtifact,
    PregameArtifact,
)
from analysis_tools.model_v2.snapshots import (
    ArtifactCorruptionError,
    ArtifactRevisionMismatchError,
    ArtifactStore,
    UnsafeArtifactPathError,
    read_latest_artifact,
)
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


def synthetic_manifest_row(index, *, game_date="2026-07-14"):
    game_id = f"synthetic-{index:06d}"
    return {
        "kind": "pregame",
        "game_id": game_id,
        "game_date": game_date,
        "path": f"pregame/{game_date}/{game_id}.json",
        "revision": f"sha256:{index + 1:064x}",
        "correction": False,
        "original_revision": None,
        "source_hashes": [],
        "stored_at": FIXED_NOW.isoformat(),
    }


def process_fd_count():
    for directory in ("/proc/self/fd", "/dev/fd"):
        try:
            return len(os.listdir(directory))
        except OSError:
            continue
    return None


def process_write_worker(root, payload, barrier, results):
    artifact = PregameArtifact.model_validate(payload)
    store = ArtifactStore(Path(root), clock=lambda: FIXED_NOW)
    try:
        barrier.wait(timeout=10)
        stored = store.write("pregame", artifact)
        results.put(("ok", stored.revision, str(stored.path)))
    except BaseException as error:
        results.put(("error", type(error).__name__, str(error)))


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

    def test_oversize_artifact_is_rejected_before_store_mutation_and_can_retry(self):
        valid = PregameArtifact.model_validate(minimal_pregame_payload())
        oversized_payload = minimal_pregame_payload()
        oversized_payload["lineups"] = {
            f"entry-{index}": "x" * 1_000_000 for index in range(17)
        }
        oversized = PregameArtifact.model_validate(oversized_payload)
        self.assertGreater(len(canonical_bytes(oversized)), 16 * 1024 * 1024)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifacts"
            store = self.make_store(root)

            with self.assertRaises(ArtifactCorruptionError):
                store.write("pregame", oversized)

            self.assertFalse(root.exists())
            self.assertFalse(
                (root / "pregame" / "2026-07-14" / f"{valid.game_id}.json").exists()
            )
            self.assertFalse((root / "manifests" / "pregame.jsonl").exists())

            stored = store.write("pregame", valid)

            self.assertEqual(stored.path.read_bytes(), canonical_bytes(valid))
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)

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

    def test_read_latest_artifact_selects_last_manifest_correction(self):
        original = PostgameArtifact.model_validate(minimal_postgame_payload())
        first_correction = original.model_copy(
            update={"model_version": "kbo-v2.0.1"}
        )
        latest_correction = original.model_copy(
            update={"model_version": "kbo-v2.0.2"}
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            canonical = store.write("postgame", original)
            store.write("postgame", first_correction, correction=True)
            latest = store.write("postgame", latest_correction, correction=True)

            artifact, record = read_latest_artifact(
                root,
                "postgame",
                original.game_id,
                game_date=date(2026, 7, 14),
            )

            self.assertEqual(artifact, latest_correction)
            self.assertEqual(record, latest)
            self.assertEqual(record.original_revision, canonical.revision)

    def test_read_latest_artifact_rejects_tampered_selected_bytes(self):
        artifact = PostgameArtifact.model_validate(minimal_postgame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stored = self.make_store(root).write("postgame", artifact)
            stored.path.write_bytes(stored.path.read_bytes() + b" ")

            with self.assertRaises(ArtifactRevisionMismatchError):
                read_latest_artifact(root, "postgame", artifact.game_id)

    def test_read_latest_artifact_rejects_symlink_selected_file(self):
        artifact = PostgameArtifact.model_validate(minimal_postgame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stored = self.make_store(root).write("postgame", artifact)
            outside = root / "outside.json"
            outside.write_bytes(stored.path.read_bytes())
            stored.path.unlink()
            stored.path.symlink_to(outside)

            with self.assertRaises(ArtifactCorruptionError):
                read_latest_artifact(root, "postgame", artifact.game_id)

    def test_read_latest_artifact_distinguishes_absent_record_from_lost_selection(self):
        artifact = PostgameArtifact.model_validate(minimal_postgame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_store(root).write("postgame", artifact)

            with self.assertRaises(FileNotFoundError):
                read_latest_artifact(root, "postgame", "20260714-DOO-KT")

        for missing in ("file", "date directory", "kind directory"):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                stored = self.make_store(root).write("postgame", artifact)
                if missing == "file":
                    stored.path.unlink()
                elif missing == "date directory":
                    shutil.rmtree(stored.path.parent)
                else:
                    shutil.rmtree(root / "postgame")

                with self.assertRaises(ArtifactCorruptionError):
                    read_latest_artifact(root, "postgame", artifact.game_id)

    def test_read_latest_artifact_rejects_oversize_before_reading_bytes(self):
        artifact = PostgameArtifact.model_validate(minimal_postgame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stored = self.make_store(root).write("postgame", artifact)
            with stored.path.open("r+b") as handle:
                handle.truncate(16 * 1024 * 1024 + 1)

            with mock.patch.object(
                snapshots,
                "_read_all_at",
                side_effect=AssertionError("oversize artifact bytes were read"),
            ) as read_all:
                with self.assertRaises(ArtifactCorruptionError):
                    read_latest_artifact(root, "postgame", artifact.game_id)
            read_all.assert_not_called()

    def test_read_latest_artifact_rejects_noncanonical_manifest(self):
        artifact = PostgameArtifact.model_validate(minimal_postgame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_store(root).write("postgame", artifact)
            manifest = root / "manifests" / "postgame.jsonl"
            row = json.loads(manifest.read_text(encoding="utf-8"))
            manifest.write_text(json.dumps(row) + "\n", encoding="utf-8")

            with self.assertRaises(ArtifactCorruptionError):
                read_latest_artifact(root, "postgame", artifact.game_id)

    def test_manifest_canonical_revision_controls_missing_file_repair(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        changed = artifact.model_copy(update={"model_version": "kbo-v2.0.1"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            first = store.write("pregame", artifact)
            manifest = root / "manifests" / "pregame.jsonl"
            manifest_before = manifest.read_bytes()
            first.path.unlink()

            with self.assertRaises(FileExistsError):
                store.write("pregame", changed)

            self.assertFalse(first.path.exists())
            self.assertEqual(list(first.path.parent.glob("*.rev-*.json")), [])
            self.assertEqual(manifest.read_bytes(), manifest_before)

            with self.assertRaises(FileNotFoundError):
                store.write("pregame", changed, correction=True)

            self.assertFalse(first.path.exists())
            self.assertEqual(list(first.path.parent.glob("*.rev-*.json")), [])
            self.assertEqual(manifest.read_bytes(), manifest_before)

            repaired = store.write("pregame", artifact)

            self.assertEqual(repaired, first)
            self.assertEqual(first.path.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(manifest.read_bytes(), manifest_before)
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)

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

    def test_postponed_pregame_cannot_create_second_canonical(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        postponed = artifact.model_copy(
            update={
                "scheduled_first_pitch": datetime(
                    2026, 7, 15, 18, 30, tzinfo=KST
                ),
                "generated_at": datetime(2026, 7, 15, 12, 0, tzinfo=KST),
                "model_version": "kbo-v2.0.1",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            original = store.write("pregame", artifact)
            manifest_before = (root / "manifests" / "pregame.jsonl").read_bytes()
            postponed_path = (
                root
                / "pregame"
                / "2026-07-15"
                / f"{artifact.game_id}.json"
            )

            with self.assertRaises(FileExistsError):
                store.write("pregame", postponed)

            self.assertFalse(postponed_path.exists())
            self.assertEqual(original.path.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(
                (root / "manifests" / "pregame.jsonl").read_bytes(),
                manifest_before,
            )
            self.assertEqual(
                sum(not row["correction"] for row in manifest_rows(root, "pregame")),
                1,
            )

    def test_cross_date_correction_is_anchored_to_manifest_canonical(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        postponed = artifact.model_copy(
            update={
                "scheduled_first_pitch": datetime(
                    2026, 7, 15, 18, 30, tzinfo=KST
                ),
                "generated_at": datetime(2026, 7, 15, 12, 0, tzinfo=KST),
                "model_version": "kbo-v2.0.1",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            original = store.write("pregame", artifact)

            correction = store.write("pregame", postponed, correction=True)

            self.assertEqual(correction.game_date.isoformat(), "2026-07-14")
            self.assertEqual(correction.path.parent, original.path.parent)
            self.assertEqual(correction.original_revision, original.revision)
            rows = manifest_rows(root, "pregame")
            self.assertEqual(sum(not row["correction"] for row in rows), 1)
            self.assertEqual(rows[1]["game_date"], "2026-07-14")
            self.assertEqual(rows[1]["original_revision"], original.revision)
            self.assertFalse((root / "pregame" / "2026-07-15").exists())

    def test_cross_date_correction_requires_manifest_canonical_file(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        postponed = artifact.model_copy(
            update={
                "scheduled_first_pitch": datetime(
                    2026, 7, 15, 18, 30, tzinfo=KST
                ),
                "generated_at": datetime(2026, 7, 15, 12, 0, tzinfo=KST),
                "model_version": "kbo-v2.0.1",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            original = store.write("pregame", artifact)
            manifest = root / "manifests" / "pregame.jsonl"
            manifest_before = manifest.read_bytes()
            original.path.unlink()

            with self.assertRaises(FileNotFoundError):
                store.write("pregame", postponed, correction=True)

            self.assertEqual(manifest.read_bytes(), manifest_before)
            self.assertEqual(list(root.rglob("*.rev-*.json")), [])
            self.assertFalse((root / "pregame" / "2026-07-15").exists())

    def test_naive_clock_is_rejected_before_manifest_append(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            store = ArtifactStore(
                Path(tmp), clock=lambda: datetime(2026, 7, 14, 23, 45)
            )
            with self.assertRaises(ValueError):
                store.write("pregame", artifact)

    def test_symlink_nonregular_and_hard_link_targets_are_rejected(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        expected = canonical_bytes(artifact)
        target_cases = ("symlink", "directory", "fifo", "hard-link")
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
                elif target_case == "fifo":
                    os.mkfifo(target)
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

    @unittest.skipUnless(
        "fork" in multiprocessing.get_all_start_methods(),
        "requires POSIX fork multiprocessing context",
    )
    def test_process_writers_are_serialized_for_identical_and_conflicting_bytes(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        changed = artifact.model_copy(update={"model_version": "kbo-v2.0.1"})
        cases = (
            ("identical", (artifact, artifact), 2, 0),
            ("conflicting", (artifact, changed), 1, 1),
        )
        for name, candidates, expected_ok, expected_error in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                context = multiprocessing.get_context("fork")
                barrier = context.Barrier(2)
                results = context.Queue()
                processes = [
                    context.Process(
                        target=process_write_worker,
                        args=(
                            str(root),
                            candidate.model_dump(mode="python"),
                            barrier,
                            results,
                        ),
                    )
                    for candidate in candidates
                ]
                try:
                    for process in processes:
                        process.start()
                    outcomes = [results.get(timeout=15) for _ in processes]
                    for process in processes:
                        process.join(timeout=15)
                        self.assertEqual(process.exitcode, 0)
                finally:
                    for process in processes:
                        if process.is_alive():
                            process.terminate()
                            process.join(timeout=5)
                    results.close()
                    results.join_thread()

                self.assertEqual(
                    sum(outcome[0] == "ok" for outcome in outcomes), expected_ok
                )
                self.assertEqual(
                    sum(outcome[0] == "error" for outcome in outcomes),
                    expected_error,
                )
                self.assertEqual(len(manifest_rows(root, "pregame")), 1)
                canonical = (
                    root
                    / "pregame"
                    / "2026-07-14"
                    / f"{artifact.game_id}.json"
                )
                self.assertIn(
                    canonical.read_bytes(),
                    (canonical_bytes(artifact), canonical_bytes(changed)),
                )

    def test_interrupted_direct_write_leaves_fail_closed_partial(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            original_write = os.write

            def write_prefix_then_interrupt(fd, data):
                original_write(fd, data[:17])
                raise OSError("injected direct write interruption")

            with mock.patch(
                "analysis_tools.model_v2.snapshots.os.write",
                side_effect=write_prefix_then_interrupt,
            ):
                with self.assertRaises(OSError):
                    store.write("pregame", artifact)

            date_dir = root / "pregame" / "2026-07-14"
            final = date_dir / f"{artifact.game_id}.json"
            self.assertTrue(final.exists())
            self.assertEqual(final.read_bytes(), canonical_bytes(artifact)[:17])
            self.assertEqual(manifest_rows(root, "pregame"), [])

            with self.assertRaises(
                snapshots.ManualRecoveryRequiredError
            ) as retry_error:
                store.write("pregame", artifact)
            self.assertIsInstance(retry_error.exception, FileExistsError)

    def test_exact_unmanifested_final_is_repaired_on_retry(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)

            with mock.patch(
                "analysis_tools.model_v2.snapshots._ensure_manifest_record",
                side_effect=OSError("injected manifest interruption"),
            ):
                with self.assertRaises(OSError):
                    store.write("pregame", artifact)

            date_dir = root / "pregame" / "2026-07-14"
            final = date_dir / f"{artifact.game_id}.json"
            self.assertEqual(final.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(manifest_rows(root, "pregame"), [])

            stored = store.write("pregame", artifact)
            self.assertEqual(stored.path, final)
            self.assertEqual(final.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)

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

    def test_manifest_byte_line_and_source_hash_limits_fail_before_publish(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        cases = ("bytes", "line", "source-hashes")
        for limit_case in cases:
            with self.subTest(limit=limit_case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = root / "manifests" / "pregame.jsonl"
                manifest.parent.mkdir()
                patches = []
                if limit_case == "bytes":
                    patches.append(
                        mock.patch.object(snapshots, "_MAX_MANIFEST_BYTES", 128)
                    )
                    manifest.write_bytes(b"x" * 129)
                elif limit_case == "line":
                    patches.append(
                        mock.patch.object(
                            snapshots, "_MAX_MANIFEST_LINE_BYTES", 128
                        )
                    )
                    manifest.write_bytes(b"{" + b"x" * 128 + b"\n")
                else:
                    row = synthetic_manifest_row(1)
                    row["source_hashes"] = [
                        f"sha256:{index:064x}"
                        for index in range(snapshots._MAX_SOURCE_HASHES + 1)
                    ]
                    manifest.write_bytes(canonical_bytes_for_row(row))

                with ExitStack() as stack:
                    for patcher in patches:
                        stack.enter_context(patcher)
                    with self.assertRaises(ValueError):
                        self.make_store(root).write("pregame", artifact)

                self.assertFalse((root / "pregame").exists())

    def test_manifest_stream_limits_accept_exact_boundaries(self):
        row = synthetic_manifest_row(1)
        row["source_hashes"] = [
            f"sha256:{index:064x}" for index in range(snapshots._MAX_SOURCE_HASHES)
        ]
        encoded = canonical_bytes_for_row(row)
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "pregame.jsonl"
            manifest.write_bytes(encoded)
            fd = os.open(manifest, os.O_RDONLY)
            try:
                with (
                    mock.patch.object(
                        snapshots, "_MAX_MANIFEST_BYTES", len(encoded)
                    ),
                    mock.patch.object(
                        snapshots, "_MAX_MANIFEST_LINE_BYTES", len(encoded)
                    ),
                    mock.patch.object(snapshots, "_MAX_MANIFEST_ROWS", 1),
                ):
                    index = snapshots._read_manifest_index(
                        fd, "pregame", len(encoded)
                    )
            finally:
                os.close(fd)

        self.assertEqual(index.byte_size, len(encoded))
        self.assertEqual(index.prefix_size, len(encoded))
        self.assertEqual(index.prefix_digest, hashlib.sha256(encoded).digest())
        self.assertEqual(index.row_count, 1)
        self.assertIsNotNone(index.canonical("pregame", row["game_id"]))

    def test_manifest_row_limit_accepts_boundary_and_rejects_next_append(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        another = artifact.model_copy(update={"game_id": "another-game-id"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "manifests" / "pregame.jsonl"
            manifest.parent.mkdir()
            manifest.write_bytes(
                canonical_bytes_for_row(synthetic_manifest_row(1))
                + canonical_bytes_for_row(synthetic_manifest_row(2))
            )
            store = self.make_store(root)

            with mock.patch.object(snapshots, "_MAX_MANIFEST_ROWS", 3):
                stored = store.write("pregame", artifact)
                with self.assertRaises(ValueError):
                    store.write("pregame", another)

            self.assertTrue(stored.path.exists())
            self.assertFalse(stored.path.with_name(f"{another.game_id}.json").exists())
            self.assertEqual(len(manifest_rows(root, "pregame")), 3)

    def test_manifest_streams_thousands_of_rows_and_scans_once(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "manifests" / "pregame.jsonl"
            manifest.parent.mkdir()
            with manifest.open("wb") as output:
                for index in range(3_000):
                    output.write(canonical_bytes_for_row(synthetic_manifest_row(index)))

            with mock.patch(
                "analysis_tools.model_v2.snapshots._read_manifest_index",
                wraps=snapshots._read_manifest_index,
            ) as read_index:
                stored = self.make_store(root).write("pregame", artifact)

            self.assertTrue(stored.path.exists())
            self.assertEqual(read_index.call_count, 1)
            self.assertEqual(len(manifest_rows(root, "pregame")), 3_001)

    def test_manifest_prefix_same_inode_mutation_before_append_fails_closed(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        another = artifact.model_copy(update={"game_id": "another-game-id"})
        for mutation_kind in ("malformed", "valid-row"):
            with (
                self.subTest(mutation=mutation_kind),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp)
                store = self.make_store(root)
                store.write("pregame", artifact)
                manifest = root / "manifests" / "pregame.jsonl"
                prefix = manifest.read_bytes()
                original_inode = manifest.stat().st_ino

                if mutation_kind == "malformed":
                    mutated = b"[" + prefix[1:]
                else:
                    row = manifest_rows(root, "pregame")[0]
                    revision = row["revision"].encode("ascii")
                    replacement = revision[:-1] + (
                        b"0" if revision[-1:] != b"0" else b"1"
                    )
                    mutated = prefix.replace(revision, replacement, 1)
                self.assertEqual(len(mutated), len(prefix))

                original_verify = snapshots._verify_manifest_prefix
                mutated_once = False

                def mutate_then_verify(binding, index):
                    nonlocal mutated_once
                    if not mutated_once:
                        mutation_fd = os.open(manifest, os.O_RDWR)
                        try:
                            os.pwrite(mutation_fd, mutated, 0)
                            os.fsync(mutation_fd)
                        finally:
                            os.close(mutation_fd)
                        mutated_once = True
                    return original_verify(binding, index)

                with mock.patch(
                    "analysis_tools.model_v2.snapshots._verify_manifest_prefix",
                    side_effect=mutate_then_verify,
                ):
                    with self.assertRaises(snapshots.ArtifactCorruptionError):
                        store.write("pregame", another)

                self.assertTrue(mutated_once)
                self.assertEqual(manifest.stat().st_ino, original_inode)
                self.assertEqual(manifest.stat().st_size, len(prefix))

    def test_manifest_appended_range_mutation_before_postcheck_fails_closed(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        another = artifact.model_copy(update={"game_id": "another-game-id"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            store.write("pregame", artifact)
            manifest = root / "manifests" / "pregame.jsonl"
            prefix_size = manifest.stat().st_size
            original_inode = manifest.stat().st_ino
            original_verify = snapshots._verify_manifest_append
            mutated = False

            def mutate_then_verify(*args, **kwargs):
                nonlocal mutated
                if not mutated:
                    mutation_fd = os.open(manifest, os.O_RDWR)
                    try:
                        final_size = os.fstat(mutation_fd).st_size
                        os.pwrite(mutation_fd, b" ", final_size - 1)
                        os.fsync(mutation_fd)
                    finally:
                        os.close(mutation_fd)
                    mutated = True
                return original_verify(*args, **kwargs)

            with mock.patch(
                "analysis_tools.model_v2.snapshots._verify_manifest_append",
                side_effect=mutate_then_verify,
            ):
                with self.assertRaises(snapshots.ArtifactCorruptionError):
                    store.write("pregame", another)

            self.assertTrue(mutated)
            self.assertEqual(manifest.stat().st_ino, original_inode)
            self.assertGreater(manifest.stat().st_size, prefix_size)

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

    def test_manifest_path_replacement_during_unlock_fails_closed(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "manifests" / "pregame.jsonl"
            final = root / "pregame" / "2026-07-14" / f"{artifact.game_id}.json"
            original_flock = snapshots.fcntl.flock
            replaced = False

            def replace_during_unlock(fd, operation):
                nonlocal replaced
                if operation == snapshots.fcntl.LOCK_UN and not replaced:
                    manifest.unlink()
                    manifest.write_bytes(b"")
                    replaced = True
                return original_flock(fd, operation)

            with mock.patch.object(
                snapshots.fcntl, "flock", side_effect=replace_during_unlock
            ):
                with self.assertRaises(FileExistsError):
                    self.make_store(root).write("pregame", artifact)

            self.assertTrue(replaced)
            self.assertEqual(final.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(manifest.read_bytes(), b"")

            repaired = self.make_store(root).write("pregame", artifact)
            self.assertEqual(repaired.path, final)
            self.assertEqual(len(manifest_rows(root, "pregame")), 1)

    def test_manifest_validation_failures_do_not_leak_file_descriptors(self):
        descriptor_count = process_fd_count()
        if descriptor_count is None:
            self.skipTest("process fd directory is unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            root = snapshots._open_root(Path(tmp))
            try:
                baseline = process_fd_count()
                original_validate = snapshots._ManifestBinding.validate
                for failure_call in (2, 3):
                    for _ in range(40):
                        calls = 0

                        def fail_at_cleanup(binding):
                            nonlocal calls
                            calls += 1
                            if calls == failure_call:
                                raise RuntimeError("injected manifest validation failure")
                            return original_validate(binding)

                        with mock.patch.object(
                            snapshots._ManifestBinding,
                            "validate",
                            new=fail_at_cleanup,
                        ):
                            with self.assertRaisesRegex(
                                RuntimeError, "injected manifest validation failure"
                            ):
                                with snapshots._locked_manifest(root, "pregame"):
                                    pass

                gc.collect()
                self.assertEqual(process_fd_count(), baseline)
            finally:
                os.close(root.fd)

    def test_directory_chain_validation_failures_do_not_leak_file_descriptors(self):
        baseline = process_fd_count()
        if baseline is None:
            self.skipTest("process fd directory is unavailable")
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(Path(tmp))
            for _ in range(40):
                with mock.patch(
                    "analysis_tools.model_v2.snapshots._validate_directory_chain",
                    side_effect=RuntimeError("injected directory validation failure"),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "injected directory validation failure"
                    ):
                        store.write("pregame", artifact)

            gc.collect()
            self.assertEqual(process_fd_count(), baseline)

    def test_operational_error_is_preserved_when_cleanup_validation_also_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = snapshots._open_root(Path(tmp))
            original_validate = snapshots._ManifestBinding.validate
            calls = 0

            def fail_before_unlock(binding):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError("cleanup integrity failure")
                return original_validate(binding)

            try:
                with mock.patch.object(
                    snapshots._ManifestBinding,
                    "validate",
                    new=fail_before_unlock,
                ):
                    with self.assertRaisesRegex(
                        OSError, "primary operation failure"
                    ) as raised:
                        with snapshots._locked_manifest(root, "pregame"):
                            raise OSError("primary operation failure")
                self.assertTrue(
                    any(
                        "cleanup integrity failure" in note
                        for note in getattr(raised.exception, "__notes__", ())
                    )
                )
            finally:
                os.close(root.fd)

    def test_typed_store_errors_preserve_builtin_compatibility(self):
        self.assertTrue(issubclass(snapshots.ArtifactConflictError, FileExistsError))
        self.assertTrue(issubclass(snapshots.ArtifactCorruptionError, ValueError))
        self.assertTrue(issubclass(snapshots.UnsafeArtifactPathError, ValueError))
        self.assertTrue(
            issubclass(
                snapshots.ManualRecoveryRequiredError,
                snapshots.ArtifactConflictError,
            )
        )
        for error_type in (
            snapshots.ArtifactConflictError,
            snapshots.ArtifactCorruptionError,
            snapshots.UnsafeArtifactPathError,
            snapshots.ManualRecoveryRequiredError,
        ):
            self.assertTrue(issubclass(error_type, snapshots.ArtifactStoreError))

        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(snapshots.UnsafeArtifactPathError) as unsafe:
                self.make_store(root).write("../pregame", artifact)
            self.assertIsInstance(unsafe.exception, ValueError)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "manifests" / "pregame.jsonl"
            manifest.parent.mkdir()
            manifest.write_bytes(b"{broken\n")
            with self.assertRaises(snapshots.ArtifactCorruptionError) as corrupt:
                self.make_store(root).write("pregame", artifact)
            self.assertIsInstance(corrupt.exception, ValueError)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            store.write("pregame", artifact)
            changed = artifact.model_copy(update={"model_version": "kbo-v2.0.1"})
            with self.assertRaises(snapshots.ArtifactConflictError) as conflict:
                store.write("pregame", changed)
            self.assertIsInstance(conflict.exception, FileExistsError)

    def test_former_temp_path_cannot_feed_bytes_into_final(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        attacker_bytes = b"attacker-controlled temp bytes\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            date_dir = root / "pregame" / "2026-07-14"
            date_dir.mkdir(parents=True)
            attacker = date_dir / ".artifact-tmp-attacker"
            attacker.write_bytes(attacker_bytes)
            final = date_dir / f"{artifact.game_id}.json"

            with mock.patch(
                "analysis_tools.model_v2.snapshots.os.link",
                side_effect=AssertionError("publication must not use os.link"),
            ):
                stored = self.make_store(root).write("pregame", artifact)

            self.assertEqual(stored.path, final)
            self.assertEqual(final.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(attacker.read_bytes(), attacker_bytes)

    def test_date_directory_replacement_before_publication_fails_closed(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            date_dir = root / "pregame" / "2026-07-14"
            detached = root / "detached-date"
            final = date_dir / f"{artifact.game_id}.json"
            original_validate = snapshots._validate_directory_chain
            replaced = False

            def replace_before_create(chain):
                nonlocal replaced
                if not replaced and date_dir.exists() and not final.exists():
                    date_dir.rename(detached)
                    date_dir.mkdir()
                    replaced = True
                return original_validate(chain)

            with mock.patch(
                "analysis_tools.model_v2.snapshots._validate_directory_chain",
                side_effect=replace_before_create,
            ):
                with self.assertRaises(FileExistsError):
                    self.make_store(root).write("pregame", artifact)

            self.assertTrue(replaced)
            self.assertFalse(final.exists())
            self.assertEqual(list(detached.iterdir()), [])
            self.assertEqual(manifest_rows(root, "pregame"), [])

    def test_date_directory_replacement_after_write_fails_before_manifest(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            date_dir = root / "pregame" / "2026-07-14"
            detached = root / "detached-date"
            final = date_dir / f"{artifact.game_id}.json"
            detached_final = detached / final.name
            original_validate = snapshots._validate_directory_chain
            replaced = False

            def replace_after_write(chain):
                nonlocal replaced
                if not replaced and final.exists():
                    date_dir.rename(detached)
                    date_dir.mkdir()
                    replaced = True
                return original_validate(chain)

            with mock.patch(
                "analysis_tools.model_v2.snapshots._validate_directory_chain",
                side_effect=replace_after_write,
            ):
                with self.assertRaises(FileExistsError):
                    self.make_store(root).write("pregame", artifact)

            self.assertTrue(replaced)
            self.assertFalse(final.exists())
            self.assertEqual(detached_final.read_bytes(), canonical_bytes(artifact))
            self.assertEqual(manifest_rows(root, "pregame"), [])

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

    def test_manifest_rejects_duplicate_canonical_identity_across_dates(self):
        artifact = PregameArtifact.model_validate(minimal_pregame_payload())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self.make_store(root)
            stored = store.write("pregame", artifact)
            manifest = root / "manifests" / "pregame.jsonl"
            first = manifest_rows(root, "pregame")[0]
            duplicate = dict(
                first,
                game_date="2026-07-15",
                path=f"pregame/2026-07-15/{artifact.game_id}.json",
                revision="sha256:" + "e" * 64,
            )
            manifest.write_bytes(
                canonical_bytes_for_row(first)
                + canonical_bytes_for_row(duplicate)
            )

            with self.assertRaises(ValueError):
                store.write("pregame", artifact)

            self.assertEqual(stored.path.read_bytes(), canonical_bytes(artifact))
            self.assertFalse(
                (root / "pregame" / "2026-07-15" / stored.path.name).exists()
            )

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
