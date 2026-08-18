from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from analysis_tools.model_v2 import live_pipeline
from analysis_tools.model_v2.live_pipeline import (
    _canonical_bytes,
    _write_immutable,
    project_live_slate,
)
from analysis_tools.model_v2.identities import IdentityError
from analysis_tools.model_v2.live_priors import LivePriorError
from analysis_tools.model_v2.market import canonical_json_hash as threshold_hash
from analysis_tools.model_v2.v1_shadow import ShadowValidationError
from tests.model_v2.live_test_support import (
    bundle as baseball_evidence,
    fitted_artifact,
    game,
)


def _json_bytes(value):
    return (
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            default=lambda item: item.isoformat()
            if isinstance(item, datetime)
            else TypeError(type(item).__name__),
        ).encode("utf-8")
        + b"\n"
    )


def _sha256(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


class _SlateFixture:
    def __init__(
        self,
        *,
        invalid_game=False,
        all_invalid=False,
        second_game=False,
        total=8.5,
        odds=None,
        with_thresholds=True,
        mode="prospective",
        with_shadow_start=False,
        with_v1_root=False,
        synthetic_evidence=False,
        nested_synthetic_marker_only=False,
        visual_nested_synthetic_marker_only=False,
    ):
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name).resolve()
        self.repository_root = self.root / "repository"
        self.repository_root.mkdir()
        self.output_root = self.root / "outputs"
        self.output_root.mkdir()
        self.report_root = self.root / "reports"
        self.report_root.mkdir()
        self.mode = mode
        self.thresholds = (
            {
                "full_game_total": total,
                "moneyline": deepcopy(odds or {"away": 1.95, "home": 1.85}),
            }
            if with_thresholds
            else None
        )

        artifact = fitted_artifact()
        self.fitted_path = self.repository_root / "fitted.json"
        fitted_bytes = _json_bytes(artifact)
        self.fitted_path.write_bytes(fitted_bytes)
        config_source = Path(__file__).resolve().parents[2] / "config" / "model_v2.yaml"
        self.config_path = self.repository_root / "model_v2.yaml"
        self.config_path.write_bytes(config_source.read_bytes())

        games = [game(unknown_hitter=all_invalid, total=total, odds=odds)]
        if invalid_game:
            bad = game(unknown_hitter=True, total=total, odds=odds)
            bad["game_id"] = "20260721-AWAY-HOME-02"
            games.append(bad)
        elif second_game:
            other = game(total=total, odds=odds)
            other["game_id"] = "20260721-AWAY-HOME-02"
            games.append(other)

        source_rows = []
        source_bytes = {}
        final_games = []
        captured_at = "2026-07-21T17:15:00+09:00"
        for index, snapshot in enumerate(games, 1):
            evidence = baseball_evidence()
            evidence_id = f"evidence-{index:02d}"
            market_id = f"market-{index:02d}"
            snapshot = deepcopy(snapshot)
            snapshot["away_starter"] = deepcopy(evidence["away"]["starter"]["identity"])
            snapshot["home_starter"] = deepcopy(evidence["home"]["starter"]["identity"])
            snapshot["referenced_source_ids"] = [evidence_id]

            evidence_payload = {
                "schema_version": "baseball-evidence.v1",
                "game_id": snapshot["game_id"],
                "away_team_id": snapshot["away_team_id"],
                "home_team_id": snapshot["home_team_id"],
                "away": deepcopy(evidence["away"]),
                "home": deepcopy(evidence["home"]),
            }
            if synthetic_evidence:
                evidence_payload.update(
                    {
                        "data_classification": "synthetic-minimum-v1",
                        "fixture_profile_contract": {
                            "name": "synthetic-minimum-v1",
                            "historical_player_rates": False,
                        },
                        "provenance": {
                            "data_classification": "synthetic-minimum-v1",
                            "original_source_hashes": {
                                "final_snapshot": "sha256:" + "1" * 64,
                                "visual_response": "sha256:" + "2" * 64,
                            },
                        },
                    }
                )
            if nested_synthetic_marker_only:
                evidence_payload["away"]["hitters"]["players"][0][
                    "fixture_profile"
                ] = "synthetic-minimum-v1"
            if visual_nested_synthetic_marker_only:
                visual_id = f"visual-{index:02d}"
                snapshot["referenced_source_ids"].append(visual_id)
                visual_payload = {
                    "schema_version": "visual-response.v1",
                    "game_id": snapshot["game_id"],
                    "away_team_id": snapshot["away_team_id"],
                    "home_team_id": snapshot["home_team_id"],
                    "away": evidence_payload["away"].pop("visual"),
                    "home": evidence_payload["home"].pop("visual"),
                }
                visual_payload["away"]["players"][0][
                    "fixture_profile"
                ] = "synthetic-minimum-v1"
                visual_path = f"sources/{visual_id}.json"
                source_bytes[visual_path] = _json_bytes(visual_payload)
                source_rows.append(
                    self._source_row(
                        visual_id,
                        "visual_response",
                        visual_path,
                        source_bytes[visual_path],
                        captured_at,
                        snapshot["game_id"],
                    )
                )

            evidence_path = f"sources/{evidence_id}.json"
            source_bytes[evidence_path] = _json_bytes(evidence_payload)
            source_rows.append(
                self._source_row(
                    evidence_id,
                    "baseball_evidence",
                    evidence_path,
                    source_bytes[evidence_path],
                    captured_at,
                    snapshot["game_id"],
                )
            )

            if with_thresholds:
                snapshot["referenced_source_ids"].append(market_id)
                market_payload = {
                    "schema_version": "market-thresholds.v1",
                    "game_id": snapshot["game_id"],
                    "thresholds": deepcopy(self.thresholds),
                }
                market_path = f"sources/{market_id}.json"
                source_bytes[market_path] = _json_bytes(market_payload)
                source_rows.append(
                    self._source_row(
                        market_id,
                        "market_thresholds",
                        market_path,
                        source_bytes[market_path],
                        captured_at,
                        snapshot["game_id"],
                    )
                )
            final_games.append(snapshot)

        final_payload = {
            "schema_version": "kbo-pregame-snapshot.v1",
            "games": final_games,
        }
        final_path = "sources/final.json"
        source_bytes[final_path] = _json_bytes(final_payload)
        source_rows.insert(
            0,
            self._source_row(
                "final",
                "final_snapshot",
                final_path,
                source_bytes[final_path],
                "2026-07-21T17:30:00+09:00",
                None,
            ),
        )
        for relative, encoded in source_bytes.items():
            target = self.repository_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)

        self.manifest_path = self.repository_root / "live-source-manifest.json"
        self.manifest = {
            "schema_version": "live-source-manifest.v1",
            "game_date": "2026-07-21",
            "generated_at": "2026-07-21T17:30:00+09:00",
            "phase": "FINAL",
            "final_snapshot_source_id": "final",
            "fitted_contract": {
                "feature_schema_hash": artifact["feature_schema_hash"],
                "parameter_hash": artifact["parameter_hash"],
                "fitted_artifact_hash": _sha256(fitted_bytes),
            },
            "sources": source_rows,
        }
        self.write_manifest()

        self.v1_root = None
        self.shadow_start_path = None
        if with_v1_root or with_shadow_start:
            self.v1_root = self.root / "v1"
            self.v1_root.mkdir()
        if with_shadow_start:
            shadow_root = self.root / "shadow"
            shadow_root.mkdir()
            self.shadow_start_path = shadow_root / "shadow-start.json"
            self.shadow_start_path.write_bytes(
                _json_bytes(
                    {
                        "schema_version": "shadow-start.v1",
                        "shadow_start": "2026-07-21T00:00:00+09:00",
                        "created_at": "2026-07-20T23:59:00+09:00",
                        "implementation_commit": "a" * 40,
                        "config_hash": _sha256(self.config_path.read_bytes()),
                        "feature_schema_hash": artifact["feature_schema_hash"],
                        "fitted_artifact_revision": _sha256(fitted_bytes),
                        "parameter_hash": artifact["parameter_hash"],
                        "v1_freeze_hash": "sha256:" + "c" * 64,
                        "artifact_store_revision": "sha256:" + "d" * 64,
                    }
                )
            )

    @staticmethod
    def _source_row(source_id, kind, path, encoded, captured_at, game_id):
        return {
            "source_id": source_id,
            "kind": kind,
            "path": path,
            "sha256": _sha256(encoded),
            "captured_at": captured_at,
            "game_id": game_id,
        }

    def write_manifest(self):
        self.manifest_path.write_bytes(_json_bytes(self.manifest))

    def replace_final_game_ids(self, game_ids):
        final_path = self.repository_root / "sources" / "final.json"
        payload = json.loads(final_path.read_text(encoding="utf-8"))
        template = payload["games"][0]
        payload["games"] = []
        for game_id in game_ids:
            row = deepcopy(template)
            row["game_id"] = game_id
            payload["games"].append(row)
        encoded = _json_bytes(payload)
        final_path.write_bytes(encoded)
        final_source = next(
            row for row in self.manifest["sources"] if row["source_id"] == "final"
        )
        final_source["sha256"] = _sha256(encoded)
        self.write_manifest()

    def arguments(self, **changes):
        values = {
            "manifest_path": self.manifest_path,
            "fitted_path": self.fitted_path,
            "config_path": self.config_path,
            "repository_root": self.repository_root,
            "mode": self.mode,
            "output_root": self.output_root,
            "report_root": self.report_root,
            "v1_root": self.v1_root,
            "shadow_start_path": self.shadow_start_path,
        }
        values.update(changes)
        return values

    def cleanup(self):
        self._temporary.cleanup()

    def write_v1_input(
        self,
        *,
        game_id="20260721-AWAY-HOME-01",
        scheduled_first_pitch="2026-07-21T18:30:00+09:00",
        generated_at="2026-07-21T17:20:00+09:00",
        stored_at="2026-07-21T17:20:05+09:00",
        freeze_hash=None,
        snapshot_hash=None,
        side="HOME",
        numeric=None,
    ):
        target = self.v1_root / "2026-07-21" / f"{game_id}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            _json_bytes(
                {
                    "schema_version": "v1-shadow-input.v1",
                    "game_id": game_id,
                    "away_team_id": "AWAY",
                    "home_team_id": "HOME",
                    "scheduled_first_pitch": scheduled_first_pitch,
                    "generated_at": generated_at,
                    "artifact_store": {
                        "revision": "sha256:" + "d" * 64,
                        "stored_at": stored_at,
                    },
                    "v1_freeze_hash": freeze_hash or "sha256:" + "c" * 64,
                    "threshold_snapshot_hash": snapshot_hash
                    or threshold_hash(self.thresholds),
                    "categorical": {
                        "side": side,
                        "run_line": {"team_id": side, "line": -1.5},
                        "first_five": side,
                        "totals": {"full_game": "over", "first_five": "over"},
                        "explicit_score": [3, 4],
                        "score_range": {"home": [3, 5], "away": [2, 4]},
                    },
                    "numeric": deepcopy(numeric or {}),
                    "narrative": {
                        "text": "HOME is the frozen V1 selection.",
                        "source_claims": ["HOME side"],
                        "source_hash": "sha256:" + "f" * 64,
                    },
                }
            )
        )
        return target


