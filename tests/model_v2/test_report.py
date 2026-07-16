from copy import deepcopy
from pathlib import Path
import json
import tempfile
import unittest

from analysis_tools.model_v2.audit import grade_game
from analysis_tools.model_v2.backfill import backfill_audit
from analysis_tools.model_v2.config import load_config
from analysis_tools.model_v2.reference_stats import validate_reference_statistics
from analysis_tools.model_v2.report import (
    audit_consistency_errors,
    write_audit_reports,
)

from tests.model_v2.test_audit import _postgame, _pregame


ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "model_v2"
REFERENCE = ROOT / "data" / "fitted" / "reference-stats-v1.json"
CONFIG = ROOT / "config" / "model_v2.yaml"


class ReportTest(unittest.TestCase):
    def test_reports_keep_grade_counts_independent_of_market_results(self):
        reference = validate_reference_statistics(REFERENCE)
        config = load_config(CONFIG)
        claims = json.loads((FIXTURES / "audit_cases.json").read_text())["wrong_starter_market_win"]["claims"]
        actual = {
            "home_runs_by_inning": [1, 0, 0, 0, 0, 0, 0, 0, 0],
            "away_runs_by_inning": [0, 0, 0, 0, 0, 0, 0, 0, 0],
            "home_team": {"hits": 6, "walks": 2, "hit_by_pitch": 0, "runs": 1},
            "away_team": {"hits": 5, "walks": 1, "hit_by_pitch": 0, "runs": 0},
            "home_starter": {"outs": 18, "runs": 0},
            "away_starter": {"outs": 18, "runs": 1},
            "home_reliever": {"entry_inning": 7, "outs": 9, "runs": 0},
            "away_reliever": {"entry_inning": 7, "outs": 8, "runs": 0},
            "home_base_runs": 1.0,
            "away_base_runs": 0.5,
            "home_re24": 0.1,
            "away_re24": 0.0,
        }
        pregame = _pregame(claims)
        postgame = _postgame(actual, reference.content_hash)
        audit = grade_game(pregame, postgame, reference, config)
        changed = audit.model_copy(
            update={
                "market_results": ({
                    "market_id": "full_game_total",
                    "threshold": 8.5,
                    "result": "HIT",
                    "evidence": {},
                },)
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            summary = {
                "schema_version": 1,
                "candidate_games": 1,
                "scored_games": 1,
                "excluded_games": 0,
                "grade_counts": {changed.script_grade.value: 1},
                "unscorable_components": {},
                "games": [{
                    "game_id": changed.game_id,
                    "status": "SCORED",
                    "script_grade": changed.script_grade.value,
                    "script_score": changed.script_score,
                    "primary_cause": changed.primary_cause.value,
                    "secondary_tags": list(changed.secondary_tags),
                    "exclusion_reasons": [],
                    "pregame_revision": changed.pregame_revision,
                    "postgame_revision": changed.postgame_revision,
                    "audit_revision": "sha256:" + "d" * 64,
                    "artifact_paths": {},
                }],
            }
            paths = write_audit_reports(summary, Path(directory))
            rendered = json.loads(paths.summary_json.read_text(encoding="utf-8"))
            self.assertEqual(rendered["grade_counts"], {changed.script_grade.value: 1})
            self.assertIn("candidate games: 1", paths.summary_markdown.read_text(encoding="utf-8"))
            self.assertIn("game_id", paths.games_csv.read_text(encoding="utf-8").splitlines()[0])
            self.assertIn("primary_cause", paths.causes_csv.read_text(encoding="utf-8").splitlines()[0])

    def test_consistency_pass_reports_differences_without_quality_waiver(self):
        reference = validate_reference_statistics(REFERENCE)
        config = load_config(CONFIG)
        claims = json.loads((FIXTURES / "audit_cases.json").read_text())["wrong_starter_market_win"]["claims"]
        actual = {
            "home_runs_by_inning": [1, 0, 0, 0, 0, 0, 0, 0, 0],
            "away_runs_by_inning": [0, 0, 0, 0, 0, 0, 0, 0, 0],
            "home_team": {"hits": 6, "walks": 2, "hit_by_pitch": 0, "runs": 1},
            "away_team": {"hits": 5, "walks": 1, "hit_by_pitch": 0, "runs": 0},
            "home_starter": {"outs": 18, "runs": 0},
            "away_starter": {"outs": 18, "runs": 1},
            "home_reliever": {"entry_inning": 7, "outs": 9, "runs": 0},
            "away_reliever": {"entry_inning": 7, "outs": 8, "runs": 0},
            "home_base_runs": 1.0,
            "away_base_runs": 0.5,
            "home_re24": 0.1,
            "away_re24": 0.0,
        }
        first_pregame = _pregame(claims).model_copy(update={"game_id": "20260709-AWAY-HOME"})
        second_pregame = _pregame(claims).model_copy(update={"game_id": "20260709-AWAY2-HOME2"})
        first_postgame = _postgame(actual, reference.content_hash).model_copy(update={"game_id": first_pregame.game_id})
        second_postgame = _postgame(actual, reference.content_hash).model_copy(update={"game_id": second_pregame.game_id})
        first = grade_game(first_pregame, first_postgame, reference, config)
        second = grade_game(second_pregame, second_postgame, reference, config).model_copy(
            update={"primary_cause": "starter", "secondary_tags": ("variance_tag",)}
        )
        errors = audit_consistency_errors(
            ((first_pregame, first_postgame, first), (second_pregame, second_postgame, second))
        )
        self.assertTrue(any("primary_cause" in error for error in errors))
        self.assertTrue(any("secondary_tags" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
