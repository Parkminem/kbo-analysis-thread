import copy
import json
from pathlib import Path
import tempfile
import unittest

from analysis_tools.model_v2.evaluate import (
    GateResult,
    build_shadow_blocks,
    evaluate_promotion,
    write_promotion_reports,
)
from analysis_tools.model_v2.sources import canonical_json_hash


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "promotion_100_games.jsonl"
EPOCH = {
    "shadow_start": "2026-07-01T00:00:00+09:00",
    "implementation_commit": "a" * 40,
    "config_hash": "sha256:" + "1" * 64,
    "feature_schema_hash": "sha256:" + "2" * 64,
    "fitted_artifact_revision": "sha256:" + "3" * 64,
    "parameter_hash": "sha256:" + "4" * 64,
    "v1_freeze_hash": "sha256:" + "5" * 64,
    "artifact_store_revision": "sha256:" + "6" * 64,
    "threshold_snapshot_hash": "sha256:" + "7" * 64,
}


def _raw_rows():
    with FIXTURE.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _artifact(first_pitch):
    artifact = {
        "generated_at": "2026-07-01T00:01:00+09:00",
        "stored_at": "2026-07-01T00:02:00+09:00",
        "scheduled_first_pitch": first_pitch,
    }
    artifact["artifact_hash"] = canonical_json_hash(artifact)
    return artifact


def promotion_rows():
    rows = []
    for index, raw in enumerate(_raw_rows()):
        first_pitch = raw["scheduled_first_pitch"]
        day = first_pitch[:10]
        game_id = raw["game_id"]
        outcome_home = 3
        outcome_away = 2
        row = {
            **raw,
            "enrolled": True,
            "shadow_start": EPOCH["shadow_start"],
            "epoch_pins": {key: EPOCH[key] for key in (
                "implementation_commit", "config_hash", "feature_schema_hash",
                "fitted_artifact_revision", "parameter_hash",
            )},
            "v1_artifact": _artifact(first_pitch),
            "v2_artifact": _artifact(first_pitch),
            "official_status": "FINAL",
            "official_postgame_revision": "sha256:" + "a" * 64,
            "postgame_revision": "sha256:" + "a" * 64,
            "threshold_snapshot_hash": EPOCH["threshold_snapshot_hash"],
            "home_team": f"TEAM-{index % 6}",
            "away_team": f"TEAM-{(index + 1) % 6}",
            "park": f"PARK-{index % 3}",
            "iso_week": day,
            "v1": {
                "script_grade": "C" if index % 2 == 0 else "A",
                "explicit_score": [outcome_home, outcome_away],
            },
            "v2": {
                "script_grade": "C" if index % 5 == 0 else "A",
                "explicit_score": [outcome_home, outcome_away],
                "starter_ip": {"home": 5.0, "away": 5.0},
                "starter_runs": {"home": 1.0, "away": 1.0},
                "team_runs": {"home": 3.0, "away": 2.0},
                "home_win_probability": 0.8,
                "features": {"lineup": {"confirmed": True}},
            },
            "actual": {
                "home_runs": outcome_home,
                "away_runs": outcome_away,
                "home_starter_ip": 5.0,
                "away_starter_ip": 5.0,
                "home_starter_runs": 1.0,
                "away_starter_runs": 1.0,
                "winner": "home",
            },
            "baseline": {
                "starter_ip": {"home": 4.0, "away": 4.0},
                "starter_runs": {"home": 2.0, "away": 2.0},
                "team_runs": {"home": 1.0, "away": 1.0},
                "home_win_probability": 0.5,
            },
            "diagnostic": False,
            "retrospective": False,
            "leakage": False,
            "identity_conflict": False,
            "odds_isolated": True,
        }
        rows.append(row)
    return rows


