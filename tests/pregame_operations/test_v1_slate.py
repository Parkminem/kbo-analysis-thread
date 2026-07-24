from copy import deepcopy
import ctypes
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from analysis_tools.pregame_operations import v1_slate as v1_slate_module
from analysis_tools.pregame_operations.v1_slate import (
    materialize_v1_captures,
    validate_v1_slate,
)
from analysis_tools.pregame_pipeline.v1_adapter import validate_v1_binding


GAME_DATE = "2026-07-24"
GENERATED_AT = "2026-07-24T17:50:00+09:00"
STORED_AT = "2026-07-24T17:55:00+09:00"
FROZEN_HASH = "sha256:" + "1" * 64
V1_FREEZE_HASH = "sha256:" + "2" * 64
ARTIFACT_STORE_REVISION = "sha256:" + "3" * 64


def _game(game_id, away_team_id, home_team_id, index):
    return {
        "game_id": game_id,
        "side": away_team_id,
        "run_line": {"team_id": away_team_id, "line": -1.5},
        "first_five": away_team_id,
        "totals": {"full_game": "under", "first_five": "over"},
        "explicit_score": [5 + index, 2 + index],
        "priority_scores": [
            {
                "product": "full_game_side",
                "selection": f"{away_team_id} win",
                "score": 80 + index,
            }
        ],
        "narrative": f"{away_team_id} retains the pregame edge.",
    }


def _binding_entry(game_id, away_team_id, home_team_id, index):
    return {
        "game_id": game_id,
        "away_team_id": away_team_id,
        "home_team_id": home_team_id,
        "scheduled_first_pitch": f"{GAME_DATE}T18:{30 + index:02d}:00+09:00",
        "frozen_input_hash": FROZEN_HASH,
        "v1_freeze_hash": V1_FREEZE_HASH,
        "threshold_snapshot_hash": "sha256:" + str(4 + index) * 64,
        "artifact_store_revision": ARTIFACT_STORE_REVISION,
    }


