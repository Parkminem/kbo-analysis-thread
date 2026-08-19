import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from analysis_tools.model_v2.sources import (
    NORMALIZED_SCHEMA_VERSION,
    NORMALIZER_REVISION,
    canonical_json_hash,
)
from analysis_tools.model_v2 import sources as source_module
from tools.build_daily_v2_bundle import (
    _history_candidate,
    _starter_profile,
    build_game_context_bundle,
    build_bullpen_profile,
    choose_statiz_row,
    excluded_visual_names,
    index_naver_pitcher_history,
    innings_to_outs,
    stabilize_rate,
)


class DailyReplayBundleTest(unittest.TestCase):
    def test_direct_script_help_bootstraps_repository_imports(self):
        repository = Path(__file__).resolve().parents[2]
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)

        completed = subprocess.run(
            [
                sys.executable,
                str(repository / "tools" / "build_daily_v2_bundle.py"),
                "--help",
            ],
            cwd=repository,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("usage:", completed.stdout)

    @staticmethod
    def _write_record(
        root,
        snapshot,
        game_id,
        away,
        home,
        *,
        path_game_id=None,
        regular_season=True,
        completion_status="final",
        fetched_at="2026-07-21T12:00:00+09:00",
    ):
        path = root / snapshot / (path_game_id or game_id) / "record.json"
        path.parent.mkdir(parents=True)
        parts = game_id.split("-")
        starters = [
            {
                "team_id": team_id,
                "source_player_id": str(rows[0].get("pcode", "")),
                "starter": True,
                "outs": innings_to_outs(rows[0].get("inn", "5.0")),
            }
            for team_id, rows in ((parts[1], away), (parts[2], home))
        ]
        normalized = [
            {
                "game_id": game_id,
                "regular_season": regular_season,
                "completion_status": completion_status,
                "pitcher_appearances": starters,
            }
        ]
        raw_payload = {
            "result": {
                "recordData": {
                    "pitchersBoxscore": {
                        "away": away,
                        "home": home,
                    }
                }
            }
        }
        path.write_text(
            json.dumps(
                {
                    "endpoint": "https://api-gw.sports.naver.com/game/record",
                    "request_params": {"gameId": game_id},
                    "fetched_at": fetched_at,
                    "http_metadata": {"status": 200},
                    "payload_hash": canonical_json_hash(raw_payload),
                    "normalized_schema_version": NORMALIZED_SCHEMA_VERSION,
                    "normalizer_revision": NORMALIZER_REVISION,
                    "normalized_hash": canonical_json_hash(
                        {
                            "normalized_schema_version": NORMALIZED_SCHEMA_VERSION,
                            "normalizer_revision": NORMALIZER_REVISION,
                            "rows": normalized,
                        }
                    ),
                    "normalized": normalized,
                    "payload": raw_payload,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return path

    def test_history_uses_canonical_reader_for_current_inline_envelope(self):
        with TemporaryDirectory() as raw:
            path = self._write_record(
                Path(raw),
                "snapshot",
                "20260720-HH-KIA",
                [self._pitcher("P1", "5.0")],
                [self._pitcher("P2", "6.0")],
            )

            envelope = source_module.read_verified_source_envelope(path)
            candidate = _history_candidate(path)
            history = index_naver_pitcher_history([path], "2026-07-22")

        self.assertEqual(candidate.fetched_at, envelope.fetched_at)
        self.assertEqual(candidate.game_id, envelope.normalized[0]["game_id"])
        self.assertEqual(candidate.boxes, envelope.payload["result"]["recordData"]["pitchersBoxscore"])
        self.assertEqual(history["P1"]["exit_opportunities"], 1)

    def test_history_uses_canonical_legacy_base_and_current_derivative(self):
        with TemporaryDirectory() as raw:
            path = self._write_record(
                Path(raw),
                "snapshot",
                "20260720-HH-KIA",
                [self._pitcher("P1", "5.0")],
                [self._pitcher("P2", "6.0")],
            )
            current = json.loads(path.read_text(encoding="utf-8"))
            rows = current["normalized"]
            legacy = {
                key: value
                for key, value in current.items()
                if key
                not in {
                    "normalized_hash",
                    "normalized_schema_version",
                    "normalizer_revision",
                }
            }
            path.write_text(json.dumps(legacy), encoding="utf-8")
            derivative_path = path.with_name(
                f"{path.stem}.{NORMALIZER_REVISION}.json"
            )
            derivative_path.write_text(
                json.dumps(
                    {
                        "payload_hash": current["payload_hash"],
                        "normalized_schema_version": NORMALIZED_SCHEMA_VERSION,
                        "normalizer_revision": NORMALIZER_REVISION,
                        "rows": rows,
                        "normalized_hash": current["normalized_hash"],
                    }
                ),
                encoding="utf-8",
            )

            envelope = source_module.read_verified_source_envelope(path)
            candidate = _history_candidate(path)
            history = index_naver_pitcher_history([path], "2026-07-22")

        self.assertEqual(envelope.quality_flags, ())
        self.assertEqual(candidate.game_id, envelope.normalized[0]["game_id"])
        self.assertEqual(history["P1"]["exit_opportunities"], 1)

    def test_history_matches_canonical_oversized_derivative_row_rejection(self):
        with TemporaryDirectory() as raw:
            path = self._write_record(
                Path(raw),
                "snapshot",
                "20260720-HH-KIA",
                [self._pitcher("P1", "5.0")],
                [self._pitcher("P2", "6.0")],
            )
            current = json.loads(path.read_text(encoding="utf-8"))
            rows = list(range(source_module.MAX_ROWS + 1))
            identity = {
                "normalized_schema_version": NORMALIZED_SCHEMA_VERSION,
                "normalizer_revision": NORMALIZER_REVISION,
                "rows": rows,
            }
            derivative_path = path.with_name(
                f"{path.stem}.{NORMALIZER_REVISION}.json"
            )
            derivative_path.write_text(
                json.dumps(
                    {
                        "payload_hash": current["payload_hash"],
                        **identity,
                        "normalized_hash": canonical_json_hash(identity),
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                source_module.SourceCacheError, "derivative rows"
            ):
                source_module.read_verified_source_envelope(path)
            history = index_naver_pitcher_history([path], "2026-07-22")

        self.assertEqual(history, {})

    def test_history_matches_canonical_duplicate_key_rejection(self):
        with TemporaryDirectory() as raw:
            path = self._write_record(
                Path(raw),
                "snapshot",
                "20260720-HH-KIA",
                [self._pitcher("P1", "5.0")],
                [self._pitcher("P2", "6.0")],
            )
            encoded = path.read_text(encoding="utf-8")
            path.write_text(
                encoded[:-1] + ', "payload_hash": "sha256:' + "0" * 64 + '"}',
                encoding="utf-8",
            )

            with self.assertRaises(source_module.SourceValidationError):
                source_module.read_verified_source_envelope(path)
            history = index_naver_pitcher_history([path], "2026-07-22")

        self.assertEqual(history, {})

    def test_history_matches_canonical_oversize_rejection(self):
        with TemporaryDirectory() as raw:
            path = self._write_record(
                Path(raw),
                "snapshot",
                "20260720-HH-KIA",
                [self._pitcher("P1", "5.0")],
                [self._pitcher("P2", "6.0")],
            )
            limit = len(path.read_bytes()) - 1

            with patch.object(source_module, "MAX_ENVELOPE_BYTES", limit):
                with self.assertRaises(source_module.SourceValidationError):
                    source_module.read_verified_source_envelope(path)
                history = index_naver_pitcher_history(
                    [path], "2026-07-22"
                )

        self.assertEqual(history, {})

    @staticmethod
    def _rehash_normalized(envelope):
        envelope["normalized_hash"] = canonical_json_hash(
            {
                "normalized_schema_version": envelope[
                    "normalized_schema_version"
                ],
                "normalizer_revision": envelope["normalizer_revision"],
                "rows": envelope["normalized"],
            }
        )

    @staticmethod
    def _pitcher(player_id, innings, *, name=None, game_count=10):
        return {
            "name": name or player_id,
            "pcode": player_id,
            "gameCount": game_count,
            "s": 0,
            "era": "3.20",
            "bf": 80,
            "r": 1,
            "inn": innings,
        }

    def test_converts_baseball_innings_to_outs(self):
        self.assertEqual(innings_to_outs("103.2"), 311)
        self.assertEqual(innings_to_outs("5.1"), 16)
        self.assertEqual(innings_to_outs("3⅓"), 10)
        self.assertEqual(innings_to_outs("4⅔"), 14)

    def test_stabilizes_small_samples_more_than_large_samples(self):
        small = stabilize_rate(0.500, 4, 0.330, 40)
        large = stabilize_rate(0.500, 400, 0.330, 40)
        self.assertLess(abs(small - 0.330), abs(large - 0.330))
        self.assertGreater(large, small)

    def test_disambiguates_same_name_by_team_position_hint(self):
        rows = [
            {"name": "박건우", "position": "RF", "PA": 340},
            {"name": "박건우", "position": "C", "PA": 14},
        ]
        self.assertEqual(choose_statiz_row(rows, "박건우", "NC", "DH")["position"], "RF")
        self.assertEqual(choose_statiz_row(rows, "박건우", "LT", "C")["position"], "C")

    def test_collects_visual_players_excluded_by_sample_policy(self):
        payload = {
            "teams": {
                "한화": {"excluded_samples": [{"name": "박정현", "reason": "tiny"}]},
                "NC": {"excluded_samples": [{"name": "블레인", "reason": "low_pa_new_import"}]},
                "LG": {"excluded_samples": []},
            }
        }
        self.assertEqual(excluded_visual_names(payload), {"박정현", "블레인"})

    def test_indexes_latest_season_sample_and_recent_pitch_counts(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            paths = []
            for game_id, game_count, saves, pitches in (
                ("20260716-HH-KIA", 20, 2, 18),
                ("20260721-HH-KIA", 25, 3, 12),
            ):
                path = root / game_id / "record.json"
                away = self._pitcher(
                    "P1", "5.0", name="테스트투수", game_count=game_count
                )
                away.update({"s": saves, "bf": pitches})
                home = self._pitcher("P2", "6.0", game_count=game_count)
                path = self._write_record(root, "snapshot", game_id, [away], [home])
                paths.append(path)

            history = index_naver_pitcher_history(paths, "2026-07-22")

        self.assertEqual(history["P1"]["appearances"], 25)
        self.assertEqual(history["P1"]["save_opportunities"], 3)
        self.assertEqual(
            history["P1"]["recent_appearances"],
            [
                {"days_ago": 1, "pitches": 12, "runs": 1},
                {"days_ago": 6, "pitches": 18, "runs": 1},
            ],
        )

    def test_starter_history_dedupes_exact_game_ids_but_keeps_doubleheaders(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            paths = []
            for snapshot in ("first", "duplicate"):
                paths.append(
                    self._write_record(
                        root,
                        snapshot,
                        "20260720-HH-KIA-G1",
                        [self._pitcher("P1", "3⅔")],
                        [self._pitcher("P2", "6.0")],
                        path_game_id=f"alias-{snapshot}",
                    )
                )
            paths.append(
                self._write_record(
                    root,
                    "first",
                    "20260720-HH-KIA-G2",
                    [self._pitcher("P1", "4.2")],
                    [self._pitcher("P2", "6.0")],
                )
            )

            history = index_naver_pitcher_history(paths, "2026-07-22")

        self.assertEqual(history["P1"]["exit_opportunities"], 2)
        self.assertEqual(history["P1"]["exit_before_4"], 1)
        self.assertEqual(history["P1"]["exit_before_5"], 2)
        self.assertEqual(history["P1"]["exit_before_6"], 2)

    def test_requires_final_regular_season_normalized_metadata_before_target(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            cases = [
                ("20260720-HH-KIA", True, "final"),
                ("20260315-HH-KIA", False, "final"),
                ("20260719-HH-KIA", True, "unknown"),
                ("20260722-HH-KIA", True, "final"),
                ("20250720-HH-KIA", True, "final"),
            ]
            paths = [
                self._write_record(
                    root,
                    f"snapshot-{index}",
                    game_id,
                    [self._pitcher(f"A{index}", "5.0")],
                    [self._pitcher(f"H{index}", "6.0")],
                    regular_season=regular_season,
                    completion_status=status,
                )
                for index, (game_id, regular_season, status) in enumerate(cases)
            ]
            malformed = self._write_record(
                root,
                "malformed",
                "20260718-HH-KIA",
                [self._pitcher("BAD-A", "5.0")],
                [self._pitcher("BAD-H", "6.0")],
            )
            payload = json.loads(malformed.read_text(encoding="utf-8"))
            payload["normalized"] = []
            self._rehash_normalized(payload)
            malformed.write_text(json.dumps(payload), encoding="utf-8")
            paths.append(malformed)

            history = index_naver_pitcher_history(paths, "2026-07-22")

        self.assertEqual(set(history), {"A0", "H0"})
        self.assertEqual(
            sum(row.get("exit_opportunities", 0) for row in history.values()),
            2,
        )

    def test_invalid_duplicate_does_not_hide_later_valid_snapshot(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            invalid = self._pitcher("P1", "5.0")
            invalid.pop("inn")
            paths = [
                self._write_record(
                    root,
                    "a-invalid",
                    "20260720-HH-KIA",
                    [invalid],
                    [self._pitcher("P2", "6.0")],
                ),
                self._write_record(
                    root,
                    "z-valid",
                    "20260720-HH-KIA",
                    [self._pitcher("P1", "5.1")],
                    [self._pitcher("P2", "6.0")],
                ),
            ]

            history = index_naver_pitcher_history(paths, "2026-07-22")

        self.assertIn("exit_opportunities", history["P1"])
        self.assertEqual(history["P1"]["exit_opportunities"], 1)
        self.assertEqual(history["P1"]["exit_before_6"], 1)

    def test_tampered_payload_and_normalized_envelopes_do_not_contribute(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            payload_path = self._write_record(
                root,
                "payload-tampered",
                "20260719-HH-KIA",
                [self._pitcher("PAYLOAD-A", "5.0")],
                [self._pitcher("PAYLOAD-H", "6.0")],
            )
            normalized_path = self._write_record(
                root,
                "normalized-tampered",
                "20260720-HH-KIA",
                [self._pitcher("NORMALIZED-A", "5.0")],
                [self._pitcher("NORMALIZED-H", "6.0")],
            )
            payload = json.loads(payload_path.read_text(encoding="utf-8"))
            payload["payload"]["tampered"] = True
            payload_path.write_text(json.dumps(payload), encoding="utf-8")
            normalized = json.loads(
                normalized_path.read_text(encoding="utf-8")
            )
            normalized["normalized"][0]["tampered"] = True
            normalized_path.write_text(
                json.dumps(normalized), encoding="utf-8"
            )

            history = index_naver_pitcher_history(
                [payload_path, normalized_path],
                "2026-07-22",
            )

        self.assertEqual(history, {})

    def test_missing_malformed_and_mismatched_envelope_hashes_are_rejected(self):
        mutations = (
            ("missing payload hash", lambda row: row.pop("payload_hash")),
            ("boolean payload hash", lambda row: row.update(payload_hash=True)),
            (
                "malformed normalized hash",
                lambda row: row.update(normalized_hash="sha256:not-a-digest"),
            ),
            (
                "mismatched normalized hash",
                lambda row: row.update(
                    normalized_hash="sha256:" + "0" * 64
                ),
            ),
        )
        for index, (label, mutate) in enumerate(mutations):
            with self.subTest(label=label), TemporaryDirectory() as raw:
                path = self._write_record(
                    Path(raw),
                    "snapshot",
                    f"202607{10 + index:02d}-HH-KIA",
                    [self._pitcher(f"A{index}", "5.0")],
                    [self._pitcher(f"H{index}", "6.0")],
                )
                envelope = json.loads(path.read_text(encoding="utf-8"))
                mutate(envelope)
                path.write_text(json.dumps(envelope), encoding="utf-8")

                history = index_naver_pitcher_history(
                    [path], "2026-07-22"
                )

                self.assertEqual(history, {})

    def test_unsupported_or_missing_normalized_semantics_are_rejected(self):
        mutations = (
            (
                "missing schema",
                lambda row: row.pop("normalized_schema_version"),
            ),
            (
                "unsupported schema",
                lambda row: row.update(
                    normalized_schema_version="task6-normalized-envelope-v2"
                ),
            ),
            (
                "boolean revision",
                lambda row: row.update(normalizer_revision=True),
            ),
            (
                "unsupported revision",
                lambda row: row.update(
                    normalizer_revision="kbo-model-v2-unsupported"
                ),
            ),
        )
        for index, (label, mutate) in enumerate(mutations):
            with self.subTest(label=label), TemporaryDirectory() as raw:
                path = self._write_record(
                    Path(raw),
                    "snapshot",
                    f"202607{10 + index:02d}-HH-KIA",
                    [self._pitcher(f"A{index}", "5.0")],
                    [self._pitcher(f"H{index}", "6.0")],
                )
                envelope = json.loads(path.read_text(encoding="utf-8"))
                mutate(envelope)
                path.write_text(json.dumps(envelope), encoding="utf-8")

                history = index_naver_pitcher_history(
                    [path], "2026-07-22"
                )

                self.assertEqual(history, {})

    def test_invalid_envelope_duplicate_does_not_hide_later_valid_snapshot(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            invalid = self._write_record(
                root,
                "a-invalid",
                "20260720-HH-KIA",
                [self._pitcher("P1", "3.0")],
                [self._pitcher("P2", "6.0")],
            )
            envelope = json.loads(invalid.read_text(encoding="utf-8"))
            envelope["payload"]["tampered"] = True
            invalid.write_text(json.dumps(envelope), encoding="utf-8")
            valid = self._write_record(
                root,
                "z-valid",
                "20260720-HH-KIA",
                [self._pitcher("P1", "5.1")],
                [self._pitcher("P2", "6.0")],
            )

            history = index_naver_pitcher_history(
                [invalid, valid], "2026-07-22"
            )

        self.assertIn("exit_opportunities", history["P1"])
        self.assertEqual(history["P1"]["exit_opportunities"], 1)
        self.assertEqual(history["P1"]["exit_before_6"], 1)

    def test_conflicting_starter_snapshots_exclude_only_affected_side_exit(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            paths = [
                self._write_record(
                    root,
                    "a",
                    "20260720-HH-KIA",
                    [self._pitcher("P1", "3.2"), self._pitcher("RP", "1.0")],
                    [self._pitcher("P2", "6.0")],
                    fetched_at="2026-07-20T22:00:00+09:00",
                ),
                self._write_record(
                    root,
                    "b",
                    "20260720-HH-KIA",
                    [self._pitcher("P1", "6.0"), self._pitcher("RP", "1.0")],
                    [self._pitcher("P2", "6.0")],
                    fetched_at="2026-07-20T23:00:00+09:00",
                ),
            ]

            history = index_naver_pitcher_history(paths, "2026-07-22")

        self.assertNotIn("exit_opportunities", history["P1"])
        self.assertEqual(history["P2"]["exit_opportunities"], 1)
        self.assertIn("RP", history)

    def test_latest_duplicate_supplies_cumulative_rows_without_recounting_starter(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            older_reliever = self._pitcher("RP", "1.0", game_count=8)
            older_reliever.update({"era": "2.00", "s": 1})
            latest_reliever = self._pitcher("RP", "1.0", game_count=9)
            latest_reliever.update({"era": "7.50", "s": 2})
            paths = [
                self._write_record(
                    root,
                    "latest",
                    "20260720-HH-KIA",
                    [self._pitcher("SP", "5.0"), latest_reliever],
                    [self._pitcher("P2", "6.0")],
                    fetched_at="2026-07-21T01:00:00+09:00",
                ),
                self._write_record(
                    root,
                    "older",
                    "20260720-HH-KIA",
                    [self._pitcher("SP", "5.0"), older_reliever],
                    [self._pitcher("P2", "6.0")],
                    fetched_at="2026-07-20T23:00:00+09:00",
                ),
            ]

            history = index_naver_pitcher_history(paths, "2026-07-22")

        self.assertEqual(history["SP"]["exit_opportunities"], 1)
        self.assertEqual(history["RP"]["appearances"], 9)
        self.assertEqual(history["RP"]["save_opportunities"], 2)
        self.assertEqual(history["RP"]["era"], 7.5)
        self.assertEqual(len(history["RP"]["recent_appearances"]), 1)

    def test_g2_supersedes_g1_cumulative_totals_but_both_appearances_count(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            g1 = self._pitcher("SP", "5.0", game_count=10)
            g1.update({"s": 1, "era": "3.10", "bf": 81})
            g2 = self._pitcher("SP", "4.0", game_count=11)
            g2.update({"s": 2, "era": "2.90", "bf": 72})
            paths = [
                self._write_record(
                    root,
                    "snapshot",
                    "20260720-HH-KIA-G2",
                    [g2],
                    [self._pitcher("P2", "6.0")],
                    fetched_at="2026-07-20T23:30:00+09:00",
                ),
                self._write_record(
                    root,
                    "snapshot",
                    "20260720-HH-KIA-G1",
                    [g1],
                    [self._pitcher("P2", "6.0")],
                    fetched_at="2026-07-20T18:00:00+09:00",
                ),
            ]

            history = index_naver_pitcher_history(paths, "2026-07-22")

        self.assertEqual(history["SP"]["appearances"], 11)
        self.assertEqual(history["SP"]["save_opportunities"], 2)
        self.assertEqual(history["SP"]["era"], 2.9)
        self.assertEqual(history["SP"]["exit_opportunities"], 2)
        self.assertEqual(len(history["SP"]["recent_appearances"]), 2)

    def test_only_first_pitcher_row_contributes_starter_exit_history(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            path = self._write_record(
                root,
                "snapshot",
                "20260720-HH-KIA",
                [self._pitcher("SP", "4.1"), self._pitcher("RP", "0.2")],
                [self._pitcher("P2", "6.0")],
            )

            history = index_naver_pitcher_history([path], "2026-07-22")

        self.assertEqual(history["SP"]["exit_opportunities"], 1)
        self.assertNotIn("exit_opportunities", history["RP"])

    def test_starter_profile_merges_only_complete_trustworthy_exit_history(self):
        raw = {
            "currentSeasonStats": {
                "inn": "40.0",
                "bb": 10,
                "hp": 2,
                "hit": 35,
                "gameCount": 7,
                "hr": 4,
                "kk": 38,
                "r": 16,
                "gday": "20260721",
            },
            "currentPitKindStats": [],
        }
        identity = {
            "player_id": "SP",
            "team_id": "HH",
            "name": "선발",
            "handedness": "R",
        }
        history = {
            "exit_opportunities": 3,
            "exit_before_4": 0,
            "exit_before_5": 1,
            "exit_before_6": 2,
        }

        profile = _starter_profile(raw, identity, history)
        partial = _starter_profile(raw, identity, {"exit_opportunities": 3})

        self.assertEqual(profile["appearances"], 7)
        self.assertEqual(
            {field: profile[field] for field in history},
            history,
        )
        self.assertTrue(set(history).isdisjoint(partial))

    def test_builds_bullpen_from_today_roster_and_season_history(self):
        preview_team = {
            "pitcherBullpen": [
                {"playerName": "마무리", "playerCode": "P1"},
                {"playerName": "중간", "playerCode": "P2"},
            ]
        }
        context = {
            "bullpen": {
                "status": "core_fresh",
                "latest_usage": [
                    {"name": "중간", "pitches": 11, "tier": "B"}
                ],
            }
        }
        history = {
            "P1": {
                "name": "마무리",
                "appearances": 40,
                "save_opportunities": 18,
                "era": 2.80,
                "source_date": "2026-07-21",
                "recent_appearances": [],
            },
            "P2": {
                "name": "중간",
                "appearances": 32,
                "save_opportunities": 0,
                "era": 3.40,
                "source_date": "2026-07-21",
                "recent_appearances": [
                    {"days_ago": 1, "pitches": 11, "runs": 0}
                ],
            },
        }
        roles = {"마무리": {"tier": "S", "holds": 0}}

        profile = build_bullpen_profile(
            "한화", "HH", context, preview_team, history, roles, "2026-07-22"
        )

        self.assertEqual([row["player_id"] for row in profile["relievers"]], ["P1", "P2"])
        closer = profile["relievers"][0]
        self.assertEqual(closer["appearances"], 40)
        self.assertEqual(closer["save_opportunities"], 18)
        self.assertEqual(closer["role_tier"], "core")
        self.assertEqual(profile["effective_date"], "2026-07-21T23:59:59+09:00")

    def test_builds_versioned_game_context_from_frozen_park_factor(self):
        strict = {
            "games": [
                {
                    "game_id": "20260722-SS-WO",
                    "away_team_id": "SS",
                    "home_team_id": "WO",
                    "scheduled_first_pitch": "2026-07-22T18:30:00+09:00",
                }
            ]
        }
        legacy = {
            "games": [
                {"game_id": "20260722-SS-WO", "park": "서울 고척스카이돔"}
            ]
        }
        factors = {
            "effective_at": "2026-01-01T00:00:00+09:00",
            "content_hash": "sha256:" + "a" * 64,
            "venues": {
                "GOCHEOK": {
                    "traffic_multiplier": 0.95,
                    "xbh_multiplier": 0.94,
                    "hr_multiplier": 0.88,
                }
            },
        }

        result = build_game_context_bundle(strict, legacy, factors)

        context = result["games"][0]["context"]
        self.assertEqual(context["venue_id"], "GOCHEOK")
        self.assertEqual(context["roof_state"], "closed")
        self.assertEqual(context["park_factor"]["hr_multiplier"], 0.88)
        self.assertNotIn("weather", context)


if __name__ == "__main__":
    unittest.main()
