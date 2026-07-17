import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO

from analysis_tools.model_v2.cli import main


ROOT = Path(__file__).parents[1]
SIMULATION_FIXTURE = ROOT / "fixtures" / "model_v2" / "simulation_input.json"
FITTED_FIXTURE = ROOT / "fixtures" / "model_v2" / "fitted_model.json"
THRESHOLD_FIXTURE = ROOT / "fixtures" / "model_v2" / "market_thresholds.json"


class ProjectionCliTest(unittest.TestCase):
    def run_command(self, *arguments):
        output = StringIO()
        with redirect_stdout(output):
            code = main(list(arguments))
        return code, json.loads(output.getvalue())

    def test_projection_writes_baseball_projection_before_optional_market_evaluation(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "projection.json"
            code, summary = self.run_command(
                "project",
                "--pregame",
                str(SIMULATION_FIXTURE),
                "--fitted",
                str(FITTED_FIXTURE),
                "--thresholds",
                str(THRESHOLD_FIXTURE),
                "--output",
                str(output),
            )

            self.assertEqual(code, 0)
            payload = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(summary["baseball_input_hash"], payload["baseball_projection"]["baseball_input_hash"])
            self.assertIn("baseball_projection", payload)
            self.assertIn("market_evaluation", payload)
            self.assertLess(
                output.read_text(encoding="utf-8").index("baseball_projection"),
                output.read_text(encoding="utf-8").index("market_evaluation"),
            )

    def test_projection_without_thresholds_succeeds_and_reports_unavailable_market(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "baseball-only.json"
            code, _ = self.run_command(
                "project",
                "--pregame",
                str(SIMULATION_FIXTURE),
                "--fitted",
                str(FITTED_FIXTURE),
                "--output",
                str(output),
            )

            self.assertEqual(code, 0)
            payload = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(payload["market_evaluation"]["status"], "unavailable")
            self.assertEqual(payload["market_evaluation"]["priorities"], [])


if __name__ == "__main__":
    unittest.main()
