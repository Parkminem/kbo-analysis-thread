from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from analysis_tools.pregame_pipeline.cli import main
from analysis_tools.pregame_pipeline.orchestrator import PipelineRun


class PregamePipelineCliTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.fitted = self.root / "fitted.json"
        self.config = self.root / "config.yaml"
        self.expected = self.root / "expected.json"
        self.lineups = self.root / "lineups.json"
        for path in (self.fitted, self.config, self.expected, self.lineups):
            path.write_text("{}", encoding="utf-8")

    def _run(self, *arguments):
        stdout = StringIO()
        with redirect_stdout(stdout):
            code = main(list(arguments))
        return code, json.loads(stdout.getvalue())

    def _run_fixture(self, status):
        return PipelineRun(
            status=status,
            run_id="fixture-run",
            game_date=date(2026, 7, 23),
            staging_root=self.root / "staging",
            games={},
            counts={"completed": 1, "blocked": 0, "partial": 0},
            metrics={},
            parity={"status": "passed"},
            baseball_hashes={},
            threshold_hashes={},
            v2_counts={"projected": 1, "blocked": 0, "market_partial": 0},
            hitter_count=18,
        )

    def test_finalize_json_summary_names_missing_v1_without_claiming_final(self):
        with patch(
            "analysis_tools.pregame_pipeline.cli.finalize_day",
            return_value=self._run_fixture("v1_input_required"),
        ):
            code, payload = self._run(
                "finalize",
                "--date", "2026-07-23",
                "--lineups", str(self.lineups),
                "--expected-lineups", str(self.expected),
                "--repo", str(self.root),
                "--fitted", str(self.fitted),
                "--config", str(self.config),
            )

        self.assertEqual(code, 3)
        self.assertEqual(payload["status"], "v1_input_required")
        self.assertIn("analysis_packet", payload)
        self.assertNotIn("published_root", payload)

    def test_contract_failures_are_compact_json_with_exit_code_two(self):
        code, payload = self._run("prepare", "--date", "not-a-date")

        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "invalid_contract")
        self.assertEqual(set(payload), {"status", "error"})

    def test_finalize_maps_parity_and_all_blocked_statuses(self):
        for status, code in (("parity_failure", 4), ("blocked", 5)):
            with self.subTest(status=status), patch(
                "analysis_tools.pregame_pipeline.cli.finalize_day",
                return_value=self._run_fixture(status),
            ):
                result, payload = self._run(
                    "finalize",
                    "--date", "2026-07-23",
                    "--lineups", str(self.lineups),
                    "--expected-lineups", str(self.expected),
                    "--repo", str(self.root),
                    "--fitted", str(self.fitted),
                    "--config", str(self.config),
                )
            self.assertEqual(result, code)
            self.assertEqual(payload["status"], status)


if __name__ == "__main__":
    unittest.main()