class V1SlateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / "v1-captures"
        games = (
            ("20260724-NC-SSG", "NC", "SSG"),
            ("20260724-KIA-LT", "KIA", "LT"),
            ("20260724-LG-DOO", "LG", "DOO"),
            ("20260724-KT-HH", "KT", "HH"),
            ("20260724-KW-SAM", "KW", "SAM"),
        )
        self.slate = {
            "schema_version": "v1-pregame-slate.v1",
            "game_date": GAME_DATE,
            "frozen_input_hash": FROZEN_HASH,
            "generated_at": GENERATED_AT,
            "games": [
                _game(game_id, away_team_id, home_team_id, index)
                for index, (game_id, away_team_id, home_team_id) in enumerate(
                    games
                )
            ],
        }
        self.binding = {
            game_id: _binding_entry(
                game_id, away_team_id, home_team_id, index
            )
            for index, (game_id, away_team_id, home_team_id) in enumerate(
                games
            )
        }

    def materialize(
        self, slate=None, binding=None, output=None, *, stored_at=STORED_AT
    ):
        return materialize_v1_captures(
            self.slate if slate is None else slate,
            self.binding if binding is None else binding,
            self.output if output is None else output,
            stored_at=stored_at,
        )

    def test_materializes_all_games_with_canonical_binding(self):
        root = self.materialize()

        self.assertEqual(root, self.output)
        self.assertEqual(len(list(root.glob("*.json"))), 5)
        payload = json.loads(
            (root / "20260724-NC-SSG.json").read_text(encoding="utf-8")
        )
        self.assertEqual(payload["away_team_id"], "NC")
        self.assertEqual(payload["home_team_id"], "SSG")
        self.assertEqual(
            payload["scheduled_first_pitch"],
            self.binding["20260724-NC-SSG"]["scheduled_first_pitch"],
        )
        self.assertEqual(payload["v1_freeze_hash"], V1_FREEZE_HASH)
        self.assertEqual(
            payload["threshold_snapshot_hash"],
            self.binding["20260724-NC-SSG"]["threshold_snapshot_hash"],
        )
        self.assertEqual(
            payload["artifact_store"]["revision"],
            ARTIFACT_STORE_REVISION,
        )
        self.assertEqual(payload["artifact_store"]["stored_at"], STORED_AT)
        self.assertEqual(
            payload["narrative"]["source_hash"], FROZEN_HASH
        )
        self.assertEqual(
            payload["categorical"],
            {
                key: value
                for key, value in self.slate["games"][0].items()
                if key not in {"game_id", "narrative"}
            },
        )
        self.assertEqual(
            payload["narrative"]["text"],
            self.slate["games"][0]["narrative"],
        )

    def test_rejects_opposite_side_and_run_line(self):
        slate = deepcopy(self.slate)
        slate["games"][0]["side"] = "NC"
        slate["games"][0]["run_line"] = {
            "team_id": "SSG",
            "line": 1.5,
        }

        with self.assertRaisesRegex(
            ValueError, "side and run-line direction conflict"
        ):
            self.materialize(slate=slate)

    def test_requires_supported_schema_exact_game_set_and_game_date(self):
        invalid = []
        unsupported = deepcopy(self.slate)
        unsupported["schema_version"] = "v1-pregame-slate.v2"
        invalid.append((unsupported, "unsupported V1 slate schema"))
        missing = deepcopy(self.slate)
        missing["games"].pop()
        invalid.append((missing, "V1 slate game set mismatch"))
        duplicate = deepcopy(self.slate)
        duplicate["games"].append(deepcopy(duplicate["games"][0]))
        invalid.append((duplicate, "V1 slate game set mismatch"))
        wrong_date = deepcopy(self.slate)
        wrong_date["game_date"] = "2026-07-23"
        invalid.append((wrong_date, "V1 slate game date mismatch"))

        for slate, message in invalid:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    validate_v1_slate(slate, self.binding)

    def test_requires_matching_frozen_input_hash(self):
        slate = deepcopy(self.slate)
        slate["frozen_input_hash"] = "sha256:" + "f" * 64

        with self.assertRaisesRegex(ValueError, "frozen input hash mismatch"):
            validate_v1_slate(slate, self.binding)

    def test_rejects_nonfinite_or_out_of_range_priority_scores(self):
        invalid_scores = (-0.01, 100.01, True)
        for score in invalid_scores:
            with self.subTest(score=score):
                slate = deepcopy(self.slate)
                slate["games"][0]["priority_scores"][0]["score"] = score
                with self.assertRaisesRegex(
                    ValueError, "priority score must be from 0 through 100"
                ):
                    validate_v1_slate(slate, self.binding)

    def test_rejects_nonfinite_json_outside_priority_scores(self):
        for value in (float("inf"), object()):
            with self.subTest(value_type=type(value).__name__):
                slate = deepcopy(self.slate)
                slate["games"][0]["totals"]["model_edge"] = value

                with self.assertRaisesRegex(ValueError, "finite JSON"):
                    validate_v1_slate(slate, self.binding)

    def test_requires_exact_run_line(self):
        for line in (-2.5, 0, 1.50001, True, "-1.5"):
            with self.subTest(line=line):
                slate = deepcopy(self.slate)
                slate["games"][0]["run_line"]["line"] = line
                with self.assertRaisesRegex(
                    ValueError, r"run line must be exactly \+/-1.5"
                ):
                    validate_v1_slate(slate, self.binding)

    def test_rejects_duplicate_priority_products(self):
        slate = deepcopy(self.slate)
        slate["games"][0]["priority_scores"].append(
            {
                "product": "full_game_side",
                "selection": "SSG win",
                "score": 70,
            }
        )

        with self.assertRaisesRegex(
            ValueError, "duplicate priority product"
        ):
            validate_v1_slate(slate, self.binding)

    def test_rejects_opposite_winning_sides_in_priority(self):
        cases = (
            ("first_five_side", "SSG승"),
            ("run_line", "SSG +1.5"),
            ("full_game_handicap", "SSG -1.5"),
        )
        for product, selection in cases:
            with self.subTest(product=product, selection=selection):
                slate = deepcopy(self.slate)
                slate["games"][0]["priority_scores"].append(
                    {
                        "product": product,
                        "selection": selection,
                        "score": 70,
                    }
                )

                with self.assertRaisesRegex(
                    ValueError, "opposite winning sides in priority"
                ):
                    validate_v1_slate(slate, self.binding)

    def test_accepts_only_closed_priority_products_and_selections(self):
        for selection in ("NC", "NC 승", "NC승", "NC win"):
            with self.subTest(selection=selection):
                slate = deepcopy(self.slate)
                slate["games"][0]["priority_scores"][0][
                    "selection"
                ] = selection
                validate_v1_slate(slate, self.binding)

        for selection in ("NC winner", "NC wins", "NC 승리", "pick NC win"):
            with self.subTest(selection=selection):
                slate = deepcopy(self.slate)
                slate["games"][0]["priority_scores"][0][
                    "selection"
                ] = selection
                with self.assertRaisesRegex(
                    ValueError, "V1 priority selection is invalid"
                ):
                    validate_v1_slate(slate, self.binding)

        slate = deepcopy(self.slate)
        slate["games"][0]["priority_scores"][0]["product"] = "custom_side"
        with self.assertRaisesRegex(
            ValueError, "unsupported V1 priority product"
        ):
            validate_v1_slate(slate, self.binding)

    def test_allows_same_team_side_and_run_line_priorities(self):
        slate = deepcopy(self.slate)
        slate["games"][0]["priority_scores"].append(
            {
                "product": "run_line",
                "selection": "NC -1.5",
                "score": 79,
            }
        )

        validate_v1_slate(slate, self.binding)

    def test_priority_validation_does_not_parse_narrative(self):
        slate = deepcopy(self.slate)
        slate["games"][0][
            "narrative"
        ] = "Narrative discussion: SSG win remains an unsupported claim."

        validate_v1_slate(slate, self.binding)

    def test_requires_canonical_team_selections(self):
        for field in ("side", "first_five"):
            with self.subTest(field=field):
                slate = deepcopy(self.slate)
                slate["games"][0][field] = "INVALID"
                with self.assertRaisesRegex(
                    ValueError, "V1 team identity mismatch"
                ):
                    validate_v1_slate(slate, self.binding)

    def test_requires_explicit_attested_store_time(self):
        with self.assertRaisesRegex(TypeError, "stored_at"):
            materialize_v1_captures(
                self.slate, self.binding, self.output
            )

    def test_generated_and_stored_time_order_is_attested(self):
        slate = deepcopy(self.slate)
        slate["generated_at"] = self.binding[
            "20260724-NC-SSG"
        ]["scheduled_first_pitch"]

        with self.assertRaisesRegex(ValueError, "before first pitch"):
            self.materialize(slate=slate)

        for stored_at, message in (
            ("2026-07-24T17:49:59+09:00", "before generated_at"),
            (
                self.binding["20260724-NC-SSG"][
                    "scheduled_first_pitch"
                ],
                "before every first pitch",
            ),
        ):
            with self.subTest(stored_at=stored_at):
                with self.assertRaisesRegex(ValueError, message):
                    self.materialize(stored_at=stored_at)

        self.materialize(stored_at=GENERATED_AT)

    def test_requires_canonical_lexical_date_and_timestamps(self):
        for game_date in ("20260724", "2026-7-24", "2026-07-24T00:00:00"):
            with self.subTest(field="game_date", value=game_date):
                slate = deepcopy(self.slate)
                slate["game_date"] = game_date
                with self.assertRaisesRegex(
                    ValueError, "canonical YYYY-MM-DD"
                ):
                    validate_v1_slate(slate, self.binding)

        timestamp_cases = (
            "2026-07-24 17:50:00+09:00",
            "20260724T175000+09:00",
            "2026-07-24T17:50:00+0900",
            "2026-07-24T17:50+09:00",
            "2026-07-24T17:50:00",
        )
        for timestamp in timestamp_cases:
            with self.subTest(field="generated_at", value=timestamp):
                slate = deepcopy(self.slate)
                slate["generated_at"] = timestamp
                with self.assertRaisesRegex(
                    ValueError, "canonical RFC3339"
                ):
                    validate_v1_slate(slate, self.binding)
            with self.subTest(field="stored_at", value=timestamp):
                with self.assertRaisesRegex(
                    ValueError, "canonical RFC3339"
                ):
                    self.materialize(stored_at=timestamp)
            with self.subTest(field="first_pitch", value=timestamp):
                binding = deepcopy(self.binding)
                binding["20260724-NC-SSG"][
                    "scheduled_first_pitch"
                ] = timestamp
                with self.assertRaisesRegex(
                    ValueError, "canonical RFC3339"
                ):
                    validate_v1_slate(self.slate, binding)

    def test_validates_every_capture_with_existing_binding_api(self):
        with patch(
            "analysis_tools.pregame_operations.v1_slate."
            "validate_v1_binding",
            wraps=validate_v1_binding,
        ) as validate:
            self.materialize()

        self.assertEqual(validate.call_count, len(self.binding))

    def test_output_is_deterministic_and_cannot_be_replaced(self):
        first = self.output
        second = Path(self.temp.name) / "second"
        self.materialize(output=first)
        self.materialize(output=second)

        first_bytes = {
            path.name: path.read_bytes() for path in first.glob("*.json")
        }
        second_bytes = {
            path.name: path.read_bytes() for path in second.glob("*.json")
        }
        self.assertEqual(first_bytes, second_bytes)
        with self.assertRaises(FileExistsError):
            self.materialize(output=first)
        self.assertEqual(
            {
                path.name: path.read_bytes()
                for path in first.glob("*.json")
            },
            first_bytes,
        )

    def test_validation_failure_leaves_no_partial_output(self):
        binding = deepcopy(self.binding)
        binding["20260724-KW-SAM"]["away_team_id"] = ""

        with self.assertRaisesRegex(
            ValueError, "canonical V1 game identity is incomplete"
        ):
            self.materialize(binding=binding)

        self.assertFalse(self.output.exists())

    def test_rejects_unsafe_game_id_before_writing(self):
        slate = deepcopy(self.slate)
        binding = deepcopy(self.binding)
        unsafe = "../escape"
        original = slate["games"][0]["game_id"]
        slate["games"][0]["game_id"] = unsafe
        binding[unsafe] = binding.pop(original)
        binding[unsafe]["game_id"] = unsafe

        with self.assertRaisesRegex(ValueError, "unsafe V1 game ID"):
            self.materialize(slate=slate, binding=binding)

        self.assertFalse((Path(self.temp.name) / "escape.json").exists())

    def test_atomic_publication_never_replaces_competing_destination(self):
        real_atomic = getattr(
            v1_slate_module, "_atomic_noreplace_directory", None
        )
        sentinel = self.output / "sentinel"

        def compete(
            parent_fd,
            staging_fd,
            parent,
            parent_identity,
            staging_name,
            staging_identity,
            destination_name,
        ):
            os.mkdir(destination_name, dir_fd=parent_fd)
            descriptor = os.open(
                f"{destination_name}/sentinel",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=parent_fd,
            )
            os.write(descriptor, b"competitor")
            os.close(descriptor)
            if real_atomic is None:
                self.fail("atomic no-replace promotion is unavailable")
            return real_atomic(
                parent_fd,
                staging_fd,
                parent,
                parent_identity,
                staging_name,
                staging_identity,
                destination_name,
            )

        with patch.object(
            v1_slate_module,
            "_atomic_noreplace_directory",
            create=True,
            side_effect=compete,
        ):
            with self.assertRaises(FileExistsError):
                self.materialize()

        self.assertEqual(sentinel.read_bytes(), b"competitor")
        self.assertEqual(list(self.output.iterdir()), [sentinel])

    def test_swapped_staging_path_is_not_published_or_cleaned(self):
        real_verify = getattr(
            v1_slate_module, "_verify_publish_paths", None
        )
        displaced = Path(self.temp.name) / "displaced-staging"
        attacker_staging = None

        def swap(parent_fd, parent, staging_name, staging_identity):
            nonlocal attacker_staging
            os.rename(
                staging_name,
                displaced.name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            os.mkdir(staging_name, dir_fd=parent_fd)
            attacker_staging = Path(parent) / staging_name
            (attacker_staging / "sentinel").write_bytes(b"attacker")
            if real_verify is None:
                self.fail("publication path verification is unavailable")
            return real_verify(
                parent_fd, parent, staging_name, staging_identity
            )

        with patch.object(
            v1_slate_module,
            "_verify_publish_paths",
            create=True,
            side_effect=swap,
        ):
            with self.assertRaisesRegex(OSError, "staging directory changed"):
                self.materialize()

        self.assertFalse(self.output.exists())
        self.assertTrue(displaced.is_dir())
        self.assertEqual(
            (attacker_staging / "sentinel").read_bytes(), b"attacker"
        )

    def test_swapped_parent_path_is_not_used_for_publication(self):
        real_verify = getattr(
            v1_slate_module, "_verify_publish_paths", None
        )
        container = Path(self.temp.name) / "container"
        parent = container / "parent"
        output = parent / "captures"
        displaced_parent = container / "displaced-parent"

        def swap(parent_fd, parent_path, staging_name, staging_identity):
            os.rename(parent_path, displaced_parent)
            Path(parent_path).mkdir()
            if real_verify is None:
                self.fail("publication path verification is unavailable")
            return real_verify(
                parent_fd, parent_path, staging_name, staging_identity
            )

        with patch.object(
            v1_slate_module,
            "_verify_publish_paths",
            create=True,
            side_effect=swap,
        ):
            with self.assertRaisesRegex(OSError, "parent directory changed"):
                self.materialize(output=output)

        self.assertFalse(output.exists())
        self.assertTrue(displaced_parent.is_dir())

    def test_swap_immediately_before_native_rename_is_quarantined(self):
        real_native = getattr(
            v1_slate_module, "_native_noreplace_directory", None
        )
        displaced = Path(self.temp.name) / "owned-staging"
        swapped = False

        def swap(parent_fd, source_name, destination_name):
            nonlocal swapped
            if destination_name == self.output.name and not swapped:
                swapped = True
                os.rename(
                    source_name,
                    displaced.name,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                )
                os.mkdir(source_name, dir_fd=parent_fd)
                descriptor = os.open(
                    f"{source_name}/sentinel",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=parent_fd,
                )
                os.write(descriptor, b"substituted")
                os.close(descriptor)
            if real_native is None:
                self.fail("native no-replace rename is unavailable")
            return real_native(parent_fd, source_name, destination_name)

        with patch.object(
            v1_slate_module,
            "_native_noreplace_directory",
            create=True,
            side_effect=swap,
        ):
            with self.assertRaisesRegex(
                OSError, "published V1 capture root changed"
            ) as raised:
                self.materialize()

        self.assertFalse(self.output.exists())
        self.assertEqual(len(list(displaced.glob("*.json"))), 5)
        recoveries = list(Path(self.temp.name).glob(".*.recovery"))
        self.assertEqual(len(recoveries), 1)
        self.assertEqual(
            (recoveries[0] / "sentinel").read_bytes(), b"substituted"
        )
        self.assertIn(
            f"substituted content recovery path: {recoveries[0]}",
            str(raised.exception),
        )
        self.assertIn(
            f"owned staging recovery path: {displaced}",
            str(raised.exception),
        )

    def test_parent_swap_immediately_before_native_rename_is_recovered(self):
        real_native = getattr(
            v1_slate_module, "_native_noreplace_directory", None
        )
        container = Path(self.temp.name) / "container"
        parent = container / "parent"
        output = parent / "captures"
        displaced_parent = container / "displaced-parent"
        swapped = False

        def swap(parent_fd, source_name, destination_name):
            nonlocal swapped
            if destination_name == output.name and not swapped:
                swapped = True
                os.rename(parent, displaced_parent)
                parent.mkdir()
            if real_native is None:
                self.fail("native no-replace rename is unavailable")
            return real_native(parent_fd, source_name, destination_name)

        with patch.object(
            v1_slate_module,
            "_native_noreplace_directory",
            create=True,
            side_effect=swap,
        ):
            with self.assertRaisesRegex(
                OSError, "publication parent directory changed"
            ) as raised:
                self.materialize(output=output)

        self.assertFalse(output.exists())
        self.assertFalse((displaced_parent / output.name).exists())
        recoveries = list(displaced_parent.glob(".*.recovery"))
        self.assertEqual(len(recoveries), 1)
        self.assertEqual(len(list(recoveries[0].glob("*.json"))), 5)
        references = getattr(
            raised.exception, "recovery_references", ()
        )
        self.assertEqual(len(references), 1)
        self.assertEqual(references[0].entry_name, recoveries[0].name)
        self.assertIn(
            "descriptor-anchored recovery reference",
            str(raised.exception),
        )

    def test_cleanup_substitution_is_preserved_and_reported(self):
        real_native = getattr(
            v1_slate_module, "_native_noreplace_directory", None
        )
        displaced = Path(self.temp.name) / "owned-staging"
        cleanup_recovery = None

        def fail_then_swap(parent_fd, source_name, destination_name):
            nonlocal cleanup_recovery
            if destination_name == self.output.name:
                raise OSError(errno.EIO, "injected promotion failure")
            cleanup_recovery = Path(self.temp.name) / destination_name
            os.rename(
                source_name,
                displaced.name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            os.mkdir(source_name, dir_fd=parent_fd)
            descriptor = os.open(
                f"{source_name}/sentinel",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=parent_fd,
            )
            os.write(descriptor, b"cleanup substitute")
            os.close(descriptor)
            if real_native is None:
                self.fail("native no-replace rename is unavailable")
            return real_native(parent_fd, source_name, destination_name)

        with patch.object(
            v1_slate_module,
            "_native_noreplace_directory",
            create=True,
            side_effect=fail_then_swap,
        ):
            with self.assertRaisesRegex(
                OSError, "injected promotion failure"
            ) as raised:
                self.materialize()

        self.assertFalse(self.output.exists())
        self.assertEqual(len(list(displaced.glob("*.json"))), 5)
        self.assertIsNotNone(cleanup_recovery)
        self.assertEqual(
            (cleanup_recovery / "sentinel").read_bytes(),
            b"cleanup substitute",
        )
        notes = getattr(raised.exception, "__notes__", ())
        self.assertTrue(
            any(
                f"preserved substituted cleanup entry: {cleanup_recovery}"
                in note
                and f"owned staging recovery path: {displaced}" in note
                for note in notes
            ),
            notes,
        )

    def test_late_destination_substitution_cannot_return_success(self):
        displaced = Path(self.temp.name) / "owned-published-root"
        substitute = self.output / "sentinel"
        swapped = False

        def swap_before_final_check(
            parent_fd,
            destination_name,
            expected_identity,
        ):
            nonlocal swapped
            swapped = True
            os.rename(
                destination_name,
                displaced.name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            os.mkdir(destination_name, dir_fd=parent_fd)
            descriptor = os.open(
                f"{destination_name}/sentinel",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=parent_fd,
            )
            os.write(descriptor, b"late substitute")
            os.close(descriptor)

        with patch.object(
            v1_slate_module,
            "_before_final_destination_check",
            create=True,
            side_effect=swap_before_final_check,
        ):
            with self.assertRaisesRegex(
                OSError,
                "published V1 capture root changed at final check",
            ) as raised:
                self.materialize()

        self.assertTrue(swapped)
        self.assertEqual(len(list(displaced.glob("*.json"))), 5)
        references = getattr(
            raised.exception, "recovery_references", ()
        )
        self.assertTrue(references)
        substitute_recovery = next(
            reference.path
            for reference in references
            if reference.path is not None
            and (reference.path / "sentinel").is_file()
        )
        self.assertEqual(
            (substitute_recovery / "sentinel").read_bytes(),
            b"late substitute",
        )

    def test_parent_swap_in_old_final_check_gap_cannot_return_success(self):
        container = Path(self.temp.name) / "container"
        parent = container / "parent"
        output = parent / "captures"
        displaced_parent = container / "displaced-parent"
        swapped = False

        def swap_before_returned_path_open(
            parent_fd,
            returned_path,
            expected_identity,
        ):
            nonlocal swapped
            swapped = True
            os.rename(parent, displaced_parent)
            parent.mkdir()

        with patch.object(
            v1_slate_module,
            "_before_returned_destination_open",
            create=True,
            side_effect=swap_before_returned_path_open,
        ):
            with self.assertRaisesRegex(
                OSError,
                "published V1 capture root changed at final check",
            ) as raised:
                self.materialize(output=output)

        self.assertTrue(swapped)
        self.assertFalse(output.exists())
        owned = displaced_parent / output.name
        self.assertEqual(len(list(owned.glob("*.json"))), 5)
        references = getattr(
            raised.exception, "recovery_references", ()
        )
        self.assertTrue(
            any(
                reference.entry_identity
                == (
                    owned.stat(follow_symlinks=False).st_dev,
                    owned.stat(follow_symlinks=False).st_ino,
                )
                for reference in references
            ),
            references,
        )

    def test_final_open_rejects_substitute_and_preserves_both_inodes(self):
        displaced = Path(self.temp.name) / "owned-at-final-open"
        swapped = False

        def substitute_at_final_open(
            parent_fd,
            returned_path,
            expected_identity,
        ):
            nonlocal swapped
            swapped = True
            os.rename(
                returned_path.name,
                displaced.name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            os.mkdir(returned_path.name, dir_fd=parent_fd)
            descriptor = os.open(
                f"{returned_path.name}/sentinel",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=parent_fd,
            )
            os.write(descriptor, b"final-open substitute")
            os.close(descriptor)

        with patch.object(
            v1_slate_module,
            "_before_returned_destination_open",
            create=True,
            side_effect=substitute_at_final_open,
        ):
            with self.assertRaisesRegex(
                OSError,
                "published V1 capture root changed at final check",
            ) as raised:
                self.materialize()

        self.assertTrue(swapped)
        self.assertEqual(len(list(displaced.glob("*.json"))), 5)
        references = getattr(
            raised.exception, "recovery_references", ()
        )
        self.assertTrue(references)
        substitute_reference = next(
            reference
            for reference in references
            if reference.path is not None
            and (reference.path / "sentinel").is_file()
        )
        self.assertEqual(
            (substitute_reference.path / "sentinel").read_bytes(),
            b"final-open substitute",
        )

    def test_parent_swap_with_same_owned_leaf_at_returned_path_succeeds(self):
        container = Path(self.temp.name) / "container"
        parent = container / "parent"
        output = parent / "captures"
        displaced_parent = container / "displaced-parent"
        expected_identity = None

        def move_owned_leaf_under_replacement_parent(
            parent_fd,
            returned_path,
            owned_identity,
        ):
            nonlocal expected_identity
            expected_identity = owned_identity
            os.rename(parent, displaced_parent)
            parent.mkdir()
            os.rename(
                displaced_parent / returned_path.name,
                returned_path,
            )

        with patch.object(
            v1_slate_module,
            "_before_returned_destination_open",
            create=True,
            side_effect=move_owned_leaf_under_replacement_parent,
        ):
            root = self.materialize(output=output)

        self.assertEqual(root, output)
        self.assertEqual(len(list(root.glob("*.json"))), 5)
        opened = root.stat(follow_symlinks=False)
        self.assertEqual(
            (opened.st_dev, opened.st_ino),
            expected_identity,
        )
        self.assertFalse((displaced_parent / output.name).exists())

    def test_cleanup_never_deletes_substitution_after_verification(self):
        real_identity = v1_slate_module._named_directory_identity
        displaced = Path(self.temp.name) / "owned-cleanup-recovery"
        replacement = None
        swapped = False

        def swap_after_verify(parent_fd, name, changed_message):
            nonlocal replacement, swapped
            identity = real_identity(parent_fd, name, changed_message)
            if (
                "cleanup quarantine changed" in changed_message
                and not swapped
            ):
                swapped = True
                os.rename(
                    name,
                    displaced.name,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                )
                os.mkdir(name, dir_fd=parent_fd)
                replacement = Path(self.temp.name) / name
                (replacement / "sentinel").write_bytes(
                    b"post-verification substitute"
                )
            return identity

        real_native = v1_slate_module._native_noreplace_directory

        def fail_promotion(parent_fd, source_name, destination_name):
            if destination_name == self.output.name:
                raise OSError(errno.EIO, "injected promotion failure")
            return real_native(parent_fd, source_name, destination_name)

        with (
            patch.object(
                v1_slate_module,
                "_native_noreplace_directory",
                side_effect=fail_promotion,
            ),
            patch.object(
                v1_slate_module,
                "_named_directory_identity",
                side_effect=swap_after_verify,
            ),
        ):
            with self.assertRaisesRegex(
                OSError, "injected promotion failure"
            ) as raised:
                self.materialize()

        self.assertTrue(swapped)
        self.assertEqual(len(list(displaced.glob("*.json"))), 5)
        self.assertIsNotNone(replacement)
        self.assertEqual(
            (replacement / "sentinel").read_bytes(),
            b"post-verification substitute",
        )
        notes = getattr(raised.exception, "__notes__", ())
        self.assertTrue(
            any("cleanup recovery reference" in note for note in notes),
            notes,
        )

    def test_recovery_reference_survives_without_descriptor_namespaces(self):
        real_native = v1_slate_module._native_noreplace_directory
        container = Path(self.temp.name) / "container"
        parent = container / "parent"
        output = parent / "captures"
        displaced_parent = container / "displaced-parent"
        swapped = False

        def swap_parent(parent_fd, source_name, destination_name):
            nonlocal swapped
            if destination_name == output.name and not swapped:
                swapped = True
                os.rename(parent, displaced_parent)
                parent.mkdir()
            return real_native(parent_fd, source_name, destination_name)

        with (
            patch.object(
                v1_slate_module,
                "_native_noreplace_directory",
                side_effect=swap_parent,
            ),
            patch.object(
                os,
                "readlink",
                side_effect=OSError(
                    errno.ENOTSUP,
                    "descriptor namespaces unavailable",
                ),
            ),
        ):
            with self.assertRaisesRegex(
                OSError, "publication parent directory changed"
            ) as raised:
                self.materialize(output=output)

        self.assertTrue(swapped)
        references = getattr(
            raised.exception, "recovery_references", ()
        )
        self.assertEqual(len(references), 1)
        reference = references[0]
        self.assertGreaterEqual(reference.parent_identity[0], 0)
        self.assertGreaterEqual(reference.entry_identity[0], 0)
        recovery = displaced_parent / reference.entry_name
        self.assertEqual(len(list(recovery.glob("*.json"))), 5)
        self.assertIn(
            "descriptor-anchored recovery reference",
            str(raised.exception),
        )

    def test_darwin_uses_descriptor_relative_renameatx_np(self):
        calls = []

        class FakeRename:
            argtypes = None
            restype = None

            def __call__(self, *arguments):
                calls.append(arguments)
                ctypes.set_errno(errno.EEXIST)
                return -1

        rename = FakeRename()
        libc = type("FakeLibc", (), {"renameatx_np": rename})()
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(ctypes, "CDLL", return_value=libc),
            self.assertRaises(FileExistsError),
        ):
            v1_slate_module._native_noreplace_directory(
                17, "staging", "captures"
            )

        self.assertEqual(
            calls,
            [
                (
                    17,
                    b"staging",
                    17,
                    b"captures",
                    v1_slate_module._RENAME_EXCL,
                )
            ],
        )
        self.assertEqual(
            rename.argtypes,
            (
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ),
        )
        self.assertIs(rename.restype, ctypes.c_int)

    def test_linux_uses_descriptor_relative_renameat2(self):
        calls = []

        class FakeRename:
            argtypes = None
            restype = None

            def __call__(self, *arguments):
                calls.append(arguments)
                return 0

        rename = FakeRename()
        libc = type("FakeLibc", (), {"renameat2": rename})()
        with (
            patch.object(sys, "platform", "linux"),
            patch.object(ctypes, "CDLL", return_value=libc),
        ):
            v1_slate_module._native_noreplace_directory(
                23, "staging", "captures"
            )

        self.assertEqual(
            calls,
            [
                (
                    23,
                    b"staging",
                    23,
                    b"captures",
                    v1_slate_module._RENAME_NOREPLACE,
                )
            ],
        )
        self.assertEqual(
            rename.argtypes,
            (
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ),
        )
        self.assertIs(rename.restype, ctypes.c_int)

    def test_unsupported_native_rename_fails_closed(self):
        with patch.object(sys, "platform", "win32"):
            with self.assertRaisesRegex(
                OSError, "atomic no-replace directory rename is unsupported"
            ) as raised:
                v1_slate_module._native_noreplace_directory(
                    29, "staging", "captures"
                )

        self.assertEqual(raised.exception.errno, errno.ENOTSUP)

    def test_recovery_reference_does_not_require_descriptor_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            entry = parent / "recovery"
            entry.mkdir()
            parent_fd = os.open(
                parent,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            self.addCleanup(os.close, parent_fd)
            identity = v1_slate_module._named_directory_identity(
                parent_fd,
                entry.name,
                "recovery changed",
            )

            with patch.object(
                os,
                "readlink",
                side_effect=OSError(
                    errno.ENOTSUP,
                    "descriptor namespaces unavailable",
                ),
            ):
                reference = v1_slate_module._recovery_reference(
                    parent_fd,
                    parent / "replaced-parent",
                    entry.name,
                    identity,
                )

        self.assertEqual(reference.entry_name, "recovery")
        self.assertEqual(reference.entry_identity, identity)
        self.assertIsNone(reference.path)
        self.assertIn(
            "descriptor-anchored recovery reference",
            str(reference),
        )


if __name__ == "__main__":
    unittest.main()
