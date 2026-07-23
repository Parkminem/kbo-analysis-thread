from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date
from io import StringIO
import json
from pathlib import Path
from types import SimpleNamespace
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

    def test_exact_operator_commands_derive_paths_from_current_repo(self):
        expected_fitted = self.root / "data/fitted/v2-initial.json"
        expected_config = self.root / "config/model_v2.yaml"
        published = SimpleNamespace(
            run_id="fixture-run",
            root=self.root / "published",
            checksums={"FINALIZED": "sha256:" + "a" * 64},
        )
        with patch.object(Path, "cwd", return_value=self.root), patch(
            "analysis_tools.pregame_pipeline.cli.prepare_day",
            return_value=self._run_fixture("prepared"),
        ) as prepare, patch(
            "analysis_tools.pregame_pipeline.cli.finalize_day",
            return_value=self._run_fixture("v1_input_required"),
        ) as finalize, patch(
            "analysis_tools.pregame_pipeline.cli.publish_day",
            return_value=published,
        ) as publish:
            prepare_code, _prepare_payload = self._run(
                "prepare",
                "--date", "2026-07-24",
                "--expected-lineups",
                "cache/kbo_2026-07-24_expected_lineups.json",
            )
            finalize_code, _finalize_payload = self._run(
                "finalize",
                "--date", "2026-07-24",
                "--lineups",
                "data/pregame/2026-07-24/sources/confirmed-lineups.json",
                "--expected-lineups",
                "cache/kbo_2026-07-24_expected_lineups.json",
                "--verify-full-recompute",
            )
            publish_code, _publish_payload = self._run(
                "publish",
                "--date", "2026-07-24",
                "--run-id", "RUN_ID_FROM_FINALIZE",
                "--v1-root", "cache/pregame/2026-07-24/v1",
            )

        self.assertEqual((prepare_code, finalize_code, publish_code), (0, 3, 0))
        for options in (
            prepare.call_args.args[0],
            finalize.call_args.args[0],
            publish.call_args.args[0],
        ):
            self.assertEqual(options.repository_root, self.root)
            self.assertEqual(options.fitted_path, expected_fitted)
            self.assertEqual(options.config_path, expected_config)

    def test_explicit_repository_fitted_and_config_override_defaults(self):
        with patch(
            "analysis_tools.pregame_pipeline.cli.finalize_day",
            return_value=self._run_fixture("v1_input_required"),
        ) as finalize:
            code, _payload = self._run(
                "finalize",
                "--date", "2026-07-23",
                "--lineups", str(self.lineups),
                "--expected-lineups", str(self.expected),
                "--repo", str(self.root),
                "--fitted", str(self.fitted),
                "--config", str(self.config),
            )

        options = finalize.call_args.args[0]
        self.assertEqual(code, 3)
        self.assertEqual(options.repository_root, self.root)
        self.assertEqual(options.fitted_path, self.fitted)
        self.assertEqual(options.config_path, self.config)


if __name__ == "__main__":
    unittest.main()
