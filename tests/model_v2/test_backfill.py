from copy import deepcopy
from pathlib import Path
import json
import tempfile
import unittest

from analysis_tools.model_v2.audit import grade_game
from analysis_tools.model_v2.backfill import BackfillError, backfill_audit, load_manifest
from analysis_tools.model_v2.config import load_config
from analysis_tools.model_v2.reference_stats import validate_reference_statistics
from analysis_tools.model_v2.schemas import PregameArtifact

from tests.model_v2.test_audit import _postgame, _pregame


ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "model_v2"
REFERENCE = ROOT / "data" / "fitted" / "reference-stats-v1.json"
CONFIG = ROOT / "config" / "model_v2.yaml"


class BackfillTest(unittest.TestCase):
    def setUp(self):
        self.fixture = FIXTURES / "backfill_three_games.json"
        self.reference = validate_reference_statistics(REFERENCE)
        self.config = load_config(CONFIG)

    def test_fixture_orchestration_counts_scored_and_excluded_games(self):
        def load_evidence(candidate):
            if candidate.game_id.endswith("AWAY-HOME"):
                claims = json.loads((FIXTURES / "audit_cases.json").read_text())[
                    "wrong_starter_market_win"
                ]["claims"]
                actual = json.loads((FIXTURES / "audit_cases.json").read_text())[
                    "wrong_starter_market_win"
                ]["actual"]
                pregame = _pregame(claims).model_copy(
                    update={"game_id": candidate.game_id}
                )
                postgame = _postgame(actual, self.reference.content_hash).model_copy(
                    update={"game_id": candidate.game_id}
                )
                return pregame, postgame, ()
            if candidate.game_id.endswith("AWAY2-HOME2"):
                return None, None, ("missing_pregame_evidence",)
            return None, None, ("cancelled",)

        with tempfile.TemporaryDirectory() as directory:
            summary = backfill_audit(
                self.config,
                self.fixture,
                source_inventory=None,
                reference_stats=self.reference,
                artifact_root=Path(directory),
                evidence_loader=load_evidence,
                expected_count=3,
            )

            self.assertEqual(summary.candidate_games, 3)
            self.assertEqual(summary.scored_games, 1)
            self.assertEqual(summary.excluded_games, 2)
            self.assertEqual(summary.grade_counts, {"A": 0, "B": 1, "C": 0})
            self.assertEqual(
                [game.exclusion_reasons for game in summary.games if game.excluded],
                [("missing_pregame_evidence",), ("cancelled",)],
            )
            self.assertTrue(all(not hasattr(game, "raw") for game in summary.games))

    def test_backfill_is_idempotent_and_summary_contains_only_paths_and_hashes(self):
        def load_evidence(candidate):
            if candidate.game_id.endswith("AWAY-HOME"):
                claims = {"side_margin": {"predicted_class": "close"}}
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
                return (
                    _pregame(claims).model_copy(update={"game_id": candidate.game_id}),
                    _postgame(actual, self.reference.content_hash).model_copy(
                        update={"game_id": candidate.game_id}
                    ),
                    (),
                )
            return None, None, ("missing_pregame_evidence",)

        with tempfile.TemporaryDirectory() as directory:
            first = backfill_audit(
                self.config,
                self.fixture,
                source_inventory=None,
                reference_stats=self.reference,
                artifact_root=Path(directory),
                evidence_loader=load_evidence,
                expected_count=3,
            )
            paths_before = sorted(
                str(path.relative_to(directory))
                for path in Path(directory).rglob("*")
                if path.is_file()
            )
            second = backfill_audit(
                self.config,
                self.fixture,
                source_inventory=None,
                reference_stats=self.reference,
                artifact_root=Path(directory),
                evidence_loader=load_evidence,
                expected_count=3,
            )
            paths_after = sorted(
                str(path.relative_to(directory))
                for path in Path(directory).rglob("*")
                if path.is_file()
            )

            self.assertEqual(first, second)
            self.assertEqual(paths_before, paths_after)
            self.assertTrue(all(game.audit_revision.startswith("sha256:") for game in first.games))
            self.assertTrue(all("source_text" not in game.to_dict() for game in first.games))

    def test_manifest_loader_rejects_duplicate_ids_and_wrong_count(self):
        raw = json.loads(self.fixture.read_text())
        raw["games"].append(deepcopy(raw["games"][0]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(BackfillError, "unique"):
                load_manifest(path, expected_count=3)

    def test_repository_window_has_exactly_73_unique_in_range(self):
        manifest = load_manifest(ROOT / "data" / "audit-inputs" / "audit-window.json")
        self.assertEqual(len(manifest), 73)
        self.assertEqual(len({game.game_id for game in manifest}), 73)
        self.assertTrue(
            all("2026-06-19" <= game.game_date.isoformat() <= "2026-07-09" for game in manifest)
        )


if __name__ == "__main__":
    unittest.main()
