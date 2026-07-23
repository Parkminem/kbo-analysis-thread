import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from analysis_tools.pregame_pipeline.prepared_cache import (
    PREPARED_NAMES,
    PreparedCache,
    build_prepared_state,
    read_strict_json,
)


class PreparedCacheTest(unittest.TestCase):
    def test_write_is_canonical_idempotent_and_detects_corruption(self):
        with TemporaryDirectory() as raw:
            cache = PreparedCache(Path(raw))
            first = cache.write(date(2026, 7, 23), "player-index", {"b": 2, "a": 1})
            second = cache.write(date(2026, 7, 23), "player-index", {"a": 1, "b": 2})
            self.assertEqual(first.content_hash, second.content_hash)
            first.path.write_text(json.dumps({
                "schema_version": "pregame-prepared.v1",
                "content_hash": first.content_hash,
                "payload": {"a": 9, "b": 2},
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "prepared cache hash mismatch"):
                cache.read(date(2026, 7, 23), "player-index")

    def test_rejects_path_components(self):
        with TemporaryDirectory() as raw:
            cache = PreparedCache(Path(raw))
            with self.assertRaisesRegex(ValueError, "unsafe prepared cache name"):
                cache.write(date(2026, 7, 23), "../escape", {})

    def test_read_rejects_duplicate_keys_and_oversized_json(self):
        with TemporaryDirectory() as raw:
            cache = PreparedCache(Path(raw))
            path = cache.path_for(date(2026, 7, 23), "player-index")
            path.parent.mkdir(parents=True)
            path.write_text('{"schema_version":"pregame-prepared.v1",'
                            '"schema_version":"pregame-prepared.v1"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                cache.read(date(2026, 7, 23), "player-index")
            path.write_bytes(b"x" * (16 * 1024 * 1024 + 1))
            with self.assertRaisesRegex(ValueError, "prepared cache exceeds size limit"):
                cache.read(date(2026, 7, 23), "player-index")

    def test_build_prepared_state_requires_exact_names_and_returns_hashes(self):
        with TemporaryDirectory() as raw:
            cache = PreparedCache(Path(raw))
            payloads = {name: {"name": name} for name in PREPARED_NAMES}
            state = build_prepared_state(cache, date(2026, 7, 23), payloads)
            self.assertEqual(tuple(state), PREPARED_NAMES)
            self.assertEqual(
                {name: cache.read(date(2026, 7, 23), name).content_hash for name in PREPARED_NAMES},
                state,
            )
            with self.assertRaisesRegex(ValueError, "prepared payload set mismatch"):
                build_prepared_state(cache, date(2026, 7, 23), {"extra": {}})

    def test_read_strict_json_rejects_non_object_and_oversized_json(self):
        with TemporaryDirectory() as raw:
            path = Path(raw) / "payload.json"
            path.write_text("[]", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "JSON cache root must be an object"):
                read_strict_json(path)
            path.write_bytes(b"x" * (16 * 1024 * 1024 + 1))
            with self.assertRaisesRegex(ValueError, "JSON cache exceeds size limit"):
                read_strict_json(path)


if __name__ == "__main__":
    unittest.main()
