import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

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

    @staticmethod
    def paths(root: Path) -> tuple[Path, Path, Path]:
        return root / "main.md", root / "versions/v1-frozen.md", root / "versions/v1-frozen.json"


if __name__ == "__main__":
    unittest.main()