class PromotionContractTest(unittest.TestCase):
    def test_blocks_are_chronological_non_overlapping_and_trailing_is_aggregate_only(self):
        rows = promotion_rows()
        reversed_rows = list(reversed(rows))

        report = build_shadow_blocks(reversed_rows, shadow_start=EPOCH)

        self.assertEqual(report["eligible_n"], 100)
        self.assertEqual(len(report["blocks"]), 3)
        self.assertEqual(report["trailing_n"], 10)
        self.assertEqual(
            [len(block["games"]) for block in report["blocks"]], [30, 30, 30]
        )
        block_ids = [game["game_id"] for block in report["blocks"] for game in block["games"]]
        self.assertEqual(len(block_ids), len(set(block_ids)))
        self.assertEqual(block_ids, [row["game_id"] for row in rows[:90]])
        self.assertEqual(
            report["aggregate"]["candidate_n"], 100,
            "the trailing ten must remain in aggregate denominators",
        )

    def test_gate_results_are_records_and_passing_fixture_promotes(self):
        report = evaluate_promotion(promotion_rows(), shadow_start=EPOCH)

        self.assertEqual(report["decision"], "PROMOTE")
        self.assertTrue(all(isinstance(gate, GateResult) for gate in report["gates"]))
        self.assertTrue(all(gate.passed for gate in report["gates"]))
        self.assertIn("aggregate_c_rate", report["metrics"])
        self.assertEqual(report["metrics"]["eligible_n"], 100)

    def test_machine_and_markdown_reports_include_every_gate_and_denominator(self):
        report = evaluate_promotion(promotion_rows(), shadow_start=EPOCH)

        with tempfile.TemporaryDirectory() as directory:
            paths = write_promotion_reports(report, directory)
            machine = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
            markdown = Path(paths["markdown"]).read_text(encoding="utf-8")

        self.assertEqual(machine["decision"], "PROMOTE")
        self.assertEqual(machine["metrics"]["eligible_n"], 100)
        self.assertEqual(len(machine["gates"]), len(report["gates"]))
        self.assertIn("Leave-One-Group-Out", markdown)
        self.assertIn("eligible_n", markdown)
        self.assertIn("aggregate C-rate", markdown)

    def test_insufficient_sample_defers_without_using_trailing_block_as_stability(self):
        report = evaluate_promotion(promotion_rows()[:89], shadow_start=EPOCH)

        self.assertEqual(report["decision"], "DEFER")
        self.assertFalse(report["gates_by_name"]["minimum eligible games"].passed)
        self.assertFalse(report["gates_by_name"]["minimum completed blocks"].passed)

    def test_each_mandatory_performance_gate_can_reject(self):
        variants = {
            "aggregate": lambda row: row["v2"].update({"script_grade": "C"}),
            "block stability": lambda row: row["v2"].update({"script_grade": "C"}),
            "starter baseline": lambda row: row["v2"]["starter_ip"].update({"home": 3.0}),
            "team baseline": lambda row: row["v2"]["team_runs"].update({"home": 0.0}),
            "win baseline": lambda row: row["v2"].update({"home_win_probability": 0.5}),
            "v1 score": lambda row: row["v2"].update({"explicit_score": [20.0, 20.0]}),
        }
        for name, mutate in variants.items():
            with self.subTest(name=name):
                rows = promotion_rows()
                for row in rows:
                    mutate(row)
                report = evaluate_promotion(rows, shadow_start=EPOCH)
                self.assertEqual(report["decision"], "REJECT")

    def test_evidence_and_epoch_failures_are_explicit_and_never_pooled(self):
        rows = promotion_rows()
        rows[0]["v2"]["features"]["closing_odds"] = 1.4
        rows[1]["identity_conflict"] = True
        rows[2]["retrospective"] = True
        rows[3]["epoch_pins"]["config_hash"] = "sha256:" + "f" * 64

        report = evaluate_promotion(rows, shadow_start=EPOCH)

        self.assertNotEqual(report["decision"], "PROMOTE")
        reasons = set(report["rejected"][0]["reasons"] + report["rejected"][1]["reasons"])
        self.assertTrue({"odds_isolation_failure", "identity_conflict"} <= reasons)
        self.assertIn("retrospective_prediction", report["rejected"][2]["reasons"])
        self.assertIn("mixed_epoch", report["rejected"][3]["reasons"])

    def test_leave_one_group_out_requires_size_and_preserves_all_metric_deltas(self):
        rows = promotion_rows()
        for row in rows[:41]:
            row["park"] = "RARE-PARK"
        report = evaluate_promotion(rows, shadow_start=EPOCH)

        self.assertEqual(report["decision"], "DEFER")
        self.assertTrue(any(
            gate.name == "leave-one-group-out sensitivity" and not gate.passed
            for gate in report["gates"]
        ))

    def test_fit_and_calibration_hashes_quarantine_enrolled_games(self):
        rows = promotion_rows()

        report = evaluate_promotion(
            rows,
            shadow_start=EPOCH,
            training_row_hashes=(rows[0]["game_id"],),
            calibration_row_hashes=(rows[1]["game_id"],),
        )

        self.assertNotEqual(report["decision"], "PROMOTE")
        self.assertIn("enrolled_game_in_fit_rows", report["gates_by_name"]["shadow evidence integrity"].evidence)
        self.assertEqual(report["rejected"][0]["game_id"], rows[0]["game_id"])

    def test_row_provenance_rejects_hash_store_time_first_pitch_and_postgame_mismatches(self):
        rows = promotion_rows()
        rows[0]["v2_artifact"]["artifact_hash"] = "sha256:" + "f" * 64
        rows[1]["v1_stored_at"] = "2026-07-02T18:00:00+09:00"
        rows[2]["v2_artifact"]["scheduled_first_pitch"] = "2026-07-03T17:59:00+09:00"
        rows[3]["postgame_revision"] = "sha256:" + "b" * 64

        report = evaluate_promotion(rows, shadow_start=EPOCH)
        reasons = {
            reason
            for rejected in report["rejected"][:4]
            for reason in rejected["reasons"]
        }

        self.assertTrue({"artifact_hash_mismatch", "post_first_pitch", "first_pitch_mismatch", "official_postgame_mismatch"} <= reasons)


if __name__ == "__main__":
    unittest.main()
