import hashlib
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import analysis_tools.model_v2.first_five_calibration as first_five_module
from analysis_tools.model_v2.calibration_data import FirstFiveTrainingRow
from analysis_tools.model_v2.first_five_calibration import (
    BOOTSTRAP_SAMPLES,
    FirstFiveCalibration,
    FirstFiveCalibrationFitError,
    calibration_builder_revision,
    fit_first_five_calibration,
    load_first_five_calibration,
    open_first_five_calibration_output,
)


KST = timezone(timedelta(hours=9))
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
REVISION = calibration_builder_revision(require_clean=False)
HISTORICAL_REVISION = subprocess.run(
    ["git", "rev-parse", f"{REVISION}^"],
    cwd=REPOSITORY_ROOT,
    text=True,
    capture_output=True,
    check=True,
).stdout.strip()
REVISION_CREATED_AT = datetime.fromisoformat(
    subprocess.run(
        ["git", "show", "-s", "--format=%cI", REVISION],
        cwd=REPOSITORY_ROOT,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
).astimezone(KST)
FIELDS = {
    "schema_version",
    "created_at",
    "training_start",
    "training_end",
    "source_sha256",
    "eligible_games",
    "global_first_five_share",
    "bootstrap_standard_error",
    "calibration_confidence",
    "minimum_calibration_confidence",
    "park_adjustments",
    "starter_entry_band_adjustments",
    "shrinkage_strength",
    "share_min",
    "share_max",
    "implementation_revision",
    "sha256",
}


def _hash(value):
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _row(
    index,
    *,
    game_date,
    first_five,
    full_game=10,
    park="A",
    band="5",
    label_as_of=None,
):
    first_pitch = datetime.combine(game_date, datetime.min.time(), KST) + timedelta(
        hours=18
    )
    return FirstFiveTrainingRow(
        "first-five-training-row.v1",
        f"{game_date:%Y%m%d}-AA-BB-G{1 + index % 2}",
        game_date,
        first_pitch,
        (_hash(f"source-{game_date}-{index}"),),
        first_pitch - timedelta(hours=2),
        label_as_of if label_as_of is not None else first_pitch + timedelta(hours=4),
        (),
        "AA",
        first_five,
        full_game,
        park,
        band,
    )


def _training_rows(count=72):
    start = date(2024, 3, 1)
    return tuple(
        _row(
            index,
            game_date=start + timedelta(days=index * 7),
            first_five=4 + (index % 3),
            park="A" if index % 2 == 0 else "B",
            band="4" if index % 2 == 0 else "6",
        )
        for index in range(count)
    )


def _rehash(artifact):
    payload = deepcopy(artifact)
    payload.pop("sha256", None)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    artifact["sha256"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return artifact


class FirstFiveCalibrationTest(unittest.TestCase):
    def setUp(self):
        self.rows = _training_rows()
        self.artifact = fit_first_five_calibration(
            self.rows, revision=REVISION, seed=20260714
        )

    def test_fitter_emits_exact_closed_checksum_bound_schema(self):
        self.assertEqual(set(self.artifact), FIELDS)
        self.assertEqual(self.artifact["schema_version"], "first-five-calibration.v1")
        self.assertEqual(self.artifact["training_start"], "2024-03-01")
        self.assertEqual(self.artifact["training_end"], "2025-12-31")
        self.assertEqual(self.artifact["eligible_games"], len(self.rows))
        self.assertEqual(
            self.artifact["source_sha256"],
            sorted(row.source_sha256[0] for row in self.rows),
        )
        self.assertTrue(self.artifact["source_sha256"])
        self.assertEqual(BOOTSTRAP_SAMPLES, 2_000)
        expected = _rehash(deepcopy(self.artifact))["sha256"]
        self.assertEqual(self.artifact["sha256"], expected)
        self.assertLessEqual(
            self.artifact["share_min"], self.artifact["global_first_five_share"]
        )
        self.assertLessEqual(
            self.artifact["global_first_five_share"], self.artifact["share_max"]
        )

    def test_loader_returns_runtime_projection_and_clamps_adjustments(self):
        loaded = load_first_five_calibration(
            self.artifact,
            scheduled_first_pitch=REVISION_CREATED_AT + timedelta(days=1),
            max_age_days=800,
        )

        self.assertIsInstance(loaded, FirstFiveCalibration)
        self.assertEqual(loaded.sha256, self.artifact["sha256"])
        self.assertGreaterEqual(loaded.effective_share("A", "4"), loaded.share_min)
        self.assertLessEqual(loaded.effective_share("A", "4"), loaded.share_max)
        self.assertEqual(
            loaded.effective_share("missing", "missing"),
            loaded.global_first_five_share,
        )

    def test_loader_rejects_closed_schema_checksum_time_and_confidence_failures(self):
        scheduled = REVISION_CREATED_AT + timedelta(days=1)
        cases = []
        unknown = deepcopy(self.artifact)
        unknown["unknown"] = True
        cases.append((unknown, "fields"))
        missing = deepcopy(self.artifact)
        missing.pop("park_adjustments")
        cases.append((missing, "fields"))
        malformed_hash = deepcopy(self.artifact)
        malformed_hash["sha256"] = "bad"
        cases.append((malformed_hash, "sha256"))
        bad_checksum = deepcopy(self.artifact)
        bad_checksum["eligible_games"] += 1
        cases.append((bad_checksum, "checksum"))
        future = deepcopy(self.artifact)
        future["created_at"] = (scheduled + timedelta(seconds=1)).isoformat()
        cases.append((_rehash(future), "future"))
        low_confidence = deepcopy(self.artifact)
        low_confidence["calibration_confidence"] = 0.1
        low_confidence["minimum_calibration_confidence"] = 0.2
        cases.append((_rehash(low_confidence), "confidence"))
        nonfinite = deepcopy(self.artifact)
        nonfinite["bootstrap_standard_error"] = math.nan
        cases.append((nonfinite, "finite"))
        invalid_bounds = deepcopy(self.artifact)
        invalid_bounds["share_min"] = 0.9
        cases.append((_rehash(invalid_bounds), "share"))
        invalid_map = deepcopy(self.artifact)
        invalid_map["park_adjustments"] = {"": 0.1}
        cases.append((_rehash(invalid_map), "adjustment"))

        for artifact, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(
                ValueError, message
            ):
                load_first_five_calibration(
                    artifact,
                    scheduled_first_pitch=scheduled,
                    max_age_days=800,
                )

        with self.assertRaisesRegex(ValueError, "stale"):
            load_first_five_calibration(
                self.artifact,
                scheduled_first_pitch=REVISION_CREATED_AT + timedelta(days=2),
                max_age_days=1,
            )

        duplicate = json.dumps(self.artifact).replace(
            '"schema_version": "first-five-calibration.v1"',
            '"schema_version": "first-five-calibration.v1", '
            '"schema_version": "first-five-calibration.v1"',
            1,
        ).encode("utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            load_first_five_calibration(
                duplicate,
                scheduled_first_pitch=scheduled,
                max_age_days=800,
            )

    def test_fit_is_deterministic_and_validation_labels_cannot_change_bytes(self):
        validation_date = date(2026, 3, 1)
        validation = tuple(
            _row(
                100 + index,
                game_date=validation_date + timedelta(days=index),
                first_five=0,
                full_game=10,
            )
            for index in range(10)
        )
        changed_validation = tuple(
            _row(
                100 + index,
                game_date=validation_date + timedelta(days=index),
                first_five=10,
                full_game=10,
            )
            for index in range(10)
        )

        first = fit_first_five_calibration(
            (*self.rows, *validation), revision=REVISION, seed=7
        )
        second = fit_first_five_calibration(
            tuple(reversed((*self.rows, *changed_validation))),
            revision=REVISION,
            seed=7,
        )

        self.assertEqual(first, second)

    def test_temporal_folds_exclude_delayed_and_boundary_equal_labels(self):
        start = date(2024, 3, 1)
        march_fifth_pitch = datetime(2024, 3, 5, 18, tzinfo=KST)
        rows = tuple(
            _row(
                index,
                game_date=start + timedelta(days=index),
                first_five=5,
                label_as_of=(
                    datetime(2024, 3, 6, 12, tzinfo=KST)
                    if index == 0
                    else march_fifth_pitch
                    if index == 1
                    else None
                ),
            )
            for index in range(10)
        )

        first_training, first_validation = first_five_module._temporal_folds(rows)[0]

        self.assertEqual(
            min(row.scheduled_first_pitch for row in first_validation),
            march_fifth_pitch,
        )
        self.assertEqual(
            tuple(row.game_date for row in first_validation),
            (date(2024, 3, 5), date(2024, 3, 6)),
        )
        self.assertEqual(
            tuple(row.game_date for row in first_training),
            (date(2024, 3, 3), date(2024, 3, 4)),
        )
        self.assertTrue(
            all(row.label_as_of < march_fifth_pitch for row in first_training)
        )

    def test_fit_fails_when_delayed_labels_remove_every_forward_fold(self):
        unavailable_until = datetime(2026, 1, 1, tzinfo=KST)
        rows = tuple(
            _row(
                index,
                game_date=date(2024, 3, 1) + timedelta(days=index * 5),
                first_five=5,
                label_as_of=unavailable_until,
            )
            for index in range(72)
        )

        with self.assertRaisesRegex(
            FirstFiveCalibrationFitError, "forward-fold"
        ):
            fit_first_five_calibration(rows, revision=REVISION, seed=29)

    def test_fit_rejects_partial_forward_folds_after_one_planned_fold_empties(self):
        start = date(2024, 3, 1)
        delayed_until = datetime(2024, 4, 15, 12, tzinfo=KST)
        rows = tuple(
            _row(
                index,
                game_date=start + timedelta(days=index),
                first_five=5,
                label_as_of=delayed_until if index < 40 else None,
            )
            for index in range(100)
        )

        with self.assertRaisesRegex(
            FirstFiveCalibrationFitError, "planned forward fold"
        ):
            fit_first_five_calibration(rows, revision=REVISION, seed=31)

    def test_temporal_folds_keep_small_cohort_no_fold_behavior(self):
        rows = tuple(
            _row(
                index,
                game_date=date(2024, 3, 1) + timedelta(days=index),
                first_five=5,
            )
            for index in range(7)
        )

        self.assertEqual(first_five_module._temporal_folds(rows), ())

    def test_minimum_confidence_is_selected_by_training_forward_folds(self):
        start = date(2024, 3, 1)
        stable = tuple(
            _row(
                index,
                game_date=start + timedelta(days=index * 3),
                first_five=5,
                park="A",
                band="5",
            )
            for index in range(80)
        )
        changing = tuple(
            _row(
                index,
                game_date=start + timedelta(days=index * 3),
                first_five=(4 if index < 32 or 48 <= index < 64 else 5),
                park="A",
                band="5",
            )
            for index in range(80)
        )

        stable_artifact = fit_first_five_calibration(
            stable, revision=REVISION, seed=19
        )
        changing_artifact = fit_first_five_calibration(
            changing, revision=REVISION, seed=19
        )

        self.assertGreater(
            stable_artifact["minimum_calibration_confidence"],
            changing_artifact["minimum_calibration_confidence"],
        )
        self.assertIn(
            stable_artifact["minimum_calibration_confidence"],
            {0.25, 0.4, 0.55, 0.7},
        )
        self.assertIn(
            changing_artifact["minimum_calibration_confidence"],
            {0.25, 0.4, 0.55, 0.7},
        )

    def test_valid_abbreviated_and_full_revision_resolve_to_same_commit_timestamp(self):
        full = fit_first_five_calibration(
            self.rows, revision=REVISION, seed=23
        )
        abbreviated = fit_first_five_calibration(
            self.rows, revision=REVISION[:12], seed=23
        )

        self.assertEqual(abbreviated, full)
        self.assertEqual(full["implementation_revision"], REVISION)
        self.assertEqual(
            datetime.fromisoformat(full["created_at"]), REVISION_CREATED_AT
        )

    def test_fitter_rejects_valid_historical_builder_revision(self):
        with self.assertRaisesRegex(ValueError, "current first-five.*builder"):
            fit_first_five_calibration(
                self.rows, revision=HISTORICAL_REVISION, seed=23
            )

    def test_nonexistent_revision_is_rejected_without_artifact(self):
        with self.assertRaisesRegex(ValueError, "resolve to a Git commit"):
            fit_first_five_calibration(
                self.rows, revision="f" * 40, seed=23
            )

    def test_loader_rejects_historical_and_fabricated_builder_revisions(self):
        scheduled = REVISION_CREATED_AT + timedelta(days=1)
        for revision in (HISTORICAL_REVISION, "f" * 40):
            artifact = deepcopy(self.artifact)
            artifact["implementation_revision"] = revision
            _rehash(artifact)
            with self.subTest(revision=revision), self.assertRaisesRegex(
                ValueError, "current first-five.*builder"
            ):
                load_first_five_calibration(
                    artifact,
                    scheduled_first_pitch=scheduled,
                    max_age_days=800,
                )

    def test_predeclared_split_is_retained_only_with_forward_fold_evidence(self):
        start = date(2024, 3, 1)
        rows = tuple(
            _row(
                index,
                game_date=start + timedelta(days=index * 3),
                first_five=7 if index % 2 == 0 else 3,
                park="HIGH" if index % 2 == 0 else "LOW",
                band="5",
            )
            for index in range(120)
        )

        artifact = fit_first_five_calibration(rows, revision=REVISION, seed=11)

        self.assertEqual(set(artifact["park_adjustments"]), {"HIGH", "LOW"})
        self.assertGreater(artifact["park_adjustments"]["HIGH"], 0)
        self.assertLess(artifact["park_adjustments"]["LOW"], 0)
        self.assertEqual(artifact["starter_entry_band_adjustments"], {})

    def test_correlated_splits_cannot_double_count_the_same_forward_signal(self):
        start = date(2024, 3, 1)
        rows = tuple(
            _row(
                index,
                game_date=start + timedelta(days=index * 3),
                first_five=8 if index % 2 == 0 else 6,
                park="HIGH" if index % 2 == 0 else "LOW",
                band="6" if index % 2 == 0 else "7",
            )
            for index in range(120)
        )

        artifact = fit_first_five_calibration(rows, revision=REVISION, seed=11)
        high_share = (
            artifact["global_first_five_share"]
            + artifact["park_adjustments"].get("HIGH", 0.0)
            + artifact["starter_entry_band_adjustments"].get("6", 0.0)
        )

        self.assertEqual(set(artifact["park_adjustments"]), {"HIGH", "LOW"})
        self.assertLess(high_share, 0.8623)

    def test_training_rows_reject_noncanonical_split_keys_before_fit(self):
        cases = (
            ({"park": " HIGH "}, "park_id"),
            ({"park": "HIGH\n"}, "park_id"),
            ({"park": "HIGH\x00"}, "park_id"),
            ({"park": ""}, "park_id"),
            ({"park": "H" * 129}, "park_id"),
            ({"band": "6 "}, "starter_entry_band"),
            ({"band": "6\n"}, "starter_entry_band"),
        )
        for changes, message in cases:
            with self.subTest(changes=changes), self.assertRaisesRegex(
                ValueError, message
            ):
                _row(
                    0,
                    game_date=date(2024, 3, 1),
                    first_five=5,
                    **changes,
                )

    def test_split_is_not_retained_below_predeclared_sample_floor(self):
        start = date(2024, 3, 1)
        rows = tuple(
            _row(
                index,
                game_date=start + timedelta(days=index * 5),
                first_five=(
                    7 if index < 38 and index % 2 == 0
                    else 3 if index < 38
                    else 5
                ),
                park=(
                    "HIGH" if index < 38 and index % 2 == 0
                    else "LOW" if index < 38
                    else None
                ),
                band="5",
            )
            for index in range(72)
        )

        artifact = fit_first_five_calibration(rows, revision=REVISION, seed=11)

        self.assertEqual(artifact["park_adjustments"], {})

    def test_input_holder_opens_fifo_nonblocking_and_rejects_it(self):
        if not hasattr(os, "mkfifo") or not getattr(os, "O_NONBLOCK", 0):
            self.skipTest("nonblocking FIFO flags are unavailable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fifo = root / "config.yaml"
            os.mkfifo(fifo)
            real_open = os.open

            def require_nonblocking(path, flags, *args, **kwargs):
                if path == fifo.name:
                    self.assertTrue(flags & os.O_NONBLOCK)
                return real_open(path, flags, *args, **kwargs)

            with open_first_five_calibration_output(
                root / "output.json"
            ) as output, patch.object(
                first_five_module.os,
                "open",
                side_effect=require_nonblocking,
            ), self.assertRaisesRegex(ValueError, "regular file"):
                output.hold_inputs((("config", fifo),))

    def test_input_holder_rejects_special_links_empty_and_unsafe_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            regular = root / "regular.yaml"
            regular.write_text("value: true\n", encoding="utf-8")
            symlink = root / "symlink.yaml"
            symlink.symlink_to(regular)
            empty = root / "empty.yaml"
            empty.touch()
            unsafe = root / "unsafe.yaml"
            unsafe.write_text("value: true\n", encoding="utf-8")
            unsafe.chmod(0o666)
            socket_path = root / "input.sock"
            unix_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            unix_socket.bind(str(socket_path))
            try:
                cases = (
                    (symlink, "identity|symlink"),
                    (empty, "empty|size"),
                    (unsafe, "ownership or mode"),
                    (socket_path, "identity|regular file"),
                    (Path("/dev/null"), "regular file"),
                )
                before = len(os.listdir("/dev/fd"))
                for path, message in cases:
                    with self.subTest(path=path), open_first_five_calibration_output(
                        root / "output.json"
                    ) as output, self.assertRaisesRegex(ValueError, message):
                        output.hold_inputs((("config", path),))
                self.assertEqual(len(os.listdir("/dev/fd")), before)
            finally:
                unix_socket.close()

    def test_input_holder_rejects_sparse_file_before_hashing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sparse = root / "config.yaml"
            with sparse.open("wb") as stream:
                stream.truncate(8 * 1024**3)

            with open_first_five_calibration_output(
                root / "output.json"
            ) as output, patch.object(
                first_five_module.os,
                "pread",
                side_effect=AssertionError("oversized input was hashed"),
            ), self.assertRaisesRegex(ValueError, "size|bounded"):
                output.hold_inputs((("config", sparse),))

    def test_rejects_invalid_rows_revision_and_seed(self):
        for rows, revision, seed in (
            ((), REVISION, 1),
            ((object(),), REVISION, 1),
            (self.rows, "not-a-revision", 1),
            (self.rows, REVISION, True),
        ):
            with self.subTest(rows=rows, revision=revision, seed=seed):
                with self.assertRaises(ValueError):
                    fit_first_five_calibration(rows, revision=revision, seed=seed)


if __name__ == "__main__":
    unittest.main()
