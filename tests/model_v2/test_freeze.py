import hashlib
import json
import os
import subprocess
import tempfile
import threading
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest import mock

from analysis_tools.model_v2.freeze import FreezeRecord, freeze_v1


class FreezeV1Test(unittest.TestCase):
    def test_freeze_preserves_bytes_and_records_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "main.md"
            source.write_bytes(b"v1 rules\n")

            record = freeze_v1(
                source=source,
                snapshot=root / "v1-frozen.md",
                metadata=root / "v1-frozen.json",
                source_commit="abc123",
            )

            self.assertEqual((root / "v1-frozen.md").read_bytes(), source.read_bytes())
            self.assertEqual(record.source_commit, "abc123")
            self.assertEqual(
                record.sha256, hashlib.sha256(source.read_bytes()).hexdigest()
            )
            self.assertEqual(record.byte_length, len(source.read_bytes()))
            self.assertEqual(
                json.loads((root / "v1-frozen.json").read_text(encoding="utf-8")),
                {
                    "byte_length": 9,
                    "schema_version": "1.0",
                    "sha256": hashlib.sha256(b"v1 rules\n").hexdigest(),
                    "source_commit": "abc123",
                },
            )
            self.assertEqual(
                FreezeRecord.from_dict(
                    json.loads((root / "v1-frozen.json").read_text(encoding="utf-8"))
                ),
                record,
            )
            with self.assertRaises(FrozenInstanceError):
                record.sha256 = "changed"

    def test_conflicting_existing_snapshot_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            source.write_bytes(b"changed rules\n")

            with self.assertRaises(FileExistsError):
                freeze_v1(source, snapshot, metadata, "abc123")

            self.assertEqual(snapshot.read_bytes(), b"v1 rules\n")

    def test_matching_existing_pair_is_idempotent_without_rewriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            first = freeze_v1(source, snapshot, metadata, "abc123")
            snapshot_times = snapshot.stat().st_mtime_ns
            metadata_times = metadata.stat().st_mtime_ns

            second = freeze_v1(source, snapshot, metadata, "abc123")

            self.assertEqual(second, first)
            self.assertEqual(snapshot.stat().st_mtime_ns, snapshot_times)
            self.assertEqual(metadata.stat().st_mtime_ns, metadata_times)

    def test_partial_existing_pair_is_rejected_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            snapshot.parent.mkdir()
            snapshot.write_bytes(b"existing\n")

            with self.assertRaises(FileExistsError):
                freeze_v1(source, snapshot, metadata, "abc123")

            self.assertEqual(snapshot.read_bytes(), b"existing\n")
            self.assertFalse(metadata.exists())

    def test_tampered_metadata_is_rejected_without_rewriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            metadata.write_text('{"sha256":"tampered"}', encoding="utf-8")
            tampered = metadata.read_bytes()

            with self.assertRaises(FileExistsError):
                freeze_v1(source, snapshot, metadata, "abc123")

            self.assertEqual(metadata.read_bytes(), tampered)

    def test_metadata_with_unknown_fields_is_rejected_without_rewriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            tampered_metadata = json.loads(metadata.read_text(encoding="utf-8"))
            tampered_metadata["unexpected"] = True
            metadata.write_text(json.dumps(tampered_metadata), encoding="utf-8")

            with self.assertRaises(FileExistsError):
                freeze_v1(source, snapshot, metadata, "abc123")

    def test_metadata_with_duplicate_keys_is_rejected_without_rewriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            record = json.loads(metadata.read_text(encoding="utf-8"))
            sha256 = record["sha256"]
            metadata.write_text(
                '{"byte_length":9,"byte_length":9,'
                f'"schema_version":"1.0","sha256":"{sha256}",'
                '"source_commit":"abc123"}\n',
                encoding="utf-8",
            )

            with self.assertRaises(FileExistsError):
                freeze_v1(source, snapshot, metadata, "abc123")

    def test_rejects_blank_commit_missing_source_and_path_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")

            with self.assertRaises(ValueError):
                freeze_v1(source, snapshot, metadata, "  \t")
            with self.assertRaises(FileNotFoundError):
                freeze_v1(root / "missing.md", snapshot, metadata, "abc123")
            with self.assertRaises(ValueError):
                freeze_v1(source, source, metadata, "abc123")
            with self.assertRaises(ValueError):
                freeze_v1(source, snapshot, snapshot, "abc123")

    def test_rejects_hard_linked_source_and_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            snapshot.unlink()
            os.link(source, snapshot)

            with self.assertRaises(ValueError):
                freeze_v1(source, snapshot, metadata, "abc123")

    def test_rejects_hard_linked_source_and_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            metadata.unlink()
            os.link(source, metadata)

            with self.assertRaises(ValueError):
                freeze_v1(source, snapshot, metadata, "abc123")

    def test_rejects_hard_linked_snapshot_and_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            metadata.unlink()
            os.link(snapshot, metadata)

            with self.assertRaises(ValueError):
                freeze_v1(source, snapshot, metadata, "abc123")

    def test_raced_snapshot_is_not_overwritten_after_initial_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            original_open = os.open
            injected = False

            def inject_conflict(path, flags, mode=0o777):
                nonlocal injected
                if Path(path) == snapshot and not injected:
                    injected = True
                    snapshot.parent.mkdir(parents=True, exist_ok=True)
                    fd = original_open(
                        snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644
                    )
                    try:
                        os.write(fd, b"raced\n")
                    finally:
                        os.close(fd)
                return original_open(path, flags, mode)

            with mock.patch(
                "analysis_tools.model_v2.freeze.os.open", side_effect=inject_conflict
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

            self.assertEqual(snapshot.read_bytes(), b"raced\n")
            self.assertFalse(metadata.exists())

    def test_raced_metadata_leaves_a_fail_closed_partial_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            original_open = os.open
            injected = False

            def inject_conflict(path, flags, mode=0o777):
                nonlocal injected
                if Path(path) == metadata and not injected:
                    injected = True
                    fd = original_open(
                        metadata, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644
                    )
                    try:
                        os.write(fd, b"raced metadata\n")
                    finally:
                        os.close(fd)
                return original_open(path, flags, mode)

            with mock.patch(
                "analysis_tools.model_v2.freeze.os.open", side_effect=inject_conflict
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

            self.assertEqual(snapshot.read_bytes(), source.read_bytes())
            self.assertEqual(metadata.read_bytes(), b"raced metadata\n")
            with self.assertRaises(FileExistsError):
                freeze_v1(source, snapshot, metadata, "abc123")

    def test_second_output_write_failure_leaves_a_fail_closed_partial_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            original_write = os.write
            write_calls = 0

            def fail_second_write(fd, data):
                nonlocal write_calls
                write_calls += 1
                if write_calls == 2:
                    raise OSError("injected metadata write failure")
                return original_write(fd, data)

            with mock.patch(
                "analysis_tools.model_v2.freeze.os.write", side_effect=fail_second_write
            ):
                with self.assertRaises(OSError):
                    freeze_v1(source, snapshot, metadata, "abc123")

            self.assertEqual(snapshot.read_bytes(), source.read_bytes())
            self.assertTrue(metadata.exists())
            with self.assertRaises(FileExistsError):
                freeze_v1(source, snapshot, metadata, "abc123")

    def test_failed_verification_never_removes_a_replaced_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            from analysis_tools.model_v2 import freeze as freeze_module

            original_assert_owned = freeze_module._assert_owned
            replaced = False

            def replace_after_ownership_check(owner):
                nonlocal replaced
                result = original_assert_owned(owner)
                if owner.path == snapshot and not replaced:
                    replaced = True
                    snapshot.unlink()
                    snapshot.write_bytes(b"raced replacement\n")
                return result

            with mock.patch(
                "analysis_tools.model_v2.freeze._assert_owned",
                side_effect=replace_after_ownership_check,
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

            self.assertEqual(snapshot.read_bytes(), b"raced replacement\n")
            self.assertTrue(metadata.exists())

    def test_source_hard_link_replacement_during_publication_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            from analysis_tools.model_v2 import freeze as freeze_module

            original_create = freeze_module._create_exclusive

            def replace_source_after_snapshot(path, data):
                owner = original_create(path, data)
                if path == snapshot:
                    source.unlink()
                    os.link(snapshot, source)
                return owner

            with mock.patch(
                "analysis_tools.model_v2.freeze._create_exclusive",
                side_effect=replace_source_after_snapshot,
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

            self.assertTrue(snapshot.exists())

    def test_source_symlink_replacement_during_publication_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            from analysis_tools.model_v2 import freeze as freeze_module

            original_create = freeze_module._create_exclusive

            def replace_source_after_snapshot(path, data):
                owner = original_create(path, data)
                if path == snapshot:
                    source.unlink()
                    source.symlink_to(snapshot)
                return owner

            with mock.patch(
                "analysis_tools.model_v2.freeze._create_exclusive",
                side_effect=replace_source_after_snapshot,
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

            self.assertTrue(snapshot.exists())

    def test_in_place_source_mutation_during_new_publication_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            from analysis_tools.model_v2 import freeze as freeze_module

            original_verify = freeze_module._verify_published_outputs
            mutated = False

            def mutate_after_validation(*args):
                nonlocal mutated
                result = original_verify(*args)
                if not mutated:
                    mutated = True
                    source.write_bytes(b"v2 rules\n")
                return result

            with mock.patch(
                "analysis_tools.model_v2.freeze._verify_published_outputs",
                side_effect=mutate_after_validation,
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

    def test_in_place_source_mutation_during_existing_validation_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            from analysis_tools.model_v2 import freeze as freeze_module

            original_read = freeze_module._read_existing_record

            def mutate_after_validation(*args):
                result = original_read(*args)
                source.write_bytes(b"v2 rules\n")
                return result

            with mock.patch(
                "analysis_tools.model_v2.freeze._read_existing_record",
                side_effect=mutate_after_validation,
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

    def test_existing_snapshot_replacement_after_validation_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            from analysis_tools.model_v2 import freeze as freeze_module

            original_verify = freeze_module._verify_existing_identities
            replaced = False

            def replace_after_first_identity_check(*args):
                nonlocal replaced
                result = original_verify(*args)
                if not replaced:
                    replaced = True
                    snapshot.unlink()
                    snapshot.write_bytes(b"replacement\n")
                return result

            with mock.patch(
                "analysis_tools.model_v2.freeze._verify_existing_identities",
                side_effect=replace_after_first_identity_check,
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

    def test_source_mutation_after_stable_read_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            from analysis_tools.model_v2 import freeze as freeze_module

            original_stable = freeze_module._require_stable_bytes
            changed = False

            def mutate_after_source_read(fd, owner, expected):
                nonlocal changed
                result = original_stable(fd, owner, expected)
                if owner.path == source and not changed:
                    changed = True
                    source.write_bytes(b"v2 rules\n")
                return result

            with mock.patch(
                "analysis_tools.model_v2.freeze._require_stable_bytes",
                side_effect=mutate_after_source_read,
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

    def test_existing_snapshot_mutation_after_stable_read_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            from analysis_tools.model_v2 import freeze as freeze_module

            original_stable = freeze_module._require_stable_bytes
            changed = False

            def mutate_after_snapshot_read(fd, owner, expected):
                nonlocal changed
                result = original_stable(fd, owner, expected)
                if owner.path == snapshot and not changed:
                    changed = True
                    snapshot.write_bytes(b"tampered\n")
                return result

            with mock.patch(
                "analysis_tools.model_v2.freeze._require_stable_bytes",
                side_effect=mutate_after_snapshot_read,
            ):
                with self.assertRaises(FileExistsError):
                    freeze_v1(source, snapshot, metadata, "abc123")

    def test_repeated_existing_metadata_open_failures_do_not_leak_fds(self):
        fd_directory = Path("/dev/fd")
        if not fd_directory.is_dir():
            self.skipTest("descriptor count is unavailable")
        before = len(list(fd_directory.iterdir()))
        original_open = os.open

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(8):
                source = root / f"source-{index}.md"
                snapshot = root / f"snapshot-{index}.md"
                metadata = root / f"metadata-{index}.json"
                source.write_bytes(b"v1 rules\n")
                snapshot.write_bytes(b"v1 rules\n")
                metadata.write_text("{}", encoding="utf-8")

                def fail_metadata(path, flags, mode=0o777):
                    if Path(path) == metadata:
                        raise OSError("injected metadata open failure")
                    return original_open(path, flags, mode)

                with mock.patch(
                    "analysis_tools.model_v2.freeze.os.open", side_effect=fail_metadata
                ):
                    with self.assertRaises(OSError):
                        freeze_v1(source, snapshot, metadata, "abc123")

        self.assertLessEqual(len(list(fd_directory.iterdir())), before + 1)

    def test_case_folded_output_names_fail_closed_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            probe = root / "case-probe"
            probe.write_bytes(b"probe")
            if not (root / "CASE-PROBE").exists():
                self.skipTest("filesystem is case-sensitive")

            source = root / "main.md"
            snapshot = root / "V1-FROZEN"
            metadata = root / "v1-frozen"
            source.write_bytes(b"v1 rules\n")

            with self.assertRaises(FileExistsError):
                freeze_v1(source, snapshot, metadata, "abc123")

            self.assertEqual(snapshot.read_bytes(), source.read_bytes())
            self.assertTrue(metadata.exists())

    def test_concurrent_freezes_leave_a_valid_complete_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            barrier = threading.Barrier(2)
            results = []

            def freeze():
                barrier.wait()
                try:
                    results.append(("record", freeze_v1(source, snapshot, metadata, "abc123")))
                except (FileExistsError, OSError) as error:
                    results.append(("error", error))

            threads = [threading.Thread(target=freeze) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(len(results), 2)
            self.assertTrue(snapshot.is_file())
            self.assertTrue(metadata.is_file())
            self.assertEqual(snapshot.read_bytes(), source.read_bytes())
            self.assertEqual(
                FreezeRecord.from_dict(json.loads(metadata.read_text(encoding="utf-8"))),
                freeze_v1(source, snapshot, metadata, "abc123"),
            )

    def test_cli_creates_snapshot_and_reports_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")

            result = subprocess.run(
                [
                    ".venv/bin/python",
                    "tools/freeze_v1.py",
                    "--source",
                    str(source),
                    "--snapshot",
                    str(snapshot),
                    "--metadata",
                    str(metadata),
                    "--source-commit",
                    "abc123",
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            self.assertIn("abc123", result.stdout)
            self.assertEqual(snapshot.read_bytes(), source.read_bytes())

    def test_cli_reports_expected_failures_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, snapshot, metadata = self.paths(root)

            result = subprocess.run(
                [
                    ".venv/bin/python",
                    "tools/freeze_v1.py",
                    "--source",
                    str(root / "missing.md"),
                    "--snapshot",
                    str(snapshot),
                    "--metadata",
                    str(metadata),
                    "--source-commit",
                    "abc123",
                ],
                capture_output=True,
                text=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("error:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_cli_reports_conflicts_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, snapshot, metadata = self.paths(root)
            source.write_bytes(b"v1 rules\n")
            freeze_v1(source, snapshot, metadata, "abc123")
            source.write_bytes(b"changed rules\n")

            result = subprocess.run(
                [
                    ".venv/bin/python",
                    "tools/freeze_v1.py",
                    "--source",
                    str(source),
                    "--snapshot",
                    str(snapshot),
                    "--metadata",
                    str(metadata),
                    "--source-commit",
                    "abc123",
                ],
                capture_output=True,
                text=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("error:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    @staticmethod
    def paths(root: Path) -> tuple[Path, Path, Path]:
        return root / "main.md", root / "versions/v1-frozen.md", root / "versions/v1-frozen.json"


if __name__ == "__main__":
    unittest.main()
