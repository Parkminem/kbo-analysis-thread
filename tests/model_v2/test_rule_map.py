import csv
import hashlib
import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[2]
RULE_MAP = ROOT / "analysis-model" / "v2" / "rule-map.csv"
V1_MAIN = ROOT / "analysis-model" / "main.md"
V1_FREEZE = ROOT / "analysis-model" / "versions" / "v1-frozen.json"
V1_SNAPSHOT = ROOT / "analysis-model" / "versions" / "v1-frozen.md"

PRIMARY_CAUSES = {
    "starter",
    "offense",
    "bullpen_defense",
    "segment_translation",
    "data_uncertainty",
    "external_variance",
}
DISPOSITIONS = {"live", "review_only", "historical"}
OWNERSHIP_NOTES = {"consolidated", "retained", "historical"}
REQUIRED_COLUMNS = {
    "legacy_rule_id",
    "source_heading",
    "source_line_anchor",
    "legacy_rule",
    "primary_cause",
    "secondary_tags",
    "destination_document",
    "destination_section",
    "disposition",
    "ownership_note",
}


class RuleMapTest(unittest.TestCase):
    def test_approved_repeated_error_overlay_is_single_owner_and_weight_neutral(self):
        text = V1_MAIN.read_text(encoding="utf-8")

        self.assertEqual(
            text.count("## Approved Repeated-Error Enforcement"),
            1,
        )
        for candidate_id in (
            "ENFORCE_F5_SIDE_TOTAL_CONSISTENCY",
            "PRESERVE_STARTER_COLLAPSE_TAIL",
            "NEUTRALIZE_LOW_CONFIDENCE_DIRECTION",
            "ENFORCE_RUN_CONVERSION_GATE",
        ):
            self.assertEqual(text.count(candidate_id), 1)
        self.assertIn("No new scoring weight is created", text)

    def test_maps_all_frozen_v1_miss_classes_without_duplicates(self):
        self.assertTrue(RULE_MAP.exists(), "Task 12 rule map is missing")
        with RULE_MAP.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))

        self.assertEqual(len(rows), 74)
        self.assertEqual(set(rows[0]), REQUIRED_COLUMNS)
        ids = [row["legacy_rule_id"] for row in rows]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(
            {row["primary_cause"] for row in rows},
            PRIMARY_CAUSES,
        )

        v1_lines = V1_MAIN.read_text(encoding="utf-8").splitlines()
        expected_legacy_rules = [
            line[2:].rstrip(".")
            for line in v1_lines[1624:1698]
            if line.startswith("- ")
        ]
        self.assertEqual(
            [row["legacy_rule"] for row in rows],
            expected_legacy_rules,
        )

        for row in rows:
            for column in (
                "legacy_rule_id",
                "source_heading",
                "source_line_anchor",
                "legacy_rule",
                "primary_cause",
                "destination_document",
                "destination_section",
                "disposition",
                "ownership_note",
            ):
                self.assertTrue(row[column].strip(), f"empty {column}: {row}")
            self.assertIn(row["primary_cause"], PRIMARY_CAUSES)
            self.assertIn(row["disposition"], DISPOSITIONS)
            self.assertIn(row["ownership_note"], OWNERSHIP_NOTES)
            self.assertRegex(row["source_line_anchor"], r"^main\.md:L\d+$")
            line_number = int(row["source_line_anchor"].split(":L", 1)[1])
            self.assertGreaterEqual(line_number, 1625)
            self.assertLessEqual(line_number, 1698)
            self.assertEqual(
                v1_lines[line_number - 1][2:].rstrip("."),
                row["legacy_rule"],
            )
            self.assertIn(
                row["destination_document"],
                {"analysis-model/v2/core.md", "analysis-model/v2/feature-contract.md", "analysis-model/v2/review-taxonomy.md"},
            )
            if row["disposition"] != "live":
                self.assertEqual(
                    row["destination_document"],
                    "analysis-model/v2/review-taxonomy.md",
                )
            if row["destination_document"] == "analysis-model/v2/core.md":
                self.assertEqual(row["disposition"], "live")

    def test_v1_snapshot_matches_recorded_freeze_hash_and_length(self):
        with V1_FREEZE.open(encoding="utf-8") as handle:
            frozen = json.load(handle)
        snapshot = V1_SNAPSHOT.read_bytes()
        actual = hashlib.sha256(snapshot).hexdigest()
        self.assertEqual(actual, frozen["sha256"])
        self.assertEqual(len(snapshot), frozen["byte_length"])


if __name__ == "__main__":
    unittest.main()
