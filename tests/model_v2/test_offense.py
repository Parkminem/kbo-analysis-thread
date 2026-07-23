import copy
import json
from pathlib import Path
import unittest

from analysis_tools.model_v2.offense import project_lineup


FIXTURE = Path(__file__).parents[1] / "fixtures" / "model_v2" / "offense_lineups.json"


def fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class OffenseProjectionTest(unittest.TestCase):
    def test_explicit_run_conversion_sets_neutral_damage_baseline(self):
        league = fixture()["league"] | {"run_conversion": 0.38}
        lineup = []
        for slot in range(1, 10):
            lineup.append(
                {
                    "slot": slot,
                    "expected_pa": 4.0,
                    **{key: value for key, value in league.items() if key not in {"response", "run_conversion"}},
                    "pitch_responses": [],
                    "velocity_responses": [],
                }
            )

        result = project_lineup(lineup, league=league)

        self.assertAlmostEqual(result["full_lineup"]["damage_rate"], 0.38)

    def test_traffic_and_damage_are_separate_stages(self):
        data = fixture()
        traffic = project_lineup(data["high_traffic_low_damage"], league=data["league"])
        damage = project_lineup(data["lower_traffic_high_damage"], league=data["league"])

        self.assertGreater(traffic["full_lineup"]["traffic_rate"], damage["full_lineup"]["traffic_rate"])
        self.assertLess(traffic["full_lineup"]["conversion_rate"], damage["full_lineup"]["conversion_rate"])
        self.assertGreater(damage["full_lineup"]["xbh_density"], traffic["full_lineup"]["xbh_density"])
        self.assertGreater(damage["full_lineup"]["hr_density"], traffic["full_lineup"]["hr_density"])

    def test_small_sample_response_cannot_outrank_established_damage(self):
        data = fixture()
        established = project_lineup(data["lower_traffic_high_damage"], league=data["league"])
        small_lineup = copy.deepcopy(data["lower_traffic_high_damage"])
        small_lineup[3] = data["small_sample_response"][0]
        small = project_lineup(small_lineup, league=data["league"])

        self.assertLess(small["batters"][3]["matchup_response"]["confidence"], 0.2)
        self.assertLess(small["full_lineup"]["damage_rate"], established["full_lineup"]["damage_rate"])
        self.assertLess(small["full_lineup"]["expected_runs"], established["full_lineup"]["expected_runs"])

    def test_power_gdp_speed_confidence_and_adjacency_have_owned_effects(self):
        data = fixture()
        base = project_lineup(data["high_traffic_low_damage"], league=data["league"])

        power = copy.deepcopy(data["high_traffic_low_damage"])
        for row in power:
            row["iso"] += 0.20
            row["xbh_rate"] += 0.06
            row["hr_rate"] += 0.04
        power_projection = project_lineup(power, league=data["league"])
        self.assertAlmostEqual(
            base["full_lineup"]["traffic_rate"],
            power_projection["full_lineup"]["traffic_rate"],
            places=12,
        )
        self.assertGreater(power_projection["full_lineup"]["damage_rate"], base["full_lineup"]["damage_rate"])

        gdp = copy.deepcopy(data["high_traffic_low_damage"])
        for row in gdp:
            row["gdp_rate"] = 0.25
        gdp_projection = project_lineup(gdp, league=data["league"])
        self.assertAlmostEqual(
            base["full_lineup"]["traffic_rate"],
            gdp_projection["full_lineup"]["traffic_rate"],
            places=12,
        )
        self.assertLess(gdp_projection["full_lineup"]["conversion_rate"], base["full_lineup"]["conversion_rate"])

        speed = copy.deepcopy(data["high_traffic_low_damage"])
        for row in speed:
            row["speed"] = 0.05
        speed_projection = project_lineup(speed, league=data["league"])
        self.assertLess(speed_projection["full_lineup"]["traffic_rate"], base["full_lineup"]["traffic_rate"])

        adjacency = copy.deepcopy(data["lower_traffic_high_damage"])
        adjacency[0]["slot"], adjacency[3]["slot"] = 4, 1
        adjacency_projection = project_lineup(adjacency, league=data["league"])
        original_damage = project_lineup(data["lower_traffic_high_damage"], league=data["league"])
        self.assertNotEqual(
            adjacency_projection["full_lineup"]["adjacency"],
            original_damage["full_lineup"]["adjacency"],
        )

        mixed_response = copy.deepcopy(data["lower_traffic_high_damage"])
        mixed_response[0]["pitch_responses"] = [{"label": "sweeper", "avg": 0.600, "opportunities": 5}]
        mixed_response[0]["velocity_responses"] = [{"label": "150+", "avg": 0.200, "opportunities": 200}]
        response_projection = project_lineup(mixed_response, league=data["league"])
        self.assertNotAlmostEqual(
            response_projection["batters"][0]["matchup_response"]["adjusted"],
            (0.600 + 0.200) / 2,
        )

    def test_views_and_quality_outputs_come_from_same_batter_outputs(self):
        data = fixture()
        result = project_lineup(data["high_traffic_low_damage"], league=data["league"], phase="prelineup")

        self.assertAlmostEqual(sum(result["expected_pa_weights"].values()), 1.0)
        self.assertGreater(result["full_lineup"]["expected_pa"], result["top_six"]["expected_pa"])
        self.assertAlmostEqual(result["lower_third"]["expected_pa"], result["full_lineup"]["expected_pa"] - result["top_six"]["expected_pa"])
        self.assertIn("lower_third_extension", result)
        self.assertEqual(result["lower_third_extension"], result["lower_third"])
        self.assertIn("team_run_components", result)
        self.assertEqual(
            result["team_run_components"]["expected_runs"],
            result["full_lineup"]["expected_runs"],
        )
        self.assertIn("dispersion", result["concentration"])
        self.assertIn("top_two_contribution_share", result["concentration"])
        self.assertLessEqual(result["confidence"], result["confidence_cap"])
        self.assertIn("missing_sample_flags", result)
        self.assertIsNone(result["final_lineup_promotion_metrics"])

        final = project_lineup(data["high_traffic_low_damage"], league=data["league"], phase="FINAL")
        self.assertIsNotNone(final["final_lineup_promotion_metrics"])


if __name__ == "__main__":
    unittest.main()