class LivePipelineTest(unittest.TestCase):
    def test_malformed_game_ids_use_unique_json_safe_ordinal_keys(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        raw_ids = ["BLOCKED-GAME-0002", [], {}, None, None, 7]
        fixture.replace_final_game_ids(raw_ids)

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(**fixture.arguments())

        expected_keys = [
            "BLOCKED-GAME-0002",
            "BLOCKED-GAME-0002-1",
            "BLOCKED-GAME-0003",
            "BLOCKED-GAME-0004",
            "BLOCKED-GAME-0005",
            "BLOCKED-GAME-0006",
        ]
        self.assertEqual(list(first["games"]), expected_keys)
        self.assertEqual(list(second["games"]), expected_keys)
        self.assertTrue(all(type(key) is str for key in first["games"]))
        self.assertEqual(first["games"], second["games"])
        self.assertEqual(
            [first["games"][key]["game_id"] for key in expected_keys],
            raw_ids,
        )
        self.assertEqual(first["counts"]["blocked"], len(first["games"]))
        self.assertEqual(first["blocked"], len(first["games"]))
        self.assertEqual(
            first["counts"],
            {
                "projected": 0,
                "blocked": len(raw_ids),
                "market_partial": 0,
            },
        )
        self.assertEqual(
            json.loads(json.dumps(first, allow_nan=False))["games"],
            first["games"],
        )

    def test_immutable_writer_handles_concurrent_identical_and_different_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            identical = {"schema_version": "test.v1", "value": 1}
            with ThreadPoolExecutor(max_workers=8) as executor:
                paths = list(
                    executor.map(
                        lambda _index: _write_immutable(
                            root, "2026-07-21", "same.json", identical
                        ),
                        range(8),
                    )
                )
            self.assertEqual(len(set(paths)), 1)
            self.assertEqual(paths[0].read_bytes(), _canonical_bytes(identical))

            barrier = threading.Barrier(2)

            def publish(value):
                barrier.wait()
                return _write_immutable(
                    root, "2026-07-21", "different.json", {"value": value}
                )

            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(publish, value) for value in (1, 2)]
                outcomes = []
                for future in futures:
                    try:
                        outcomes.append(future.result())
                    except FileExistsError as error:
                        outcomes.append(error)
            self.assertEqual(sum(isinstance(item, Path) for item in outcomes), 1)
            self.assertEqual(
                sum(isinstance(item, FileExistsError) for item in outcomes), 1
            )

    def test_immutable_writer_never_exposes_partial_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            first_write = threading.Event()
            release = threading.Event()
            real_write = __import__("os").write
            calls = 0

            def stalled_write(file_descriptor, value):
                nonlocal calls
                calls += 1
                if calls == 1:
                    size = max(1, len(value) // 2)
                    written = real_write(file_descriptor, value[:size])
                    first_write.set()
                    release.wait(5)
                    return written
                return real_write(file_descriptor, value)

            with patch("analysis_tools.model_v2.live_pipeline.os.write", stalled_write):
                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(
                        _write_immutable,
                        root,
                        "2026-07-21",
                        "artifact.json",
                        {"payload": "x" * 4096},
                    )
                    self.assertTrue(first_write.wait(5))
                    try:
                        self.assertFalse(target.exists())
                    finally:
                        release.set()
                    future.result()
            self.assertTrue(target.is_file())

    def test_immutable_writer_cleanup_never_unlinks_replacement_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            sentinel = b"outside-writer\n"

            def replace_then_fail(_file_descriptor, _value):
                if target.exists():
                    target.unlink()
                target.write_bytes(sentinel)
                raise OSError("injected write failure")

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.write",
                replace_then_fail,
            ):
                with self.assertRaisesRegex(OSError, "injected"):
                    _write_immutable(
                        root, "2026-07-21", "artifact.json", {"value": 1}
                    )
            self.assertEqual(target.read_bytes(), sentinel)

    def test_immutable_writer_never_accepts_a_substituted_temp_inode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            attacker = b"attacker-controlled\n"
            real_link = os.link
            substituted = False

            def substitute_before_publish(
                source,
                destination,
                *,
                src_dir_fd=None,
                dst_dir_fd=None,
                follow_symlinks=True,
            ):
                nonlocal substituted
                substituted = True
                os.unlink(source, dir_fd=src_dir_fd)
                attacker_fd = os.open(
                    source,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=src_dir_fd,
                )
                try:
                    os.write(attacker_fd, attacker)
                    os.fsync(attacker_fd)
                finally:
                    os.close(attacker_fd)
                return real_link(
                    source,
                    destination,
                    src_dir_fd=src_dir_fd,
                    dst_dir_fd=dst_dir_fd,
                    follow_symlinks=follow_symlinks,
                )

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.link",
                substitute_before_publish,
            ):
                with self.assertRaisesRegex(OSError, "trusted temp inode"):
                    _write_immutable(
                        root, "2026-07-21", "artifact.json", {"value": 1}
                    )

            self.assertTrue(substituted)
            self.assertEqual(target.read_bytes(), attacker)

    def test_immutable_writer_rejects_same_content_existing_file_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            value = {"schema_version": "test.v1", "value": 1}
            target = _write_immutable(
                root, "2026-07-21", "artifact.json", value
            )
            attacker = b"attacker-controlled\n"
            real_read = live_pipeline._read_fd
            swapped = False

            def replace_after_read(descriptor):
                nonlocal swapped
                encoded = real_read(descriptor)
                if not swapped:
                    swapped = True
                    target.unlink()
                    target.write_bytes(attacker)
                return encoded

            with patch(
                "analysis_tools.model_v2.live_pipeline._read_fd",
                replace_after_read,
            ):
                with self.assertRaisesRegex(OSError, "replaced"):
                    _write_immutable(
                        root, "2026-07-21", "artifact.json", value
                    )

            self.assertTrue(swapped)
            self.assertEqual(target.read_bytes(), attacker)

    def test_immutable_writer_rechecks_destination_after_directory_fsync(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "2026-07-21" / "artifact.json"
            attacker = b"attacker-controlled\n"
            real_fsync = os.fsync
            swapped = False

            def swap_after_directory_fsync(descriptor):
                nonlocal swapped
                result = real_fsync(descriptor)
                if (
                    not swapped
                    and stat.S_ISDIR(os.fstat(descriptor).st_mode)
                    and target.exists()
                ):
                    swapped = True
                    target.unlink()
                    target.write_bytes(attacker)
                return result

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.fsync",
                swap_after_directory_fsync,
            ):
                with self.assertRaisesRegex(OSError, "replaced"):
                    _write_immutable(
                        root,
                        "2026-07-21",
                        "artifact.json",
                        {"value": 1},
                    )

            self.assertTrue(swapped)
            self.assertEqual(target.read_bytes(), attacker)

    def test_immutable_writer_closes_owned_root_on_component_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            real_open = os.open
            root_descriptor = None

            def record_root(path, flags, *args, dir_fd=None, **kwargs):
                nonlocal root_descriptor
                descriptor = real_open(
                    path, flags, *args, dir_fd=dir_fd, **kwargs
                )
                if dir_fd is None and Path(path) == root:
                    root_descriptor = descriptor
                return descriptor

            with patch(
                "analysis_tools.model_v2.live_pipeline.os.open", record_root
            ):
                with self.assertRaises(IdentityError):
                    _write_immutable(root, "..", "artifact.json", {"value": 1})

            if root_descriptor is not None:
                with self.assertRaises(OSError):
                    os.fstat(root_descriptor)

    def test_immutable_writer_cleanup_failures_close_every_descriptor(self):
        for failure in ("stat", "unlink", "fsync"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                opened = []
                unlinked = False
                real_open = os.open
                real_stat = os.stat
                real_unlink = os.unlink
                real_fsync = os.fsync

                def record_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                def fail_stat(path, *args, **kwargs):
                    if failure == "stat" and str(path).endswith(".tmp"):
                        raise OSError("injected cleanup stat failure")
                    return real_stat(path, *args, **kwargs)

                def fail_unlink(path, *args, **kwargs):
                    nonlocal unlinked
                    if str(path).endswith(".tmp"):
                        if failure == "unlink":
                            raise OSError("injected cleanup unlink failure")
                        result = real_unlink(path, *args, **kwargs)
                        unlinked = True
                        return result
                    return real_unlink(path, *args, **kwargs)

                def fail_fsync(descriptor):
                    if failure == "fsync" and unlinked:
                        raise OSError("injected cleanup fsync failure")
                    return real_fsync(descriptor)

                with patch(
                    "analysis_tools.model_v2.live_pipeline.os.open", record_open
                ), patch(
                    "analysis_tools.model_v2.live_pipeline.os.stat", fail_stat
                ), patch(
                    "analysis_tools.model_v2.live_pipeline.os.unlink", fail_unlink
                ), patch(
                    "analysis_tools.model_v2.live_pipeline.os.fsync", fail_fsync
                ):
                    with self.assertRaisesRegex(OSError, "cleanup"):
                        _write_immutable(
                            root,
                            "2026-07-21",
                            "artifact.json",
                            {"value": failure},
                        )

                self.assertGreaterEqual(len(opened), 3)
                for descriptor in set(opened):
                    with self.assertRaises(OSError):
                        os.fstat(descriptor)

    def test_one_invalid_game_is_blocked_without_discarding_good_game(self):
        fixture = _SlateFixture(invalid_game=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(
            (result["projected"], result["blocked"], result["market_partial"]),
            (1, 1, 0),
        )
        self.assertEqual(
            result["counts"],
            {"projected": 1, "blocked": 1, "market_partial": 0},
        )
        games = result["games"]
        self.assertEqual(
            list(games),
            ["20260721-AWAY-HOME-01", "20260721-AWAY-HOME-02"],
        )
        serialized = json.loads(json.dumps(result, allow_nan=False))
        self.assertEqual(list(serialized["games"]), list(games))
        self.assertEqual(games["20260721-AWAY-HOME-02"]["status"], "blocked")
        self.assertTrue(Path(games["20260721-AWAY-HOME-01"]["artifact_path"]).is_file())

    def test_all_blocked_slate_preserves_validated_manifest_game_date(self):
        fixture = _SlateFixture(all_invalid=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertIn("game_date", result)
        self.assertEqual(result["game_date"], "2026-07-21")

    def test_output_root_does_not_change_baseball_or_draw_hashes(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        second_output = fixture.root / "outputs-copy"
        second_output.mkdir()

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(
            **fixture.arguments(
                output_root=second_output,
                report_root=fixture.root / "reports-copy",
            )
        )

        first_game = first["games"]["20260721-AWAY-HOME-01"]
        second_game = second["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual(first_game["baseball_hash"], second_game["baseball_hash"])
        self.assertEqual(first_game["draw_hash"], second_game["draw_hash"])

    def test_fitted_contract_mismatch_is_fatal_before_any_output(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.manifest["fitted_contract"]["parameter_hash"] = "sha256:" + "f" * 64
        fixture.write_manifest()

        with self.assertRaisesRegex(LivePriorError, "fitted contract mismatch"):
            project_live_slate(**fixture.arguments())

        self.assertEqual(list(fixture.output_root.iterdir()), [])
        self.assertFalse((fixture.shadow_start_path.parent / "enrollment.jsonl").exists())

    def test_market_changes_do_not_change_baseball_projection(self):
        first_fixture = _SlateFixture(total=8.5, odds={"away": 1.95, "home": 1.85})
        second_fixture = _SlateFixture(total=9.5, odds={"away": 2.15, "home": 1.65})
        self.addCleanup(first_fixture.cleanup)
        self.addCleanup(second_fixture.cleanup)

        first = project_live_slate(**first_fixture.arguments())
        second = project_live_slate(**second_fixture.arguments())
        first_artifact = json.loads(
            Path(first["games"]["20260721-AWAY-HOME-01"]["artifact_path"]).read_text()
        )
        second_artifact = json.loads(
            Path(second["games"]["20260721-AWAY-HOME-01"]["artifact_path"]).read_text()
        )

        self.assertEqual(
            first_artifact["baseball_projection"],
            second_artifact["baseball_projection"],
        )
        self.assertNotEqual(
            first_artifact["market_evaluation"],
            second_artifact["market_evaluation"],
        )

    def test_artifact_preserves_priority_context_for_postgame_audit(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())
        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )

        self.assertEqual(
            set(artifact["priority_context"]),
            {
                "priority_guardrails",
                "run_conversion_gate",
                "bullpen_tail_risk",
                "bullpen_confidence",
                "starter_survival",
                "starter_sample",
                "starter_collapse",
            },
        )
        self.assertEqual(
            set(artifact["priority_context"]["run_conversion_gate"]),
            {"home", "away"},
        )
        bullpen_tail_risk = artifact["priority_context"]["bullpen_tail_risk"]
        self.assertEqual(
            bullpen_tail_risk,
            {
                "away": {
                    "risk": 0.21278323083333336,
                    "variance_weight": 0.45,
                    "effective_sigma": 0.09575245387500002,
                },
                "home": {
                    "risk": 0.21278323083333336,
                    "variance_weight": 0.45,
                    "effective_sigma": 0.09575245387500002,
                },
            },
        )
        for side in ("home", "away"):
            evidence = bullpen_tail_risk[side]
            self.assertEqual(
                set(evidence),
                {"risk", "variance_weight", "effective_sigma"},
            )
            self.assertTrue(
                all(math.isfinite(value) for value in evidence.values())
            )
            self.assertGreaterEqual(evidence["risk"], 0.0)
            self.assertLessEqual(evidence["risk"], 1.0)
            self.assertGreaterEqual(evidence["variance_weight"], 0.0)
            self.assertLessEqual(evidence["variance_weight"], 1.0)
            self.assertGreaterEqual(evidence["effective_sigma"], 0.0)
            self.assertLessEqual(evidence["effective_sigma"], 1.0)
            self.assertEqual(
                evidence["effective_sigma"],
                evidence["variance_weight"] * evidence["risk"],
            )
        starter_survival = artifact["priority_context"]["starter_survival"]
        self.assertEqual(
            starter_survival,
            {
                "away": {
                    "expected_outs": 15.346153846153847,
                    "exit_before_5": 0.24999999999999997,
                    "uncertainty": 0.7805269706572074,
                },
                "home": {
                    "expected_outs": 15.346153846153847,
                    "exit_before_5": 0.24999999999999997,
                    "uncertainty": 0.7805269706572074,
                },
            },
        )
        for side in ("home", "away"):
            evidence = starter_survival[side]
            self.assertEqual(
                set(evidence),
                {"expected_outs", "exit_before_5", "uncertainty"},
            )
            self.assertTrue(
                all(
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                    for value in evidence.values()
                )
            )
            self.assertGreaterEqual(evidence["expected_outs"], 0.0)
            self.assertLessEqual(evidence["expected_outs"], 27.0)
            self.assertGreaterEqual(evidence["exit_before_5"], 0.0)
            self.assertLessEqual(evidence["exit_before_5"], 1.0)
            self.assertGreaterEqual(evidence["uncertainty"], 0.0)

    def test_replay_never_writes_shadow_enrollment(self):
        fixture = _SlateFixture(mode="replay", with_shadow_start=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(
            result["shadow"],
            {
                "eligible": False,
                "enrolled": False,
                "reason": "retrospective_replay",
            },
        )
        self.assertFalse((fixture.shadow_start_path.parent / "enrollment.jsonl").exists())

    def test_replay_uses_available_v1_for_comparison_without_shadow_epoch(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(artifact["comparison"]["authority"]["production"], "V1")
        self.assertEqual(result["shadow"]["reason"], "retrospective_replay")

    def test_prospective_without_shadow_epoch_still_compares_available_v1(self):
        fixture = _SlateFixture(with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(artifact["comparison"]["authority"]["production"], "V1")
        self.assertEqual(result["shadow"]["reason"], "shadow_start_unavailable")

    def test_missing_v1_keeps_comparison_authority_unavailable(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(
            artifact["comparison"]["authority"]["production"], "unavailable"
        )

    def test_prospective_shadow_enrollment_is_validated_and_idempotent(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(**fixture.arguments())

        self.assertEqual(first["shadow"]["reason"], "enrolled")
        self.assertEqual(second["shadow"], first["shadow"])
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_synthetic_prospective_compares_v1_without_shadow_writes(self):
        fixture = _SlateFixture(
            with_shadow_start=True,
            synthetic_evidence=True,
        )
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        game_result = result["games"]["20260721-AWAY-HOME-01"]
        artifact = json.loads(
            Path(game_result["artifact_path"]).read_text(encoding="utf-8")
        )
        expected_status = {
            "eligible": False,
            "enrolled": False,
            "reason": "input_not_prospective_eligible",
        }
        self.assertFalse(game_result["prospective_eligible"])
        self.assertEqual(game_result["shadow"], expected_status)
        self.assertEqual(result["shadow"], expected_status)
        self.assertEqual(
            artifact["comparison"]["authority"]["production"], "V1"
        )
        self.assertFalse(tuple(fixture.output_root.rglob("*.shadow.json")))
        self.assertFalse(
            (fixture.shadow_start_path.parent / "enrollment.jsonl").exists()
        )

    def test_nested_synthetic_marker_attack_creates_no_shadow_files(self):
        fixture = _SlateFixture(
            with_shadow_start=True,
            nested_synthetic_marker_only=True,
        )
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        game_result = result["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(game_result["status"], "blocked")
        self.assertEqual(game_result["error"]["type"], "LiveInputError")
        self.assertIn(
            "nested synthetic marker conflicts with top-level classification",
            game_result["error"]["message"],
        )
        self.assertFalse(game_result["prospective_eligible"])
        self.assertFalse(tuple(fixture.output_root.rglob("*.shadow.json")))
        self.assertFalse(
            (fixture.shadow_start_path.parent / "enrollment.jsonl").exists()
        )

    def test_visual_synthetic_marker_attack_creates_no_shadow_files(self):
        fixture = _SlateFixture(
            with_shadow_start=True,
            visual_nested_synthetic_marker_only=True,
        )
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        game_result = result["games"]["20260721-AWAY-HOME-01"]
        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(game_result["status"], "blocked")
        self.assertEqual(game_result["error"]["type"], "LiveInputError")
        self.assertIn("source_id=visual-01", game_result["error"]["message"])
        self.assertIn(
            "nested synthetic marker conflicts with top-level classification",
            game_result["error"]["message"],
        )
        self.assertFalse(tuple(fixture.output_root.rglob("*.shadow.json")))
        self.assertFalse(
            (fixture.shadow_start_path.parent / "enrollment.jsonl").exists()
        )

    def test_shadow_artifact_hash_is_reproducible_across_output_roots(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()
        second_output = fixture.root / "outputs-copy"
        second_report = fixture.root / "reports-copy"

        first = project_live_slate(**fixture.arguments())
        second = project_live_slate(
            **fixture.arguments(
                output_root=second_output,
                report_root=second_report,
            )
        )

        first_shadow = first["games"]["20260721-AWAY-HOME-01"]["shadow"]
        second_shadow = second["games"]["20260721-AWAY-HOME-01"]["shadow"]
        self.assertEqual(first_shadow["artifact_hash"], second_shadow["artifact_hash"])
        self.assertNotEqual(
            first_shadow["v2_artifact_path"], second_shadow["v2_artifact_path"]
        )
        for result, status in ((first, first_shadow), (second, second_shadow)):
            artifact = json.loads(
                Path(status["v2_artifact_path"]).read_text(encoding="utf-8")
            )
            self.assertNotIn("projection_artifact_path", artifact)
            self.assertEqual(
                artifact["projection_artifact_id"],
                "2026-07-21/20260721-AWAY-HOME-01.json",
            )
            projection_path = Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            )
            self.assertEqual(
                artifact["projection_artifact_hash"],
                _sha256(projection_path.read_bytes()),
            )
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_shadow_uses_canonical_compiled_threshold_hash(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        shadow = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["shadow"][
                    "v2_artifact_path"
                ]
            ).read_text()
        )
        self.assertEqual(
            shadow["threshold_snapshot_hash"], threshold_hash(fixture.thresholds)
        )

    def test_shadow_rejects_v1_threshold_hash_that_does_not_match_compiled(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(snapshot_hash="sha256:" + "9" * 64)

        with self.assertRaisesRegex(ShadowValidationError, "threshold snapshot"):
            project_live_slate(**fixture.arguments())

        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertFalse(ledger.exists())

    def test_shadow_hashes_empty_compiled_thresholds(self):
        fixture = _SlateFixture(with_shadow_start=True, with_thresholds=False)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()

        result = project_live_slate(**fixture.arguments())

        shadow = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["shadow"][
                    "v2_artifact_path"
                ]
            ).read_text()
        )
        self.assertEqual(shadow["threshold_snapshot_hash"], threshold_hash(None))
        self.assertTrue(result["shadow"]["enrolled"])

    def test_replay_blocks_post_pitch_v1_before_comparison(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(
            generated_at="2026-07-21T18:30:00+09:00",
            stored_at="2026-07-21T18:30:01+09:00",
        )

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(
            result["games"]["20260721-AWAY-HOME-01"]["error"]["type"],
            "LiveInputError",
        )

    def test_all_v1_freshness_timestamps_are_strictly_pregame_kst(self):
        cases = (
            ("replay", False, "captured_at", "2026-07-21T18:30:00+09:00"),
            ("prospective", False, "generated_at", "2026-07-21T09:00:00Z"),
            ("prospective", True, "stored_at", "2026-07-21T18:30:00+09:00"),
        )
        for mode, with_epoch, field, value in cases:
            with self.subTest(mode=mode, with_epoch=with_epoch, field=field):
                fixture = _SlateFixture(
                    mode=mode,
                    with_shadow_start=with_epoch,
                    with_v1_root=True,
                )
                self.addCleanup(fixture.cleanup)
                path = fixture.write_v1_input()
                payload = json.loads(path.read_text(encoding="utf-8"))
                if field == "stored_at":
                    payload["artifact_store"][field] = value
                else:
                    payload.setdefault("freshness", {})[field] = value
                path.write_bytes(_json_bytes(payload))

                result = project_live_slate(**fixture.arguments())

                self.assertEqual(
                    (result["projected"], result["blocked"]),
                    (0, 1),
                )
                self.assertEqual(
                    result["games"]["20260721-AWAY-HOME-01"]["error"]["type"],
                    "LiveInputError",
                )

    def test_replay_strictly_rejects_nonfinite_and_duplicate_v1_json(self):
        for corruption in ("nonfinite", "duplicate"):
            with self.subTest(corruption=corruption):
                fixture = _SlateFixture(mode="replay", with_v1_root=True)
                self.addCleanup(fixture.cleanup)
                path = fixture.write_v1_input(
                    numeric={"win_probability": float("nan")}
                    if corruption == "nonfinite"
                    else None
                )
                if corruption == "duplicate":
                    marker = '"game_id":"20260721-AWAY-HOME-01"'
                    body = path.read_text(encoding="utf-8")
                    path.write_text(
                        body.replace(marker, marker + "," + marker, 1),
                        encoding="utf-8",
                    )

                result = project_live_slate(**fixture.arguments())

                self.assertEqual((result["projected"], result["blocked"]), (0, 1))

    def test_v1_team_identity_mismatch_is_a_game_local_block(self):
        fixture = _SlateFixture(mode="replay", with_v1_root=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(side="OTHER")

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        self.assertEqual(
            result["games"]["20260721-AWAY-HOME-01"]["error"]["type"],
            "IdentityError",
        )

    def test_bad_v1_capture_blocks_one_game_while_good_game_enrolls(self):
        fixture = _SlateFixture(second_game=True, with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(game_id="20260721-AWAY-HOME-01")
        fixture.write_v1_input(
            game_id="20260721-AWAY-HOME-02",
            freeze_hash="sha256:" + "9" * 64,
        )

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (1, 1))
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_corrupt_enrollment_ledger_remains_slate_fatal(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()
        ledger = fixture.shadow_start_path.parent / "enrollment.jsonl"
        ledger.write_text("not-json\n", encoding="utf-8")

        with self.assertRaisesRegex(ShadowValidationError, "ledger"):
            project_live_slate(**fixture.arguments())

    def test_fitted_file_is_read_once_as_one_immutable_snapshot(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        original_read_bytes = Path.read_bytes
        first = fixture.fitted_path.read_bytes()
        replacement = _json_bytes(fitted_artifact(starter_outs=16.0))
        reads = 0

        def replace_after_first(path):
            nonlocal reads
            if path == fixture.fitted_path:
                reads += 1
                return first if reads == 1 else replacement
            return original_read_bytes(path)

        with patch.object(Path, "read_bytes", replace_after_first):
            result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text()
        )
        self.assertEqual(reads, 1)
        self.assertEqual(
            artifact["provenance"]["fitted_artifact_revision"], _sha256(first)
        )

    def test_manifest_and_config_each_use_one_bytes_snapshot_for_parse_and_hash(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        original_read_bytes = Path.read_bytes
        original_read_text = Path.read_text
        snapshots = {
            fixture.manifest_path: fixture.manifest_path.read_bytes(),
            fixture.config_path: fixture.config_path.read_bytes(),
        }
        reads = {path: 0 for path in snapshots}

        def snapshot_once(path):
            if path in snapshots:
                reads[path] += 1
                if reads[path] > 1:
                    return b"not valid after replacement"
                return snapshots[path]
            return original_read_bytes(path)

        def forbid_text_reread(path, *args, **kwargs):
            if path == fixture.config_path:
                raise AssertionError("config must load from its bytes snapshot")
            return original_read_text(path, *args, **kwargs)

        with patch.object(Path, "read_bytes", snapshot_once), patch.object(
            Path, "read_text", forbid_text_reread
        ):
            result = project_live_slate(**fixture.arguments())

        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text()
        )
        self.assertEqual(reads, {path: 1 for path in snapshots})
        self.assertEqual(
            artifact["provenance"]["manifest_hash"],
            _sha256(snapshots[fixture.manifest_path]),
        )
        self.assertEqual(
            artifact["provenance"]["config_hash"],
            _sha256(snapshots[fixture.config_path]),
        )

    def test_output_and_report_roots_must_not_overlap(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)

        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(
                **fixture.arguments(report_root=fixture.output_root / "reports")
            )
        self.assertEqual(list(fixture.output_root.iterdir()), [])

    def test_output_shadow_and_v1_roots_are_pairwise_separate_before_writes(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        shadow_root = fixture.shadow_start_path.parent

        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(
                **fixture.arguments(output_root=shadow_root)
            )
        self.assertFalse((shadow_root / "2026-07-21").exists())

        nested_v1 = fixture.output_root / "v1"
        nested_v1.mkdir()
        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(**fixture.arguments(v1_root=nested_v1))
        self.assertFalse((fixture.output_root / "2026-07-21").exists())

    def test_symlink_alias_between_input_and_output_roots_is_rejected(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        alias = fixture.root / "v1-output-alias"
        alias.symlink_to(fixture.output_root, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "separate"):
            project_live_slate(**fixture.arguments(v1_root=alias))

        self.assertEqual(list(fixture.output_root.iterdir()), [])

    def test_writable_lexical_roots_reject_symlinks(self):
        for root_name in ("output", "report", "shadow"):
            with self.subTest(root=root_name):
                fixture = _SlateFixture(with_shadow_start=root_name == "shadow")
                self.addCleanup(fixture.cleanup)
                arguments = fixture.arguments()
                if root_name == "shadow":
                    real_root = fixture.shadow_start_path.parent
                    alias = fixture.root / "shadow-alias"
                    alias.symlink_to(real_root, target_is_directory=True)
                    arguments["shadow_start_path"] = alias / "shadow-start.json"
                else:
                    real_root = (
                        fixture.output_root
                        if root_name == "output"
                        else fixture.report_root
                    )
                    alias = fixture.root / f"{root_name}-alias"
                    alias.symlink_to(real_root, target_is_directory=True)
                    arguments[f"{root_name}_root"] = alias

                with self.assertRaisesRegex(ValueError, "symlink"):
                    project_live_slate(**arguments)

    def test_output_root_replacement_after_pin_cannot_redirect_artifacts(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        pinned_output = fixture.root / "pinned-output"
        outside = fixture.root / "outside-output"
        real_write = live_pipeline._write_immutable
        swapped = False

        def swap_then_write(root, directory, filename, value):
            nonlocal swapped
            if not swapped:
                swapped = True
                fixture.output_root.rename(pinned_output)
                outside.mkdir()
                fixture.output_root.symlink_to(outside, target_is_directory=True)
            return real_write(root, directory, filename, value)

        with patch(
            "analysis_tools.model_v2.live_pipeline._write_immutable",
            swap_then_write,
        ):
            with self.assertRaisesRegex(OSError, "root.*replaced"):
                project_live_slate(**fixture.arguments())

        self.assertTrue(swapped)
        self.assertFalse((outside / "2026-07-21").exists())

    def test_shadow_root_replacement_after_pin_cannot_redirect_epoch_or_ledger(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input()
        shadow_root = fixture.shadow_start_path.parent
        pinned_shadow = fixture.root / "pinned-shadow"
        outside = fixture.root / "outside-shadow"
        epoch_bytes = fixture.shadow_start_path.read_bytes()
        real_load = live_pipeline.load_shadow_start
        swapped = False

        def swap_then_load(path, **kwargs):
            nonlocal swapped
            if not swapped:
                swapped = True
                shadow_root.rename(pinned_shadow)
                outside.mkdir()
                (outside / "shadow-start.json").write_bytes(epoch_bytes)
                shadow_root.symlink_to(outside, target_is_directory=True)
            return real_load(path, **kwargs)

        with patch(
            "analysis_tools.model_v2.live_pipeline.load_shadow_start",
            swap_then_load,
        ):
            with self.assertRaisesRegex(OSError, "root.*replaced"):
                project_live_slate(**fixture.arguments())

        self.assertFalse((outside / "enrollment.jsonl").exists())
        self.assertFalse(list(outside.glob("*.shadow.json")))

    def test_symlinked_output_descendant_is_rejected_without_outside_write(self):
        fixture = _SlateFixture()
        self.addCleanup(fixture.cleanup)
        outside = fixture.root / "outside-descendant"
        outside.mkdir()
        (fixture.output_root / "2026-07-21").symlink_to(
            outside, target_is_directory=True
        )

        with self.assertRaises(OSError):
            project_live_slate(**fixture.arguments())

        self.assertEqual(list(outside.iterdir()), [])

    def test_pinned_root_descriptors_close_on_success_and_error(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                fixture = _SlateFixture(with_shadow_start=True)
                self.addCleanup(fixture.cleanup)
                fixture.write_v1_input()
                roots = {
                    fixture.output_root.resolve(): "output",
                    fixture.report_root.resolve(): "report",
                    fixture.shadow_start_path.parent.resolve(): "shadow",
                }
                opened = {}
                real_open = os.open

                if fail:
                    outside = fixture.root / "fd-error-outside"
                    outside.mkdir()
                    (fixture.output_root / "2026-07-21").symlink_to(
                        outside, target_is_directory=True
                    )

                def record_root_open(path, flags, *args, dir_fd=None, **kwargs):
                    descriptor = real_open(
                        path, flags, *args, dir_fd=dir_fd, **kwargs
                    )
                    if dir_fd is None and flags & os.O_DIRECTORY:
                        candidate = Path(path)
                        if candidate in roots:
                            opened[roots[candidate]] = descriptor
                    return descriptor

                with patch(
                    "analysis_tools.model_v2.live_pipeline.os.open",
                    record_root_open,
                ):
                    if fail:
                        with self.assertRaises(OSError):
                            project_live_slate(**fixture.arguments())
                    else:
                        project_live_slate(**fixture.arguments())

                self.assertEqual(set(opened), {"output", "report", "shadow"})
                for descriptor in opened.values():
                    with self.assertRaises(OSError):
                        os.fstat(descriptor)

    def test_shadow_identity_failure_blocks_before_projection_publication(self):
        fixture = _SlateFixture(with_shadow_start=True)
        self.addCleanup(fixture.cleanup)
        fixture.write_v1_input(
            scheduled_first_pitch="2026-07-21T19:30:00+09:00"
        )

        result = project_live_slate(**fixture.arguments())

        self.assertEqual((result["projected"], result["blocked"]), (0, 1))
        artifact = json.loads(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(artifact["status"], "blocked")
        self.assertFalse((fixture.shadow_start_path.parent / "enrollment.jsonl").exists())

    def test_missing_thresholds_preserves_baseball_as_market_partial(self):
        fixture = _SlateFixture(with_thresholds=False)
        self.addCleanup(fixture.cleanup)

        result = project_live_slate(**fixture.arguments())

        self.assertEqual(
            (result["projected"], result["blocked"], result["market_partial"]),
            (1, 0, 1),
        )
        self.assertEqual(
            result["games"]["20260721-AWAY-HOME-01"]["market_status"],
            "unavailable",
        )
        self.assertTrue(
            Path(
                result["games"]["20260721-AWAY-HOME-01"]["artifact_path"]
            ).is_file()
        )


if __name__ == "__main__":
    unittest.main()
