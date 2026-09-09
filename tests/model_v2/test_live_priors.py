import hashlib
import json
import math
import tempfile
import unittest
from pathlib import Path

from analysis_tools.model_v2.live_priors import (
    LivePriorError,
    load_live_prior_snapshot,
    load_live_priors,
)
from analysis_tools.model_v2.schemas import FittedArtifact
from analysis_tools.model_v2.training_data import _jsonable
from tests.model_v2.live_test_support import (
    fitted_artifact,
    repository_config,
    starter_pitcher_ratio_bounds_contract,
    starter_pitcher_ratio_bounds_contract_v2,
    write_artifact,
)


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


def parameter_hash(parameters):
    canonical = json.dumps(
        _jsonable(parameters),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def write_artifact_bytes(artifact):
    return (
        json.dumps(
            _jsonable(artifact),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        + b"\n"
    )


class FittedLivePriorsTest(unittest.TestCase):
    def test_immutable_byte_snapshot_returns_validated_priors_and_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = write_artifact(Path(directory) / "fitted.json", fitted_artifact())
            encoded = path.read_bytes()

        priors, payload = load_live_prior_snapshot(encoded, repository_config())

        self.assertEqual(payload["parameter_hash"], priors.parameter_hash)
        self.assertEqual(
            priors.fitted_artifact_hash,
            "sha256:" + hashlib.sha256(encoded).hexdigest(),
        )
        with self.assertRaisesRegex(LivePriorError, "immutable bytes"):
            load_live_prior_snapshot(bytearray(encoded), repository_config())

    def test_loaded_priors_are_deeply_immutable_and_hide_mapping_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = write_artifact(Path(directory) / "fitted.json", fitted_artifact())
            priors = load_live_priors(path, repository_config())

        with self.assertRaises(TypeError):
            priors.label_means["starter-appearance"]["outs"] = 99.0
        with self.assertRaises(TypeError):
            priors.label_means["starter-appearance"] = {"outs": 99.0}
        with self.assertRaises(LivePriorError):
            priors.posterior_count("missing-family", "outs", 1.0, 1.0)
        with self.assertRaises(LivePriorError):
            priors.posterior_count("starter-appearance", "missing-target", 1.0, 1.0)
        with self.assertRaises(LivePriorError):
            priors.posterior_count([], "outs", 1.0, 1.0)

    def test_helper_emits_real_contract_hash_and_tampering_is_rejected(self):
        artifact = fitted_artifact()
        validated = FittedArtifact.model_validate(artifact)
        expected_hash = parameter_hash(artifact["parameters"])

        self.assertEqual(validated.parameter_hash, expected_hash)

        artifact["parameters"]["estimators"]["starter-appearance"][
            "label_means"
        ]["outs"] = 99.0
        with tempfile.TemporaryDirectory() as directory:
            path = write_artifact(Path(directory) / "tampered.json", artifact)
            with self.assertRaisesRegex(LivePriorError, "parameter_hash"):
                load_live_priors(path, repository_config())

    def test_posterior_count_stays_finite_for_huge_finite_values(self):
        artifact = fitted_artifact(starter_outs=1e308)
        with tempfile.TemporaryDirectory() as directory:
            path = write_artifact(Path(directory) / "huge.json", artifact)
            priors = load_live_priors(path, repository_config())

        posterior = priors.posterior_count(
            "starter-appearance", "outs", 1e308, 1e308
        )
        self.assertTrue(math.isfinite(posterior))
        self.assertAlmostEqual(posterior, 41.0)

    def test_rejects_duplicate_json_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.json"
            serialized = write_artifact(path, fitted_artifact()).read_text(
                encoding="utf-8"
            )
            needle = '"model_version":"kbo-v2-fit-v1"'
            duplicated = serialized.replace(
                needle,
                needle + ',"model_version":"duplicate-version"',
                1,
            )
            self.assertNotEqual(serialized, duplicated)
            path.write_text(duplicated, encoding="utf-8")
            with self.assertRaisesRegex(LivePriorError, "duplicate JSON key"):
                load_live_priors(path, repository_config())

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
                "pitcher_only_ratio_bounds_status": "fitted",
                "pitcher_only_ratio_bounds_sample_size": "100",
            },
        )

    def test_loads_strict_pitcher_ratio_bounds_from_hashed_parameters(self):
        artifact = fitted_artifact()

        priors, _payload = load_live_prior_snapshot(
            write_artifact_bytes(artifact),
            repository_config(),
        )

        self.assertEqual(
            {
                metric: dict(bounds)
                for metric, bounds in priors.pitcher_only_ratio_bounds.items()
            },
            {
                "traffic": {"lower": 0.65, "upper": 1.35},
                "damage": {"lower": 0.65, "upper": 1.35},
            },
        )
        self.assertEqual(priors.pitcher_only_ratio_bounds_status, "fitted")
        self.assertEqual(priors.pitcher_only_ratio_bounds_sample_size, 100)

    def test_missing_legacy_pitcher_ratio_bounds_use_neutral_contract(self):
        artifact = fitted_artifact(
            include_starter_ratio_bounds=False,
            fit_schema_version="1.0",
        )

        priors, _payload = load_live_prior_snapshot(
            write_artifact_bytes(artifact),
            repository_config(),
        )

        self.assertIsNone(priors.pitcher_only_ratio_bounds)
        self.assertEqual(
            priors.pitcher_only_ratio_bounds_status,
            "legacy_neutral",
        )
        self.assertEqual(priors.pitcher_only_ratio_bounds_sample_size, 0)

    def test_current_fit_schema_requires_ratio_bounds_even_after_reseal(self):
        artifact = fitted_artifact(
            include_starter_ratio_bounds=False,
            fit_schema_version="1.1",
        )

        with self.assertRaisesRegex(
            LivePriorError,
            "fit schema 1.1 requires starter pitcher ratio bounds",
        ):
            load_live_prior_snapshot(
                write_artifact_bytes(artifact),
                repository_config(),
            )

    def test_current_fit_schema_loads_v2_ratio_lineage(self):
        artifact = fitted_artifact(fit_schema_version="1.1")

        priors, _payload = load_live_prior_snapshot(
            write_artifact_bytes(artifact),
            repository_config(),
        )

        self.assertEqual(priors.pitcher_only_ratio_bounds_status, "fitted")
        self.assertEqual(
            priors.pitcher_only_ratio_bounds_sample_counts,
            {
                "unique_game_team": 100,
                "unique_pitchers": 30,
                "traffic": 100,
                "damage": 100,
            },
        )

    def test_unknown_future_fit_schema_is_rejected(self):
        artifact = fitted_artifact(fit_schema_version="9.9")

        with self.assertRaisesRegex(LivePriorError, "fit_schema_version"):
            load_live_prior_snapshot(
                write_artifact_bytes(artifact),
                repository_config(),
            )

    def test_insufficient_sample_lineage_is_explicitly_neutral(self):
        artifact = fitted_artifact()
        contract = starter_pitcher_ratio_bounds_contract()
        contract.update(
            {
                "status": "unavailable_insufficient_sample",
                "eligible_sample_size": 4,
                "reference_rates": None,
                "traffic": None,
                "damage": None,
            }
        )
        artifact["parameters"]["starter_pitcher_ratio_bounds"] = contract
        artifact["parameter_hash"] = parameter_hash(artifact["parameters"])

        priors, _payload = load_live_prior_snapshot(
            write_artifact_bytes(artifact),
            repository_config(),
        )

        self.assertIsNone(priors.pitcher_only_ratio_bounds)
        self.assertEqual(
            priors.pitcher_only_ratio_bounds_status,
            "unavailable_insufficient_sample",
        )
        self.assertEqual(priors.pitcher_only_ratio_bounds_sample_size, 4)

    def test_rejects_malformed_pitcher_ratio_bound_lineage(self):
        invalid = []
        for name, mutate in (
            (
                "zero lower",
                lambda contract: contract["traffic"].update(lower=0.0),
            ),
            (
                "reversed",
                lambda contract: contract["damage"].update(
                    lower=1.4,
                    upper=0.8,
                ),
            ),
            (
                "outside safety domain",
                lambda contract: contract["traffic"].update(upper=4.1),
            ),
            (
                "unknown field",
                lambda contract: contract.update(unexpected=True),
            ),
        ):
            artifact = fitted_artifact()
            contract = artifact["parameters"]["starter_pitcher_ratio_bounds"]
            mutate(contract)
            artifact["parameter_hash"] = parameter_hash(artifact["parameters"])
            invalid.append((name, artifact))

        for name, artifact in invalid:
            with self.subTest(name=name):
                with self.assertRaisesRegex(
                    LivePriorError,
                    "starter pitcher ratio bounds",
                ):
                    load_live_prior_snapshot(
                        write_artifact_bytes(artifact),
                        repository_config(),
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
                unexpected_only["parameter_hash"] = parameter_hash(
                    unexpected_only["parameters"]
                )
                invalid_artifacts.append(
                    (f"{family} unexpected only", unexpected_only)
                )

                missing = fitted_artifact()
                missing["parameters"]["estimators"][family]["label_means"].pop(
                    sorted(expected)[0]
                )
                missing["parameter_hash"] = parameter_hash(missing["parameters"])
                invalid_artifacts.append((f"{family} missing", missing))

                extra = fitted_artifact()
                extra["parameters"]["estimators"][family]["label_means"][
                    "unexpected"
                ] = 1.0
                extra["parameter_hash"] = parameter_hash(extra["parameters"])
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
