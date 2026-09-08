from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import tempfile
import unittest

from analysis_tools.model_v2.first_five_monitor import (
    FirstFiveMonitorError,
    build_first_five_monitor_rows,
    first_five_total_monitor,
    validate_first_five_monitor_row,
)
from analysis_tools.model_v2.schemas import PostgameArtifact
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


class ImmutableMonitorFixture:
    def __init__(self, root):
        self.root = Path(root)
        self.final_root = (
            self.root / "data" / "pregame" / GAME_DATE / "final"
        )
        self.postgame_root = self.root / "data" / "postgame" / GAME_DATE
        self.final_root.mkdir(parents=True)
        self.postgame_root.mkdir(parents=True)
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
            "game_date": GAME_DATE,
            "scheduled_first_pitch": FIRST_PITCH,
            "away_team_id": "LG",
            "home_team_id": "KT",
            "generated_at": "2026-07-14T17:00:00+09:00",
            "categorical": {"totals": {"first_five": "under"}},
        }
        self.v2 = {
            "schema_version": "v2-live-game.v1",
            "game_id": GAME_ID,
            "game_date": GAME_DATE,
            "scheduled_first_pitch": FIRST_PITCH,
            "stored_at": "2026-07-14T17:15:00+09:00",
            "status": "projected",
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
        for relative in sorted(files):
            digest = hashlib.sha256((self.final_root / relative).read_bytes()).hexdigest()
            checksum_lines.append(f"{digest}  {relative}")
        (self.final_root / "SHA256SUMS").write_text(
            "\n".join(checksum_lines) + "\n", encoding="ascii"
        )
        artifact = PostgameArtifact.model_validate(self.postgame)
        (self.postgame_root / f"{GAME_ID}.json").write_text(
            artifact.model_dump_json(), encoding="utf-8"
        )


class FirstFiveMonitorRowTest(unittest.TestCase):
    def test_builds_exact_v2_row_and_counts_categorical_only_v1(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = ImmutableMonitorFixture(directory)

            result = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        self.assertEqual(result["schema_version"], "first-five-monitor-build.v1")
        self.assertEqual(result["candidate_n"], 2)
        self.assertEqual(result["eligible_n"], 1)
        self.assertEqual(result["excluded_n"], 1)
        self.assertEqual(result["reasons"], {"v1_required_fields_missing": 1})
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
            cases["pregame_artifact_hash_mismatch"] = build_first_five_monitor_rows(
                fixture.final_root, fixture.postgame_root
            )

        for reason, result in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(result["eligible_n"], 0)
                self.assertGreater(result["reasons"].get(reason, 0), 0)

    def test_requires_source_first_pitch_and_pre_pitch_source_timestamps(self):
        cases = (
            (
                "v1 missing first pitch",
                lambda fixture: fixture.v1.pop("scheduled_first_pitch"),
                "source_scheduled_first_pitch_missing",
            ),
            (
                "v2 missing first pitch",
                lambda fixture: fixture.v2.pop("scheduled_first_pitch"),
                "source_scheduled_first_pitch_missing",
            ),
            (
                "v2 mismatched first pitch",
                lambda fixture: fixture.v2.update(
                    scheduled_first_pitch="2026-07-14T18:31:00+09:00"
                ),
                "source_scheduled_first_pitch_mismatch",
            ),
            (
                "v1 missing source timestamp",
                lambda fixture: fixture.v1.pop("generated_at"),
                "source_timestamp_missing",
            ),
            (
                "v2 missing source timestamp",
                lambda fixture: fixture.v2.pop("stored_at"),
                "source_timestamp_missing",
            ),
            (
                "v1 generated at first pitch",
                lambda fixture: fixture.v1.update(generated_at=FIRST_PITCH),
                "post_first_pitch_source",
            ),
            (
                "v2 stored at first pitch",
                lambda fixture: fixture.v2.update(stored_at=FIRST_PITCH),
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
