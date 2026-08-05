import copy
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO

from analysis_tools.model_v2.cli import _grading_market_contract, build_parser, main


ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "model_v2" / "e2e_game"
REFERENCE = ROOT / "data" / "fitted" / "reference-stats-v1.json"
CONFIG = ROOT / "config" / "model_v2.yaml"


class ModelV2EndToEndTest(unittest.TestCase):
    def run_command(self, *arguments):
        stdout = StringIO()
        stderr = StringIO()
        with redirect_stdout(stdout):
            code = main(list(arguments))
        payload = None
        if stdout.getvalue().strip():
            payload = json.loads(stdout.getvalue())
        return code, payload, stderr.getvalue()

    def load_fixture(self, name):
        return json.loads((FIXTURES / name).read_text(encoding="utf-8"))

    def test_grading_market_contract_uses_v1_selection_and_exact_snapshot_line(self):
        thresholds, selections = _grading_market_contract(
            {
                "categorical": {
                    "totals": {"first_five": "under"},
                }
            },
            {
                "market_evaluation": {
                "threshold_snapshot": {"first_five_total": 4.5},
                },
            },
        )

        self.assertEqual(thresholds, {"first_five_total": 4.5})
        self.assertEqual(
            selections,
            [{
                "kind": "first_five_total",
                "value": 4.5,
                "direction": "under",
            }],
        )

    def test_local_snapshot_workflow_is_deterministic_and_auditable(self):
        required = {
            "build-manifest", "cache-sources", "preflight-sources",
            "build-training-data", "build-reference-stats", "validate-reference-stats",
            "backfill", "validate-audit", "fit", "build-thresholds", "project",
            "project-slate",
            "start-shadow", "capture-v1", "enroll-shadow", "attach-postgame", "grade",
            "report-audit", "evaluate", "promotion",
        }
        parser = build_parser()
        commands = next(action for action in parser._actions if action.dest == "command")
        self.assertTrue(required <= set(commands.choices))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pregame_path = root / "pregame.json"
            pregame = self.load_fixture("pregame.json")
            pregame["visual_snapshot"] = self.load_fixture("visual.json")
            pregame_path.write_text(
                json.dumps(pregame, ensure_ascii=False),
                encoding="utf-8",
            )
            context_path = root / "context.json"
            context_path.write_text(
                json.dumps(self.load_fixture("context.json"), ensure_ascii=False),
                encoding="utf-8",
            )
            thresholds_path = root / "thresholds.json"
            thresholds_path.write_text(
                json.dumps(self.load_fixture("thresholds.json"), ensure_ascii=False),
                encoding="utf-8",
            )

            with_context = root / "with-context.json"
            code, _, error = self.run_command(
                "project", "--pregame", str(pregame_path),
                "--fitted", str(FIXTURES / "fitted.json"),
                "--thresholds", str(thresholds_path),
                "--identity-registry", str(FIXTURES / "identity_registry.json"),
                "--context", str(context_path),
                "--markdown-output", str(root / "analysis.md"),
                "--output", str(with_context),
            )
            self.assertEqual((code, error), (0, ""))
            contextual = json.loads(with_context.read_text(encoding="utf-8"))
            self.assertEqual(contextual["market_evaluation"]["status"], "available")
            self.assertGreater(contextual["baseball_projection"]["draw_count"], 9999)
            self.assertEqual(contextual["context_projection"]["traffic_multiplier"], 1.12)
            self.assertEqual(contextual["context_projection"]["strong_pick_cap"], 0.85)

            changed_odds = copy.deepcopy(self.load_fixture("thresholds.json"))
            changed_odds["moneyline"] = {"home_odds": 9.99, "away_odds": 1.01}
            odds_path = root / "changed-odds.json"
            odds_path.write_text(json.dumps(changed_odds), encoding="utf-8")
            odds_output = root / "changed-odds-projection.json"
            self.assertEqual(
                self.run_command(
                    "project", "--pregame", str(pregame_path),
                    "--fitted", str(FIXTURES / "fitted.json"),
                    "--thresholds", str(odds_path),
                    "--identity-registry", str(FIXTURES / "identity_registry.json"),
                    "--context", str(context_path), "--output", str(odds_output),
                )[0],
                0,
            )
            odds_projection = json.loads(odds_output.read_text(encoding="utf-8"))
            self.assertEqual(
                contextual["baseball_projection"],
                odds_projection["baseball_projection"],
            )

            changed_threshold = copy.deepcopy(self.load_fixture("thresholds.json"))
            changed_threshold["thresholds"]["full_game_total"] = 10.5
            threshold_path = root / "changed-threshold.json"
            threshold_path.write_text(json.dumps(changed_threshold), encoding="utf-8")
            threshold_output = root / "changed-threshold-projection.json"
            self.assertEqual(
                self.run_command(
                    "project", "--pregame", str(pregame_path),
                    "--fitted", str(FIXTURES / "fitted.json"),
                    "--thresholds", str(threshold_path),
                    "--identity-registry", str(FIXTURES / "identity_registry.json"),
                    "--context", str(context_path), "--output", str(threshold_output),
                )[0],
                0,
            )
            threshold_projection = json.loads(threshold_output.read_text(encoding="utf-8"))
            self.assertEqual(
                contextual["baseball_projection"],
                threshold_projection["baseball_projection"],
            )
            self.assertNotEqual(
                contextual["market_evaluation"],
                threshold_projection["market_evaluation"],
            )

            missing_threshold_output = root / "missing-threshold.json"
            self.assertEqual(
                self.run_command(
                    "project", "--pregame", str(pregame_path),
                    "--fitted", str(FIXTURES / "fitted.json"),
                    "--identity-registry", str(FIXTURES / "identity_registry.json"),
                    "--context", str(context_path), "--output", str(missing_threshold_output),
                )[0],
                0,
            )
            missing_threshold = json.loads(missing_threshold_output.read_text(encoding="utf-8"))
            self.assertEqual(missing_threshold["market_evaluation"]["status"], "unavailable")
            self.assertIn("thresholds_unavailable", missing_threshold["market_evaluation"]["data_quality"])
            self.assertEqual(missing_threshold["market_evaluation"]["priorities"], [])

            without_context_output = root / "without-context.json"
            self.assertEqual(
                self.run_command(
                    "project", "--pregame", str(pregame_path),
                    "--fitted", str(FIXTURES / "fitted.json"),
                    "--thresholds", str(thresholds_path),
                    "--identity-registry", str(FIXTURES / "identity_registry.json"),
                    "--output", str(without_context_output),
                )[0],
                0,
            )
            without_context = json.loads(without_context_output.read_text(encoding="utf-8"))
            self.assertNotEqual(
                contextual["baseball_projection"]["draw_hash"],
                without_context["baseball_projection"]["draw_hash"],
            )
            self.assertEqual(without_context["context_projection"]["traffic_multiplier"], 1.0)
            self.assertIn("missing_context", without_context["context_projection"]["uncertainty_flags"])
            self.assertGreater(
                without_context["context_projection"]["uncertainty"],
                contextual["context_projection"]["uncertainty"],
            )

            attached = root / "postgame-attached.json"
            code, _, error = self.run_command(
                "attach-postgame", "--pregame", str(pregame_path),
                "--postgame", str(FIXTURES / "postgame.json"), "--output", str(attached),
            )
            self.assertEqual((code, error), (0, ""))
            graded = root / "grade.json"
            self.assertEqual(
                self.run_command(
                    "grade", "--pregame", str(pregame_path), "--postgame", str(attached),
                    "--reference-stats", str(REFERENCE), "--config", str(CONFIG),
                    "--output", str(graded),
                )[0],
                0,
            )
            self.assertIn("script_grade", json.loads(graded.read_text(encoding="utf-8")))

            v1_path = root / "v1-capture.json"
            v1_path.write_text(
                json.dumps({
                    "game_id": pregame["game_id"],
                    "categorical": {
                        "totals": {"first_five": "under"},
                    },
                }),
                encoding="utf-8",
            )
            v2_path = root / "v2-projection.json"
            v2_path.write_text(
                json.dumps({
                    "game_id": pregame["game_id"],
                    "market_evaluation": {
                        "threshold_snapshot": {"first_five_total": 4.5},
                    },
                }),
                encoding="utf-8",
            )
            graded_market = root / "grade-market.json"
            self.assertEqual(
                self.run_command(
                    "grade",
                    "--pregame",
                    str(pregame_path),
                    "--v1-capture",
                    str(v1_path),
                    "--v2-projection",
                    str(v2_path),
                    "--postgame",
                    str(attached),
                    "--reference-stats",
                    str(REFERENCE),
                    "--config",
                    str(CONFIG),
                    "--output",
                    str(graded_market),
                )[0],
                0,
            )
            market_results = json.loads(
                graded_market.read_text(encoding="utf-8")
            )["market_results"]
            first_five = next(
                row
                for row in market_results
                if row["market_id"] == "first-five-total-under"
            )
            self.assertEqual(first_five["evidence"]["source_model"], "V1")

            markdown = (root / "analysis.md").read_text(encoding="utf-8")
            for heading in (
                "매치업", "선발 투수", "구종 구성", "구종별 수치", "타구 반응",
                "타격 사이클", "불펜", "수비와 포수", "구장과 날씨", "상품 표",
                "점수 분포", "우선순위",
            ):
                self.assertIn(heading, markdown)
            for forbidden in ("hit-heavy", "collapse watch", "HR/SLG under veto"):
                self.assertNotIn(forbidden, markdown)


if __name__ == "__main__":
    unittest.main()
