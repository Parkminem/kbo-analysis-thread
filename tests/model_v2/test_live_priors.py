import math
import tempfile
import unittest
from pathlib import Path

from analysis_tools.model_v2.live_priors import LivePriorError, load_live_priors
from tests.model_v2.live_test_support import fitted_artifact, repository_config, write_artifact


EXPECTED_LABEL_MEAN_TARGETS = {
    "starter-appearance": {
        "outs",
        "batters_faced",
        "hits",
        "walks",
        "hit_by_pitch",
        "walks_hbp",
        "home_runs",
        "strikeouts",
        "runs",
        "exit_before_4",
        "exit_before_5",
        "exit_before_6",
    },
    "team-game-segment": {
        "traffic",
        "hits",
        "walks",
        "hit_by_pitch",
        "extra_base_hits",
        "home_runs",
        "gdp",
        "lob",
        "runs",
    },
    "reliever-appearance": {
        "entry_inning",
        "pitches",
        "inherited_runners",
        "runs",
    },
    "bullpen-segment": {"outs", "innings", "runs"},
}


class FittedLivePriorsTest(unittest.TestCase):
    def test_loads_fitted_strength_label_means_and_provenance(self):
        artifact = fitted_artifact(empirical_bayes_k=40.0, starter_outs=15.0)

        with tempfile.TemporaryDirectory() as directory:
            path = write_artifact(Path(directory) / "fitted.json", artifact)
            priors = load_live_priors(path, repository_config())

        self.assertEqual(priors.response_prior_strength, 40.0)
        self.assertAlmostEqual(
            priors.posterior_count("starter-appearance", "outs", 36.0, 2),
            (36.0 + 40.0 * 15.0) / 42.0,
        )
        self.assertEqual(
            priors.provenance(),
            {
                "model_version": artifact["model_version"],
                "feature_schema_hash": artifact["feature_schema_hash"],
                "parameter_hash": artifact["parameter_hash"],
                "fitted_artifact_hash": priors.fitted_artifact_hash,
            },
        )

    def test_rejects_prior_strength_that_disagrees_with_repository_config(self):
        artifact = fitted_artifact(empirical_bayes_k=30.0)

        with tempfile.TemporaryDirectory() as directory:
            path = write_artifact(Path(directory) / "fitted.json", artifact)
            with self.assertRaises(LivePriorError):
                load_live_priors(path, repository_config())

    def test_requires_the_exact_fitted_label_mean_targets_for_every_estimator(self):
        with tempfile.TemporaryDirectory() as directory:
            valid_path = write_artifact(
                Path(directory) / "valid.json", fitted_artifact()
            )
            loaded = load_live_priors(valid_path, repository_config())
            self.assertEqual(
                {
                    family: set(means)
                    for family, means in loaded.label_means.items()
                },
                EXPECTED_LABEL_MEAN_TARGETS,
            )

            invalid_artifacts = []
            for family, expected in EXPECTED_LABEL_MEAN_TARGETS.items():
                unexpected_only = fitted_artifact()
                unexpected_only["parameters"]["estimators"][family][
                    "label_means"
                ] = {"unexpected": 1.0}
                invalid_artifacts.append(
                    (f"{family} unexpected only", unexpected_only)
                )

                missing = fitted_artifact()
                missing["parameters"]["estimators"][family]["label_means"].pop(
                    sorted(expected)[0]
                )
                invalid_artifacts.append((f"{family} missing", missing))

                extra = fitted_artifact()
                extra["parameters"]["estimators"][family]["label_means"][
                    "unexpected"
                ] = 1.0
                invalid_artifacts.append((f"{family} extra", extra))

            for index, (name, artifact) in enumerate(invalid_artifacts):
                with self.subTest(name=name):
                    path = write_artifact(
                        Path(directory) / f"labels-{index}.json", artifact
                    )
                    with self.assertRaises(LivePriorError):
                        load_live_priors(path, repository_config())

    def test_rejects_missing_or_malformed_fitted_contracts(self):
        invalid_artifacts = []

        missing_strength = fitted_artifact()
        del missing_strength["parameters"]["selected_prior_strengths"][
            "empirical_bayes_k"
        ]
        invalid_artifacts.append(("missing strength", missing_strength))

        string_strength = fitted_artifact()
        string_strength["parameters"]["selected_prior_strengths"][
            "empirical_bayes_k"
        ] = "40"
        invalid_artifacts.append(("string strength", string_strength))

        missing_estimator = fitted_artifact()
        del missing_estimator["parameters"]["estimators"]["bullpen-segment"]
        invalid_artifacts.append(("missing estimator", missing_estimator))

        missing_label_means = fitted_artifact()
        del missing_label_means["parameters"]["estimators"][
            "team-game-segment"
        ]["label_means"]
        invalid_artifacts.append(("missing label means", missing_label_means))

        non_numeric_mean = fitted_artifact()
        non_numeric_mean["parameters"]["estimators"]["starter-appearance"][
            "label_means"
        ]["outs"] = "15"
        invalid_artifacts.append(("non-numeric mean", non_numeric_mean))

        non_finite_mean = fitted_artifact()
        non_finite_mean["parameters"]["estimators"]["starter-appearance"][
            "label_means"
        ]["outs"] = math.nan
        invalid_artifacts.append(("non-finite mean", non_finite_mean))

        overflowing_mean = fitted_artifact()
        overflowing_mean["parameters"]["estimators"]["starter-appearance"][
            "label_means"
        ]["outs"] = 10**400
        invalid_artifacts.append(("overflowing mean", overflowing_mean))

        missing_hash = fitted_artifact()
        del missing_hash["parameter_hash"]
        invalid_artifacts.append(("missing hash", missing_hash))

        malformed_hash = fitted_artifact()
        malformed_hash["feature_schema_hash"] = "not-a-hash"
        invalid_artifacts.append(("malformed hash", malformed_hash))

        with tempfile.TemporaryDirectory() as directory:
            for index, (name, artifact) in enumerate(invalid_artifacts):
                with self.subTest(name=name):
                    path = write_artifact(
                        Path(directory) / f"invalid-{index}.json", artifact
                    )
                    with self.assertRaises(LivePriorError):
                        load_live_priors(path, repository_config())

    def test_rejects_invalid_posterior_inputs_and_unknown_labels(self):
        with tempfile.TemporaryDirectory() as directory:
            path = write_artifact(Path(directory) / "fitted.json", fitted_artifact())
            priors = load_live_priors(path, repository_config())

        invalid_counts = ((-1.0, 1), (1.0, -1), (math.inf, 1), (1.0, math.nan))
        for observed_total, opportunities in invalid_counts:
            with self.subTest(
                observed_total=observed_total, opportunities=opportunities
            ):
                with self.assertRaises(LivePriorError):
                    priors.posterior_count(
                        "starter-appearance",
                        "outs",
                        observed_total,
                        opportunities,
                    )

        with self.assertRaises(LivePriorError):
            priors.posterior_count("unknown-family", "outs", 1.0, 1)
        with self.assertRaises(LivePriorError):
            priors.posterior_count("starter-appearance", "unknown-target", 1.0, 1)


if __name__ == "__main__":
    unittest.main()
