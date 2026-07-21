import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from analysis_tools.model_v2.live_sources import (
    LiveSourceBundle,
    LiveSourceError,
    load_live_source_manifest,
    load_live_source_manifest_bytes,
)
from tests.model_v2.live_test_support import temporary_manifest


def _manifest_data(fixture):
    return json.loads(fixture.manifest.read_text(encoding="utf-8"))


def _write_manifest(fixture, manifest):
    fixture.manifest.write_text(
        json.dumps(manifest, separators=(",", ":")), encoding="utf-8"
    )


def _replace_source(fixture, payload_bytes):
    fixture.source.write_bytes(payload_bytes)
    manifest = _manifest_data(fixture)
    manifest["sources"][0]["sha256"] = (
        "sha256:" + hashlib.sha256(payload_bytes).hexdigest()
    )
    _write_manifest(fixture, manifest)


class _KeySequenceMapping(dict):
    def __init__(self, keys):
        super().__init__()
        self._keys = keys

    def __iter__(self):
        return iter(self._keys)

    def __len__(self):
        return len(self._keys)

    def __getitem__(self, _key):
        return "value"


class LiveSourceManifestTest(unittest.TestCase):
    def test_bundle_rejects_non_json_object_keys_without_leaking_type_errors(self):
        with temporary_manifest() as fixture:
            loaded = load_live_source_manifest(fixture.manifest, fixture.root)

        cases = (
            ("duplicate", _KeySequenceMapping(["same", "same"]), "duplicate"),
            ("unhashable", _KeySequenceMapping([["list-key"]]), "exact strings"),
            ("nonstring", _KeySequenceMapping([1]), "exact strings"),
        )
        for label, hostile, message in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(LiveSourceError, message):
                    LiveSourceBundle(
                        manifest=loaded.manifest,
                        repository_root=loaded.repository_root,
                        references=loaded.references,
                        payloads={"final": {"hostile": hostile}},
                    )

    def test_trusted_mapping_items_runtime_error_remains_visible(self):
        with temporary_manifest() as fixture:
            loaded = load_live_source_manifest(fixture.manifest, fixture.root)

        with patch(
            "analysis_tools.model_v2.live_sources._mapping_items",
            side_effect=RuntimeError("trusted mapping helper failure"),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "trusted mapping helper failure"
            ):
                LiveSourceBundle(
                    manifest=loaded.manifest,
                    repository_root=loaded.repository_root,
                    references=loaded.references,
                    payloads=loaded.payloads,
                )

    def test_bundle_materialization_rejects_cycles_and_excessive_depth(self):
        with temporary_manifest() as fixture:
            loaded = load_live_source_manifest(fixture.manifest, fixture.root)

        cyclic = {}
        cyclic["self"] = cyclic
        deep = {"leaf": True}
        for _index in range(70):
            deep = {"nested": deep}

        for label, payload, message in (
            ("cycle", cyclic, "cyclic live input structure"),
            ("depth", deep, "live input nesting depth exceeds 64"),
        ):
            with self.subTest(label=label):
                with self.assertRaisesRegex(LiveSourceError, message):
                    LiveSourceBundle(
                        manifest=loaded.manifest,
                        repository_root=loaded.repository_root,
                        references=loaded.references,
                        payloads={"final": payload},
                    )

    def test_bundle_allows_shared_acyclic_references(self):
        with temporary_manifest() as fixture:
            loaded = load_live_source_manifest(fixture.manifest, fixture.root)
        shared = {"value": 1}
        final_payload = loaded.payload("final")
        final_payload["shared"] = {"first": shared, "second": shared}

        rebuilt = LiveSourceBundle(
            manifest=loaded.manifest,
            repository_root=loaded.repository_root,
            references=loaded.references,
            payloads={"final": final_payload},
        )
        retained = rebuilt.payload("final")["shared"]

        self.assertEqual(retained["first"], retained["second"])
        self.assertIsNot(retained["first"], retained["second"])

    def test_trusted_path_loader_errors_remain_visible(self):
        for error_type in (
            TypeError,
            ValueError,
            ArithmeticError,
            KeyError,
            AssertionError,
            RuntimeError,
        ):
            with self.subTest(error_type=error_type.__name__), temporary_manifest() as fixture:
                message = f"trusted path loader {error_type.__name__}"
                with patch(
                    "analysis_tools.model_v2.live_sources._read_bytes",
                    side_effect=error_type(message),
                ):
                    with self.assertRaises(error_type) as captured:
                        load_live_source_manifest(fixture.manifest, fixture.root)
                self.assertIs(type(captured.exception), error_type)
                self.assertEqual(captured.exception.args, (message,))

    def test_trusted_bytes_loader_errors_remain_visible(self):
        for error_type in (
            TypeError,
            ValueError,
            ArithmeticError,
            KeyError,
            AssertionError,
            RuntimeError,
        ):
            with self.subTest(error_type=error_type.__name__), temporary_manifest() as fixture:
                message = f"trusted bytes loader {error_type.__name__}"
                with patch(
                    "analysis_tools.model_v2.live_sources._load_live_source_manifest_bytes",
                    side_effect=error_type(message),
                ):
                    with self.assertRaises(error_type) as captured:
                        load_live_source_manifest_bytes(
                            fixture.manifest.read_bytes(), fixture.root
                        )
                self.assertIs(type(captured.exception), error_type)
                self.assertEqual(captured.exception.args, (message,))

    def test_filesystem_read_errors_remain_domain_errors(self):
        with temporary_manifest() as fixture, patch.object(
            Path, "read_bytes", side_effect=OSError("untrusted read failure")
        ):
            with self.assertRaisesRegex(
                LiveSourceError, "cannot read live source manifest"
            ):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_bytes_loader_uses_the_supplied_manifest_snapshot(self):
        with temporary_manifest() as fixture:
            expected = load_live_source_manifest(fixture.manifest, fixture.root)
            actual = load_live_source_manifest_bytes(
                fixture.manifest.read_bytes(), fixture.root
            )

        self.assertEqual(actual.manifest, expected.manifest)
        self.assertEqual(actual.payload("final"), expected.payload("final"))

    def test_bundle_retains_final_payload_after_fixture_cleanup(self):
        with temporary_manifest() as fixture:
            bundle = load_live_source_manifest(fixture.manifest, fixture.root)

        self.assertEqual(bundle.phase, "FINAL")
        self.assertEqual(
            bundle.payload("final")["schema_version"],
            "kbo-pregame-snapshot.v1",
        )

    def test_rejects_source_hash_mismatch(self):
        with temporary_manifest() as fixture:
            fixture.source.write_text("{}", encoding="utf-8")

            with self.assertRaisesRegex(LiveSourceError, "hash mismatch"):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_source_outside_repository_root(self):
        with temporary_manifest(source_path="../outside.json") as fixture:
            with self.assertRaisesRegex(
                LiveSourceError, "outside repository root"
            ):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_absolute_source_path(self):
        with temporary_manifest() as fixture:
            manifest = _manifest_data(fixture)
            manifest["sources"][0]["path"] = str(fixture.source)
            _write_manifest(fixture, manifest)

            with self.assertRaisesRegex(LiveSourceError, "absolute source path"):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_symlink_escape(self):
        with temporary_manifest() as fixture:
            source_bytes = fixture.source.read_bytes()
            outside = fixture.root.parent / "outside-via-symlink.json"
            outside.write_bytes(source_bytes)
            fixture.source.unlink()
            fixture.source.symlink_to(outside)

            with self.assertRaisesRegex(
                LiveSourceError, "outside repository root"
            ):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_duplicate_manifest_key(self):
        with temporary_manifest() as fixture:
            fixture.manifest.write_text(
                '{"schema_version":"live-source-manifest.v1",'
                '"schema_version":"live-source-manifest.v1"}',
                encoding="utf-8",
            )

            with self.assertRaisesRegex(LiveSourceError, "duplicate JSON key"):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_duplicate_source_payload_key(self):
        with temporary_manifest() as fixture:
            _replace_source(fixture, b'{"schema_version":"a","schema_version":"b"}')

            with self.assertRaisesRegex(LiveSourceError, "duplicate JSON key"):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_overflowing_float_in_manifest_json(self):
        with temporary_manifest() as fixture:
            manifest_text = fixture.manifest.read_text(encoding="utf-8").rstrip()
            fixture.manifest.write_text(
                manifest_text[:-1] + ',"nested":[{"overflow":1e400}]}\n',
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                LiveSourceError, "non-finite JSON number"
            ):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_overflowing_float_nested_in_source_list(self):
        with temporary_manifest() as fixture:
            _replace_source(
                fixture,
                b'{"nested":[0,{"overflow":-1e400}]}\n',
            )

            with self.assertRaisesRegex(
                LiveSourceError, "non-finite JSON number"
            ):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_duplicate_source_id(self):
        with temporary_manifest() as fixture:
            manifest = _manifest_data(fixture)
            manifest["sources"].append(dict(manifest["sources"][0]))
            _write_manifest(fixture, manifest)

            with self.assertRaisesRegex(LiveSourceError, "duplicate source_id"):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_non_object_source_payload(self):
        with temporary_manifest() as fixture:
            _replace_source(fixture, b"[]\n")

            with self.assertRaisesRegex(LiveSourceError, "JSON object"):
                load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_invalid_hash_contracts(self):
        cases = (
            ("source", lambda value: value["sources"][0].__setitem__("sha256", "A" * 64)),
            (
                "feature",
                lambda value: value["fitted_contract"].__setitem__(
                    "feature_schema_hash", "sha256:" + "A" * 64
                ),
            ),
            (
                "parameter",
                lambda value: value["fitted_contract"].__setitem__(
                    "parameter_hash", "sha256:1234"
                ),
            ),
            (
                "artifact",
                lambda value: value["fitted_contract"].__setitem__(
                    "fitted_artifact_hash", "f" * 64
                ),
            ),
        )
        for label, mutate in cases:
            with self.subTest(label=label), temporary_manifest() as fixture:
                manifest = _manifest_data(fixture)
                mutate(manifest)
                _write_manifest(fixture, manifest)

                with self.assertRaisesRegex(LiveSourceError, "lowercase sha256"):
                    load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_non_kst_timestamps(self):
        cases = (
            ("generated-naive", "generated_at", "2026-07-21T12:00:00"),
            ("generated-utc", "generated_at", "2026-07-21T03:00:00+00:00"),
            ("captured-naive", "captured_at", "2026-07-21T12:00:00"),
            ("captured-utc", "captured_at", "2026-07-21T03:00:00+00:00"),
        )
        for label, field, timestamp in cases:
            with self.subTest(label=label), temporary_manifest() as fixture:
                manifest = _manifest_data(fixture)
                target = (
                    manifest
                    if field == "generated_at"
                    else manifest["sources"][0]
                )
                target[field] = timestamp
                _write_manifest(fixture, manifest)

                with self.assertRaisesRegex(LiveSourceError, "KST"):
                    load_live_source_manifest(fixture.manifest, fixture.root)

    def test_rejects_missing_or_wrong_final_snapshot_reference(self):
        cases = (
            ("missing", lambda value: value.__setitem__("final_snapshot_source_id", "missing")),
            (
                "wrong-kind",
                lambda value: value["sources"][0].__setitem__("kind", "pregame"),
            ),
        )
        for label, mutate in cases:
            with self.subTest(label=label), temporary_manifest() as fixture:
                manifest = _manifest_data(fixture)
                mutate(manifest)
                _write_manifest(fixture, manifest)

                with self.assertRaisesRegex(LiveSourceError, "final snapshot"):
                    load_live_source_manifest(fixture.manifest, fixture.root)

    def test_strict_models_reject_extra_and_coerced_fields(self):
        cases = (
            ("extra", lambda value: value.__setitem__("unexpected", True)),
            (
                "coerced-source-id",
                lambda value: value["sources"][0].__setitem__("source_id", 1),
            ),
            ("coerced-date", lambda value: value.__setitem__("game_date", 20260721)),
        )
        for label, mutate in cases:
            with self.subTest(label=label), temporary_manifest() as fixture:
                manifest = _manifest_data(fixture)
                mutate(manifest)
                _write_manifest(fixture, manifest)

                with self.assertRaises(LiveSourceError):
                    load_live_source_manifest(fixture.manifest, fixture.root)

    def test_bundle_mappings_are_immutable_and_payloads_are_defensive_copies(self):
        with temporary_manifest() as fixture:
            bundle = load_live_source_manifest(fixture.manifest, fixture.root)

        with self.assertRaises(TypeError):
            bundle.references["other"] = bundle.reference("final")
        with self.assertRaises(TypeError):
            bundle.payloads["final"]["games"] = ()

        first = bundle.payload("final")
        first["games"][0]["game_id"] = "changed"
        second = bundle.payload("final")
        self.assertNotEqual(second["games"][0]["game_id"], "changed")

    def test_lookup_misses_raise_live_source_error(self):
        with temporary_manifest() as fixture:
            bundle = load_live_source_manifest(fixture.manifest, fixture.root)

        for lookup in (bundle.reference, bundle.payload):
            with self.subTest(lookup=lookup.__name__):
                with self.assertRaisesRegex(LiveSourceError, "unknown source_id"):
                    lookup("missing")

    def test_lookup_rejects_string_subclass_without_hashing_it(self):
        class RaisingHashString(str):
            hash_called = False

            def __hash__(self):
                type(self).hash_called = True
                raise RuntimeError("hostile hash")

        with temporary_manifest() as fixture:
            bundle = load_live_source_manifest(fixture.manifest, fixture.root)

        for lookup in (bundle.reference, bundle.payload):
            with self.subTest(lookup=lookup.__name__):
                RaisingHashString.hash_called = False
                key = RaisingHashString("final")
                with self.assertRaisesRegex(LiveSourceError, "exact str"):
                    lookup(key)
                self.assertFalse(RaisingHashString.hash_called)


if __name__ == "__main__":
    unittest.main()
