"""Korean Markdown reports for live V2 game and slate artifacts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any

from .calibration_acceptance import (
    normalize_live_game_artifact,
    normalize_live_slate_artifact,
)
from .guardrail_labels import (
    FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
    shadow_guardrail_reason_label,
)
from .live_input import LiveInputError


_PRODUCT_ORDER = (
    "full_game_side",
    "full_game_total",
    "full_game_handicap",
    "first_five_side",
    "first_five_total",
)
_PRODUCT_LABELS = {
    "full_game_side": "풀게임 승패",
    "full_game_total": "풀게임 언더오버",
    "full_game_handicap": "풀게임 1.5 핸디캡",
    "first_five_side": "5이닝 승패",
    "first_five_total": "5이닝 언더오버",
}
_BOUND_ROW_OVERLAY_FIELDS = ("prospective_eligible", "shadow")
_AGREEMENT_LABELS = {
    "agree": "일치",
    "disagree": "불일치",
    "unavailable": "비교 불가",
}
_SAFE_COMPONENT = re.compile(
    r"^(?:[A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9._:-]{0,126}[A-Za-z0-9])$"
)
_GFM_TEXT_ENTITIES = {
    "!": "&#33;",
    "#": "&#35;",
    "*": "&#42;",
    "+": "&#43;",
    "-": "&#45;",
    "[": "&#91;",
    "]": "&#93;",
    "_": "&#95;",
    "`": "&#96;",
    "~": "&#126;",
}


class PinnedReportRoot:
    """Hold and verify one report-root directory identity."""

    __slots__ = ("fd", "identity", "path")

    def __init__(self, path):
        self.path = Path(os.path.abspath(os.fspath(path)))
        self.fd = -1
        self.identity = None
        self.path.mkdir(parents=True, exist_ok=True)
        try:
            self.fd = _open_directory(self.path, "report root")
            opened = os.fstat(self.fd)
            self.identity = (opened.st_dev, opened.st_ino)
            self.verify()
        except BaseException:
            self.close()
            raise

    def verify(self):
        if self.fd < 0:
            raise OSError("report root descriptor is closed")
        _verify_directory(self.path, self.fd, "report root")
        opened = os.fstat(self.fd)
        if (opened.st_dev, opened.st_ino) != self.identity:
            raise OSError("report root was replaced")

    def close(self):
        if self.fd >= 0:
            descriptor = self.fd
            self.fd = -1
            os.close(descriptor)

    def __enter__(self):
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self.close()


def render_live_game_report(
    game_artifact,
    *,
    expected_calibration_lineage=None,
    calibration_max_age_days=None,
    short_window_signals=None,
) -> str:
    """Render one projected or blocked game as Korean Markdown."""

    game = _mapping(game_artifact, "game artifact")
    if game.get("schema_version") in {"v2-live-game.v1", "v2-live-game.v2"}:
        overlay = {
            key: game.pop(key)
            for key in _BOUND_ROW_OVERLAY_FIELDS
            if key in game
        }
        try:
            game = normalize_live_game_artifact(
                game,
                expected_lineage=expected_calibration_lineage,
                max_age_days=calibration_max_age_days,
            )
        except ValueError as error:
            raise LiveInputError(str(error)) from error
        game.pop("source_schema_version", None)
        game.update(overlay)
    game_id = _text(game.get("game_id"), "확인되지 않은 경기")
    signal_routes = _normalize_short_window_routes(
        short_window_signals, ((game_id, game),)
    )
    matchup = _matchup(game)
    comparison = _optional_mapping(game.get("comparison"))
    lines = [
        f"# {_inline(matchup)} 정밀분석",
        "",
        f"- 경기 ID: {_cell(game_id)}",
    ]
    lines.extend(_data_quality_section((game,)))
    lines.extend(_matchup_section((game,)))
    lines.extend(
        _short_window_section(
            (game_id, signal)
            for signal in signal_routes.get(game_id, ())
        )
    )
    lines.extend(_review_section((game,)))
    lines.extend(_comparison_section((game,)))
    lines.extend(_product_section((game,)))
    lines.extend(_v1_priority_section((game,), game_report=True))
    lines.extend(_v2_priority_section((game,), game_report=True))
    if game.get("status") == "projected" and not comparison:
        lines.extend(("", "- 비교 자료가 없어 V1·V2 선택을 표시하지 않았습니다."))
    return "\n".join(lines).rstrip() + "\n"


def render_live_slate_report(
    slate_artifact,
    *,
    expected_calibration_lineage=None,
    calibration_max_age_days=None,
    short_window_signals=None,
) -> str:
    """Render a Task 7 game-id keyed slate result as Korean Markdown."""

    slate = _mapping(slate_artifact, "slate artifact")
    if slate.get("schema_version") in {"v2-live-slate.v1", "v2-live-slate.v2"}:
        try:
            slate = normalize_live_slate_artifact(slate)
        except ValueError as error:
            raise LiveInputError(str(error)) from error
        slate.pop("source_schema_version", None)
    game_items = _slate_game_items(
        slate,
        expected_calibration_lineage=expected_calibration_lineage,
        calibration_max_age_days=calibration_max_age_days,
    )
    games = tuple(game for _game_key, game in game_items)
    signal_routes = _normalize_short_window_routes(
        short_window_signals, game_items
    )
    mode = _text(slate.get("mode"), "unknown")
    counts = _optional_mapping(slate.get("counts"))
    projected_count = _validated_count(
        counts.get("projected", 0), "projected"
    )
    blocked_count = _validated_count(counts.get("blocked", 0), "blocked")
    partial_count = _validated_count(
        counts.get("market_partial", 0), "market_partial"
    )
    lines = [
        "# KBO 전 경기 정밀분석",
        "",
        f"- 실행 모드: {_cell(mode)}",
        "- 처리 결과: "
        f"예측 {_inline(projected_count)}경기, "
        f"차단 {_inline(blocked_count)}경기, "
        f"시장 일부 미확보 {_inline(partial_count)}경기",
    ]
    lines.extend(_data_quality_section(games))
    lines.extend(_matchup_section(games))
    lines.extend(
        _short_window_section(
            (game_key, signal)
            for game_key, _game in game_items
            for signal in signal_routes.get(game_key, ())
        )
    )
    lines.extend(_review_section(games))
    lines.extend(_comparison_section(games))
    lines.extend(_product_section(games))
    lines.extend(_v1_priority_section(games, game_report=False))
    lines.extend(_v2_priority_section(games, game_report=False))
    return "\n".join(lines).rstrip() + "\n"


def write_live_reports(
    slate_artifact,
    report_root,
    *,
    pinned_root=None,
    expected_calibration_lineage=None,
    calibration_max_age_days=None,
    short_window_signals=None,
    reporting_manifest_path=None,
    reporting_repository_root=None,
    reporting_config_path=None,
) -> dict[str, Any]:
    """Write deterministic immutable game and slate reports below one date."""

    slate = _mapping(slate_artifact, "slate artifact")
    if slate.get("schema_version") == "v2-live-slate.v2":
        try:
            slate = normalize_live_slate_artifact(slate)
        except ValueError as error:
            raise LiveInputError(str(error)) from error
        slate.pop("source_schema_version", None)
    games = _slate_game_items(
        slate,
        expected_calibration_lineage=expected_calibration_lineage,
        calibration_max_age_days=calibration_max_age_days,
    )
    source_inputs = (
        reporting_manifest_path,
        reporting_repository_root,
        reporting_config_path,
    )
    if any(value is not None for value in source_inputs):
        if not all(value is not None for value in source_inputs):
            raise ValueError("reporting source inputs must be supplied together")
        if short_window_signals is not None:
            raise ValueError(
                "reporting source inputs and short_window_signals are exclusive"
            )
        short_window_signals = _short_window_routes_from_sources(
            games,
            manifest_path=reporting_manifest_path,
            repository_root=reporting_repository_root,
            config_path=reporting_config_path,
        )
    signal_routes = _normalize_short_window_routes(short_window_signals, games)
    game_date = _validated_slate_date(slate, games)
    _safe_component(game_date, "game date")
    game_reports = {
        game_key: render_live_game_report(
            game,
            expected_calibration_lineage=expected_calibration_lineage,
            calibration_max_age_days=calibration_max_age_days,
            short_window_signals={
                game_key: signal_routes.get(game_key, ())
            },
        )
        for game_key, game in games
    }
    slate_report = render_live_slate_report(
        slate,
        expected_calibration_lineage=expected_calibration_lineage,
        calibration_max_age_days=calibration_max_age_days,
        short_window_signals=signal_routes,
    )
    root = Path(os.path.abspath(os.fspath(report_root)))
    date_root = root / game_date
    owns_root = pinned_root is None
    root_store = pinned_root if pinned_root is not None else PinnedReportRoot(root)
    date_fd = -1
    try:
        if not isinstance(root_store, PinnedReportRoot):
            raise TypeError("pinned_root must be a PinnedReportRoot")
        if root_store.path != root:
            raise ValueError("pinned report root does not match report_root")
        root_store.verify()
        root_fd = root_store.fd
        date_fd = _open_child_directory(root_fd, game_date)
        _verify_directory(root, root_fd, "report root")
        _verify_child_directory(root_fd, game_date, date_fd)

        game_paths = {}
        for game_key, game in games:
            _safe_component(game_key, "game result key")
            target = date_root / f"{game_key}.md"
            _write_immutable_text_at(
                date_fd,
                f"{game_key}.md",
                game_reports[game_key],
            )
            game_paths[game_key] = str(target)

        slate_path = date_root / "slate.md"
        _write_immutable_text_at(
            date_fd,
            "slate.md",
            slate_report,
        )
        os.fsync(date_fd)
        os.fsync(root_fd)
        _verify_directory(root, root_fd, "report root")
        _verify_child_directory(root_fd, game_date, date_fd)
    finally:
        root_to_close = -1
        if owns_root and root_store.fd >= 0:
            root_to_close = root_store.fd
            root_store.fd = -1
        _close_owned_fds(date_fd, root_to_close)
    return {
        "report_path": str(slate_path),
        "game_report_paths": game_paths,
    }


def _data_quality_section(games):
    lines = [
        "",
        "## 데이터 품질 및 제한",
        "",
        "| 경기 | 자료 분류 | 제한 사유 |",
        "| --- | --- | --- |",
    ]
    if not games:
        return [*lines, "| 경기 없음 | - | - |"]
    for game in games:
        quality = _optional_mapping(game.get("data_quality"))
        classification = _text(quality.get("classification"), "미확보")
        if quality.get("synthetic") is True:
            limitation = (
                "계약 검증용 중립 합성 입력이며 실제 선수 통계가 아닙니다. "
                "예상점수와 V2 우선순위는 실제 통계 기반 결과로 "
                "해석할 수 없습니다."
            )
        elif quality:
            limitation = "출처 기반 자료이며 별도 합성 자료 제한이 없습니다."
        else:
            limitation = "자료 분류가 확보되지 않았습니다."
        lines.append(
            "| "
            + " | ".join(
                _cell(value)
                for value in (_matchup(game), classification, limitation)
            )
            + " |"
        )
    return lines


def _short_window_section(signals):
    from .report import short_window_signal_summary

    rows = tuple(() if signals is None else signals)
    if not rows:
        return []
    return [
        "",
        "## V1 단기 타격 신호 (`short_window_signal`)",
        "",
        *(
            f"- {_inline(game_id)}: "
            f"{_inline(short_window_signal_summary(signal))}"
            for game_id, signal in rows
        ),
    ]


def _normalize_short_window_routes(signals, games):
    if signals is None:
        return {}
    if not isinstance(signals, Mapping):
        raise LiveInputError(
            "short_window_signals must be a game-id keyed mapping"
        )

    from .report import normalize_short_window_signal

    game_rows = tuple(games)
    known_games = {game_key: game for game_key, game in game_rows}
    try:
        route_keys = tuple(signals)
    except (LookupError, RuntimeError, TypeError, ValueError) as error:
        raise LiveInputError(
            "short_window_signals could not be materialized"
        ) from error
    if any(type(game_id) is not str or not game_id for game_id in route_keys):
        raise LiveInputError("short_window_signals game IDs must be strings")
    if len(route_keys) != len(set(route_keys)):
        raise LiveInputError("short_window_signals game IDs must be unique")
    unknown = sorted(set(route_keys).difference(known_games))
    if unknown:
        raise LiveInputError(
            f"short_window_signals contains unknown game: {unknown[0]}"
        )

    normalized = {}
    for game_id in route_keys:
        try:
            values = signals[game_id]
        except (LookupError, RuntimeError, TypeError, ValueError) as error:
            raise LiveInputError(
                f"short_window_signals game {game_id} could not be read"
            ) from error
        if not isinstance(values, Sequence) or isinstance(
            values, (str, bytes, bytearray)
        ):
            raise LiveInputError(
                f"short_window_signals game {game_id} must be a sequence"
            )
        values = tuple(values)
        if not values:
            normalized[game_id] = ()
            continue
        teams = _report_game_team_ids(known_games[game_id], game_id)
        rows = []
        seen_teams = set()
        for value in values:
            try:
                signal = normalize_short_window_signal(value)
            except (TypeError, ValueError) as error:
                raise LiveInputError(
                    f"invalid short_window_signal for game {game_id}: {error}"
                ) from error
            team_id = signal["team_id"]
            if team_id not in teams:
                raise LiveInputError(
                    f"short_window_signal team does not belong to game {game_id}"
                )
            if team_id in seen_teams:
                raise LiveInputError(
                    f"duplicate short_window_signal team for game {game_id}"
                )
            seen_teams.add(team_id)
            rows.append(signal)
        normalized[game_id] = tuple(rows)
    return normalized


def _report_game_team_ids(game, game_id):
    projection = _optional_mapping(game.get("baseball_projection"))
    full_game = _optional_mapping(projection.get("full_game"))
    away_team = full_game.get("away_team")
    home_team = full_game.get("home_team")
    if (
        type(away_team) is not str
        or not away_team
        or type(home_team) is not str
        or not home_team
        or away_team == home_team
    ):
        raise LiveInputError(
            f"short_window_signal team identities are unavailable for game {game_id}"
        )
    return frozenset((away_team, home_team))


def _short_window_routes_from_sources(
    games,
    *,
    manifest_path,
    repository_root,
    config_path,
):
    from .config import load_config_bytes
    from .live_sources import load_live_source_manifest_bytes
    from .report import short_window_signals_by_game

    try:
        manifest_bytes = Path(manifest_path).read_bytes()
        config_bytes = Path(config_path).read_bytes()
        bundle = load_live_source_manifest_bytes(
            manifest_bytes, repository_root
        )
        config = load_config_bytes(config_bytes, source=str(config_path))
    except (OSError, TypeError, ValueError) as error:
        raise LiveInputError(
            f"authenticated short-window reporting input is invalid: {error}"
        ) from error

    manifest_hash = _sha256_bytes(manifest_bytes)
    config_hash = _sha256_bytes(config_bytes)
    final_source_id = bundle.manifest.final_snapshot_source_id
    final_reference = bundle.reference(final_source_id)
    final_payload = bundle.payload(final_source_id)
    final_games = _source_game_index(final_payload, "final snapshot")
    routes = {}
    for game_key, artifact in games:
        if artifact.get("status") != "projected":
            continue
        game_id = artifact.get("game_id")
        if game_id != game_key or game_id not in final_games:
            raise LiveInputError(
                "short-window final snapshot game identity mismatch"
            )
        snapshot = final_games[game_id]
        away_team = snapshot.get("away_team_id")
        home_team = snapshot.get("home_team_id")
        if (
            type(away_team) is not str
            or not away_team
            or type(home_team) is not str
            or not home_team
            or away_team == home_team
        ):
            raise LiveInputError(
                f"short-window source teams are invalid for game {game_id}"
            )
        if _report_game_team_ids(artifact, game_id) != frozenset(
            (away_team, home_team)
        ):
            raise LiveInputError(
                f"short-window source teams do not match game {game_id}"
            )

        provenance = _optional_mapping(artifact.get("provenance"))
        if provenance.get("manifest_hash") != manifest_hash:
            raise LiveInputError(
                "short-window manifest does not match V2 provenance"
            )
        if provenance.get("config_hash") != config_hash:
            raise LiveInputError(
                "short-window config does not match V2 provenance"
            )
        referenced_ids = snapshot.get("referenced_source_ids")
        if not isinstance(referenced_ids, Sequence) or isinstance(
            referenced_ids, (str, bytes, bytearray)
        ):
            raise LiveInputError(
                f"short-window source references are invalid for game {game_id}"
            )
        referenced_ids = tuple(referenced_ids)
        if (
            any(
                type(source_id) is not str or not source_id
                for source_id in referenced_ids
            )
            or len(referenced_ids) != len(set(referenced_ids))
        ):
            raise LiveInputError(
                f"short-window source references are invalid for game {game_id}"
            )
        references = [final_reference]
        for source_id in referenced_ids:
            reference = bundle.reference(source_id)
            if reference.game_id not in (None, game_id):
                raise LiveInputError(
                    f"short-window source game identity mismatch for {game_id}"
                )
            references.append(reference)
        expected_hashes = sorted(
            {reference.sha256 for reference in references}
        )
        if provenance.get("source_hashes") != expected_hashes:
            raise LiveInputError(
                "short-window sources do not match V2 provenance"
            )
        evidence_references = [
            reference
            for reference in references
            if reference.kind == "baseball_evidence"
        ]
        if len(evidence_references) != 1:
            raise LiveInputError(
                f"short-window baseball evidence is ambiguous for game {game_id}"
            )
        evidence = _source_game_payload(
            bundle.payload(evidence_references[0].source_id),
            game_id,
            "baseball evidence",
        )
        for field, expected in (
            ("game_id", game_id),
            ("away_team_id", away_team),
            ("home_team_id", home_team),
        ):
            if evidence.get(field) != expected:
                raise LiveInputError(
                    f"short-window baseball evidence {field} mismatch"
                )
        cycles = {}
        for side, team_id in (("away", away_team), ("home", home_team)):
            team = _optional_mapping(evidence.get(side))
            cycle = team.get("batting_cycle")
            if isinstance(cycle, Mapping):
                cycles[team_id] = {**dict(cycle), "team_id": team_id}
        try:
            game_routes = short_window_signals_by_game(
                (
                    (
                        game_id,
                        {
                            "game_id": game_id,
                            "away_team_id": away_team,
                            "home_team_id": home_team,
                        },
                    ),
                ),
                cycles,
                minimum_plate_appearances=(
                    config.live.cycle_minimum_plate_appearances
                ),
            )
        except (TypeError, ValueError) as error:
            raise LiveInputError(
                f"invalid short-window evidence for game {game_id}: {error}"
            ) from error
        if game_id in game_routes:
            routes[game_id] = game_routes[game_id]
    return routes


def _source_game_index(payload, label):
    games = payload.get("games") if isinstance(payload, Mapping) else None
    if not isinstance(games, Sequence) or isinstance(
        games, (str, bytes, bytearray)
    ):
        raise LiveInputError(f"short-window {label} games are invalid")
    indexed = {}
    for game in games:
        if not isinstance(game, Mapping):
            raise LiveInputError(f"short-window {label} game is invalid")
        game_id = game.get("game_id")
        if type(game_id) is not str or not game_id or game_id in indexed:
            raise LiveInputError(f"short-window {label} game ID is invalid")
        indexed[game_id] = dict(game)
    return indexed


def _source_game_payload(payload, game_id, label):
    games = payload.get("games") if isinstance(payload, Mapping) else None
    if games is None:
        if not isinstance(payload, Mapping):
            raise LiveInputError(f"short-window {label} is invalid")
        return dict(payload)
    indexed = _source_game_index(payload, label)
    if game_id not in indexed:
        raise LiveInputError(
            f"short-window {label} does not contain game {game_id}"
        )
    return indexed[game_id]


def _sha256_bytes(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _matchup_section(games):
    lines = [
        "",
        "## 구종·구속 대응",
        "",
        "| 경기 | 상대 선발(투구 손·주요 구종) | 전체 구종/구속 AVG | "
        "1-6번 구종/구속 AVG | 대응 좋은 타자 | 데이터 품질 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    if not games:
        lines.append("| 경기 없음 | - | - | - | - | - |")
        return lines
    for game in games:
        response = _optional_mapping(game.get("response_detail"))
        lines.append(
            "| "
            + " | ".join(
                _cell(value)
                for value in (
                    _matchup(game),
                    _opponent_starters(game, response),
                    _response_pair(response, "full_lineup"),
                    _response_pair(response, "top_six"),
                    _good_hitters(response),
                    _quality(game),
                )
            )
            + " |"
        )
    return lines


def _review_section(games):
    lines = ["", "## 경기별 리뷰", ""]
    if not games:
        return [*lines, "- 분석할 경기가 없습니다."]
    for game in games:
        game_id = _text(game.get("game_id"), "확인되지 않은 경기")
        if game.get("status") != "projected":
            lines.append(
                f"- **{_inline(game_id)}**: 분석 차단 - "
                f"{_inline(_blocked_reason(game))}"
            )
            continue
        projection = _optional_mapping(game.get("baseball_projection"))
        full = _optional_mapping(projection.get("full_game"))
        away = _inline(_text(full.get("away_team"), "원정"))
        home = _inline(_text(full.get("home_team"), "홈"))
        away_mean = _nested_number(full, "away", "mean")
        home_mean = _nested_number(full, "home", "mean")
        score = (
            f"{away} {_decimal(away_mean, 1)}점, "
            f"{home} {_decimal(home_mean, 1)}점"
        )
        lines.append(
            f"- **{_inline(game_id)}**: 예상 득점 {score}. "
            f"시장 상태는 {_inline(_text(game.get('market_status'), '미확보'))}입니다."
        )
    return lines


def _comparison_section(games):
    lines = ["", "## V1·V2 비교", ""]
    if not games:
        return [*lines, "- 비교할 경기가 없습니다."]
    lines.extend(
        (
            "| 경기 | 상태 | 운영 권한 | V2 역할 | 운영 대체 여부 | 사유 |",
            "| --- | --- | --- | --- | --- | --- |",
        )
    )
    for game in games:
        game_id = _text(game.get("game_id"), "확인되지 않은 경기")
        status = _text(game.get("status"), "unknown")
        if status != "projected":
            lines.append(
                f"| {_cell(game_id)} | blocked | 분석 안 함 | 분석 안 함 | "
                f"해당 없음 | {_cell(_blocked_reason(game))} |"
            )
            continue
        comparison = _optional_mapping(game.get("comparison"))
        authority = _optional_mapping(comparison.get("authority"))
        production = _text(authority.get("production"), "미확보")
        diagnostic = _text(authority.get("diagnostic"), "V2")
        replaces = "예" if authority.get("v2_replaces_v1") is True else "아니오"
        lines.append(
            f"| {_cell(game_id)} | projected | {_cell(production)} | "
            f"{_cell(diagnostic)} | {replaces} | - |"
        )
    if any(
        game.get("status") == "projected"
        and _optional_mapping(
            _optional_mapping(game.get("comparison")).get("authority")
        ).get("production")
        == "V1"
        for game in games
    ):
        lines.append("")
        lines.append("최종 운영 권한은 V1이며 V2는 진단용으로만 표시합니다.")
    return lines


def _product_section(games):
    lines = [
        "",
        "## 상품별 독립 분석",
        "",
        "| 상품 | V1 운영 판단 | V2 표시 선택지 | V2 선택지 적중확률 | "
        "일치 여부 | 제한 사유 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    raw_rows = []
    row_count = 0
    for game in games:
        game_id = _text(game.get("game_id"), "확인되지 않은 경기")
        if game.get("status") != "projected":
            lines.append(
                f"| {_cell(game_id + ' · 분석 차단')} | 분석 안 함 | 분석 안 함 | "
                f"- | 비교 불가 | {_cell(_blocked_reason(game))} |"
            )
            row_count += 1
            continue
        comparison = _optional_mapping(game.get("comparison"))
        products = _optional_mapping(comparison.get("products"))
        agreements = _optional_mapping(comparison.get("agreements"))
        v1_by_product = {
            _text(row.get("product"), ""): _text(row.get("selection"), "미제시")
            for row in _mapping_rows(comparison.get("v1_final_priority"))
        }
        for product_id in _ordered_products(products):
            product = _optional_mapping(products.get(product_id))
            available = product.get("available") is True
            selection = _text(product.get("selection"), "이용 불가" if not available else "미제시")
            probability = _probability(product.get("selection_probability"))
            limitations = (
                _diagnostic_limitations(product.get("limitations")) or "없음"
            )
            agreement = _AGREEMENT_LABELS.get(
                _text(agreements.get(product_id), "unavailable"), "비교 불가"
            )
            label = f"{game_id} · {_PRODUCT_LABELS.get(product_id, product_id)}"
            lines.append(
                "| "
                + " | ".join(
                    _cell(value)
                    for value in (
                        label,
                        v1_by_product.get(product_id, "미제시"),
                        selection,
                        probability,
                        agreement,
                        limitations,
                    )
                )
                + " |"
            )
            row_count += 1
            raw = _optional_mapping(product.get("raw_probabilities"))
            if raw:
                raw_rows.append(
                    f"- {_inline(game_id)} · "
                    f"{_inline(_PRODUCT_LABELS.get(product_id, product_id))} 보조 원시 확률: "
                    + _raw_probabilities(raw)
                )
    if row_count == 0:
        lines.append("| 상품 없음 | 미제시 | 이용 불가 | - | 비교 불가 | 시장 기준선 미확보 |")
    if raw_rows:
        lines.extend(("", "### 보조 원시 확률", "", *raw_rows))
    return lines


def _v1_priority_section(games, *, game_report):
    lines = ["", "## 최종 V1 우선순위", ""]
    if not game_report:
        lines.extend(("### V1 경기별 우선순위", ""))
    lines.extend(("| 순위 | 경기 | 상품 | 선택 |", "| --- | --- | --- | --- |"))
    count = 0
    for game in games:
        if game.get("status") != "projected":
            continue
        game_id = _text(game.get("game_id"), "확인되지 않은 경기")
        comparison = _optional_mapping(game.get("comparison"))
        for rank, row in enumerate(
            _mapping_rows(comparison.get("v1_final_priority")), 1
        ):
            product = _text(row.get("product"), "unknown")
            lines.append(
                f"| {rank} | {_cell(game_id)} | "
                f"{_cell(_PRODUCT_LABELS.get(product, product))} | "
                f"{_cell(_text(row.get('selection'), '미제시'))} |"
            )
            count += 1
    if count == 0:
        reason = "분석 차단" if games and all(
            game.get("status") != "projected" for game in games
        ) else "V1 판단 미확보"
        lines.append(f"| - | - | - | {reason} |")
    return lines


def _v2_priority_section(games, *, game_report):
    lines = ["", "## V2 진단 우선순위", ""]
    if not game_report:
        lines.extend(("### V2 확률순 진단 우선순위", ""))
    lines.extend(
        (
            "| 순위 | 경기 | 상품 | 표시 선택지 | 선택지 적중확률 |",
            "| --- | --- | --- | --- | --- |",
        )
    )
    rows = []
    for game in games:
        if game.get("status") != "projected":
            continue
        game_id = _text(game.get("game_id"), "확인되지 않은 경기")
        comparison = _optional_mapping(game.get("comparison"))
        for ordinal, row in enumerate(
            _mapping_rows(comparison.get("v2_diagnostic_priority"))
        ):
            probability = _validated_probability(
                row.get("selection_probability")
            )
            if probability is None:
                continue
            rows.append((probability, game_id, ordinal, row))
    rows.sort(key=lambda value: (-value[0], value[1], value[2]))
    for rank, (probability, game_id, _ordinal, row) in enumerate(rows, 1):
        product = _text(row.get("product"), "unknown")
        lines.append(
            f"| {rank} | {_cell(game_id)} | "
            f"{_cell(_PRODUCT_LABELS.get(product, product))} | "
            f"{_cell(_text(row.get('selection'), '미제시'))} | "
            f"{_probability(probability)} |"
        )
    if not rows:
        selection = "분석 차단" if games and all(
            game.get("status") != "projected" for game in games
        ) else "진단 선택지 없음"
        lines.append(f"| - | - | - | {selection} | - |")
    return lines


def _slate_games(
    slate,
    *,
    expected_calibration_lineage=None,
    calibration_max_age_days=None,
):
    return tuple(
        game
        for _key, game in _slate_game_items(
            slate,
            expected_calibration_lineage=expected_calibration_lineage,
            calibration_max_age_days=calibration_max_age_days,
        )
    )


def _validated_slate_date(slate, games):
    value = slate.get("game_date")
    if not isinstance(value, str) or len(value) != 10:
        raise LiveInputError("live slate game_date must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise LiveInputError("live slate game_date must be an ISO date") from error
    if parsed.isoformat() != value:
        raise LiveInputError("live slate game_date must be an ISO date")
    for game_key, game in games:
        artifact_date = game.get("game_date")
        if artifact_date is not None and artifact_date != value:
            raise LiveInputError(
                f"game {game_key} date does not match live slate game_date"
            )
    return value


def _slate_game_items(
    slate,
    *,
    expected_calibration_lineage=None,
    calibration_max_age_days=None,
):
    raw_games = _mapping(slate.get("games"), "slate games")
    _verify_slate_binding(slate, raw_games)
    games = []
    artifact_root = slate.get("artifact_root")
    root_path = None
    root_fd = -1
    if artifact_root is not None:
        if not isinstance(artifact_root, str) or not artifact_root:
            raise LiveInputError("live slate artifact_root must be a path")
        root_path = Path(artifact_root)
        if not root_path.is_absolute():
            raise LiveInputError("live slate artifact_root must be absolute")
        try:
            root_fd = _open_directory(root_path, "artifact root")
        except (OSError, FileExistsError) as error:
            raise LiveInputError("live slate artifact_root is not trusted") from error
    try:
        for game_key in sorted(raw_games):
            if not isinstance(game_key, str):
                raise ValueError("slate game keys must be strings")
            row = _mapping(raw_games[game_key], f"slate games.{game_key}")
            game = _resolve_game_artifact(
                row,
                game_key=game_key,
                game_date=slate.get("game_date"),
                artifact_root=root_path,
                root_fd=root_fd,
                expected_calibration_lineage=expected_calibration_lineage,
                calibration_max_age_days=calibration_max_age_days,
            )
            if not game.get("game_id"):
                game = {**game, "game_id": game_key}
            games.append((game_key, game))
    finally:
        if root_fd >= 0:
            os.close(root_fd)
    resolved_games = tuple(games)
    _validate_slate_counts(slate, resolved_games)
    _validate_slate_report_probabilities(resolved_games)
    return resolved_games


def _validate_slate_counts(slate, games):
    counts = _optional_mapping(slate.get("counts"))
    declared = {
        name: _validated_count(counts.get(name, 0), name)
        for name in ("projected", "blocked", "market_partial")
    }
    actual = {"projected": 0, "blocked": 0, "market_partial": 0}
    for game_key, game in games:
        status = game.get("status")
        if status not in {"projected", "blocked"}:
            raise LiveInputError(
                f"game {game_key} has invalid report status"
            )
        actual[status] += 1
        if (
            status == "projected"
            and game.get("market_status") != "available"
        ):
            actual["market_partial"] += 1
    if declared != actual:
        raise LiveInputError(
            "live slate counts do not match resolved game statuses"
        )


def _validate_slate_report_probabilities(games):
    for _game_key, game in games:
        if game.get("status") != "projected":
            continue
        comparison = _optional_mapping(game.get("comparison"))
        products = _optional_mapping(comparison.get("products"))
        for product in products.values():
            product = _optional_mapping(product)
            _validated_probability(product.get("selection_probability"))
            for probability in _optional_mapping(
                product.get("raw_probabilities")
            ).values():
                _validated_probability(probability)
        for priority in _mapping_rows(
            comparison.get("v2_diagnostic_priority")
        ):
            _validated_probability(priority.get("selection_probability"))


def _verify_slate_binding(slate, raw_games):
    claimed = slate.get("slate_hash")
    has_bound_artifact = any(
        isinstance(row, Mapping) and bool(row.get("artifact_path"))
        for row in raw_games.values()
    )
    if claimed is None:
        if has_bound_artifact:
            raise LiveInputError("bound artifacts require a slate hash")
        return
    if not isinstance(claimed, str) or re.fullmatch(
        r"sha256:[0-9a-f]{64}", claimed
    ) is None:
        raise LiveInputError("live slate hash binding is invalid")
    payload = dict(slate)
    payload.pop("slate_hash", None)
    payload.pop("slate_path", None)
    try:
        encoded = (
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as error:
        raise LiveInputError("live slate hash input is not canonical JSON") from error
    actual = "sha256:" + hashlib.sha256(encoded).hexdigest()
    if actual != claimed:
        raise LiveInputError("live slate hash does not match its contents")


def _resolve_game_artifact(
    row,
    *,
    game_key=None,
    game_date=None,
    artifact_root=None,
    root_fd=-1,
    expected_calibration_lineage=None,
    calibration_max_age_days=None,
):
    if row.get("schema_version") in {"v2-live-game.v1", "v2-live-game.v2"}:
        try:
            normalized = normalize_live_game_artifact(
                row,
                expected_lineage=expected_calibration_lineage,
                max_age_days=calibration_max_age_days,
            )
        except ValueError as error:
            raise LiveInputError(str(error)) from error
        normalized.pop("source_schema_version", None)
        return normalized
    embedded = row.get("artifact")
    if isinstance(embedded, Mapping):
        payload = dict(embedded)
        if payload.get("schema_version") in {
            "v2-live-game.v1",
            "v2-live-game.v2",
        }:
            try:
                payload = normalize_live_game_artifact(
                    payload,
                    expected_lineage=expected_calibration_lineage,
                    max_age_days=calibration_max_age_days,
                )
            except ValueError as error:
                raise LiveInputError(str(error)) from error
            payload.pop("source_schema_version", None)
        return payload
    path = row.get("artifact_path")
    if path:
        if artifact_root is None or root_fd < 0:
            raise LiveInputError("bound game artifact requires artifact_root")
        payload = _load_bound_game_artifact(
            row,
            game_key=game_key,
            game_date=game_date,
            artifact_root=artifact_root,
            root_fd=root_fd,
            expected_calibration_lineage=expected_calibration_lineage,
            calibration_max_age_days=calibration_max_age_days,
        )
        overlay = {
            key: row[key]
            for key in _BOUND_ROW_OVERLAY_FIELDS
            if key in row
        }
        return {**payload, **overlay}
    return dict(row)


def _load_bound_game_artifact(
    row,
    *,
    game_key,
    game_date,
    artifact_root,
    root_fd,
    expected_calibration_lineage=None,
    calibration_max_age_days=None,
):
    try:
        _safe_component(game_key, "game result key")
        _safe_component(game_date, "game date")
        game_id = row.get("game_id")
        _safe_component(game_id, "game id")
    except ValueError as error:
        raise LiveInputError("game artifact identity is not safe") from error
    if game_id != game_key:
        raise LiveInputError("game artifact row key and game_id do not match")
    schema = row.get("artifact_schema_version")
    artifact_hash = row.get("artifact_hash")
    if schema not in {"v2-live-game.v1", "v2-live-game.v2"}:
        raise LiveInputError("game artifact schema binding is invalid")
    if not isinstance(artifact_hash, str) or re.fullmatch(
        r"sha256:[0-9a-f]{64}", artifact_hash
    ) is None:
        raise LiveInputError("game artifact hash binding is invalid")
    expected = artifact_root / game_date / f"{game_id}.json"
    try:
        supplied = Path(row.get("artifact_path"))
    except TypeError as error:
        raise LiveInputError("game artifact path is invalid") from error
    if not supplied.is_absolute() or supplied != expected:
        raise LiveInputError("game artifact path escapes artifact_root")

    date_fd = file_fd = -1
    try:
        _verify_directory(artifact_root, root_fd, "artifact root")
        date_fd = _open_existing_child_directory(root_fd, game_date)
        _verify_child_directory(root_fd, game_date, date_fd)
        file_fd = os.open(
            f"{game_id}.json",
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=date_fd,
        )
        before = os.fstat(file_fd)
        if not stat.S_ISREG(before.st_mode):
            raise LiveInputError("game artifact must be a regular file")
        encoded = _read_fd(file_fd)
        after = os.fstat(file_fd)
        named = os.stat(
            f"{game_id}.json", dir_fd=date_fd, follow_symlinks=False
        )
        identity = (before.st_dev, before.st_ino)
        if (
            identity != (after.st_dev, after.st_ino)
            or identity != (named.st_dev, named.st_ino)
            or before.st_size != after.st_size
            or not stat.S_ISREG(named.st_mode)
        ):
            raise LiveInputError("game artifact was replaced while reading")
        _verify_child_directory(root_fd, game_date, date_fd)
        _verify_directory(artifact_root, root_fd, "artifact root")
    except LiveInputError:
        raise
    except (OSError, FileExistsError) as error:
        raise LiveInputError("cannot read bound game artifact safely") from error
    finally:
        _close_owned_fds(file_fd, date_fd)

    if "sha256:" + hashlib.sha256(encoded).hexdigest() != artifact_hash:
        raise LiveInputError("game artifact hash does not match slate binding")
    try:
        payload = json.loads(
            encoded,
            object_pairs_hook=_strict_json_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, LiveInputError) as error:
        raise LiveInputError("bound game artifact is invalid JSON") from error
    if not isinstance(payload, Mapping):
        raise LiveInputError("bound game artifact must be an object")
    artifact = payload
    if artifact.get("schema_version") != schema:
        raise LiveInputError("game artifact schema does not match slate binding")
    if artifact.get("game_id") != game_id:
        raise LiveInputError("game artifact identity does not match slate binding")
    if artifact.get("game_date") != game_date:
        raise LiveInputError("game artifact date does not match slate binding")
    if artifact.get("status") != row.get("status"):
        raise LiveInputError("game artifact status does not match slate binding")
    try:
        normalized = normalize_live_game_artifact(
            artifact,
            expected_lineage=expected_calibration_lineage,
            max_age_days=calibration_max_age_days,
        )
    except ValueError as error:
        raise LiveInputError(str(error)) from error
    normalized.pop("source_schema_version", None)
    return normalized


def _strict_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LiveInputError(f"duplicate game artifact JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise LiveInputError(f"non-finite game artifact JSON number: {value}")


def _read_fd(file_descriptor):
    chunks = []
    while True:
        chunk = os.read(file_descriptor, 1024 * 1024)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _blocked_reason(game):
    error = _optional_mapping(game.get("error"))
    shadow = _optional_mapping(game.get("shadow"))
    error_type = _text(error.get("type"), "UnknownError")
    message = _text(error.get("message"), "입력 검증 실패")
    reason = _text(shadow.get("reason"), "game_blocked")
    return f"status=blocked; {error_type}: {message}; reason={reason}"


def _matchup(game):
    projection = _optional_mapping(game.get("baseball_projection"))
    full = _optional_mapping(projection.get("full_game"))
    away = _text(full.get("away_team"), "원정")
    home = _text(full.get("home_team"), "홈")
    return f"{away} @ {home}"


def _opponent_starters(game, response):
    projection = _optional_mapping(game.get("baseball_projection"))
    sources = _optional_mapping(projection.get("starter_sources"))
    values = []
    for batting_side, opponent_side, label in (
        ("away", "home", "원정 타선"),
        ("home", "away", "홈 타선"),
    ):
        detail = _optional_mapping(
            _optional_mapping(response.get(batting_side)).get("opponent_starter")
        )
        source = _optional_mapping(sources.get(opponent_side))
        name = _text(detail.get("name"), _text(source.get("starter_id"), "미확보"))
        throws = _handedness(detail)
        pitches = _main_pitches(detail)
        values.append(f"{label}: {name} ({throws} · {pitches})")
    return " / ".join(values)


def _handedness(detail):
    value = detail.get("handedness", detail.get("throws"))
    if not isinstance(value, str):
        return "투구 손 미확보"
    return {
        "r": "우",
        "right": "우",
        "우": "우",
        "l": "좌",
        "left": "좌",
        "좌": "좌",
    }.get(value.strip().casefold(), "투구 손 미확보")


def _main_pitches(detail):
    raw = detail.get("main_pitches", detail.get("primary_pitches"))
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return "주요 구종 미확보"
    values = []
    for row in raw:
        if isinstance(row, Mapping):
            pitch_type = _text(row.get("pitch_type"), "")
            usage = _finite(row.get("usage"))
            if pitch_type:
                values.append(
                    pitch_type if usage is None else f"{pitch_type} {usage * 100:.1f}%"
                )
        elif isinstance(row, str) and row.strip():
            values.append(row.strip())
    return ", ".join(values) or "주요 구종 미확보"


def _response_pair(response, key):
    values = []
    for side, label in (("away", "원정"), ("home", "홈")):
        summary = _optional_mapping(
            _optional_mapping(
                _optional_mapping(response.get(side)).get("pitch_velocity")
            ).get(key)
        )
        values.append(
            f"{label} {_avg_pair(summary.get('pitch_avg'), summary.get('velocity_avg'))}"
        )
    return " / ".join(values)


def _good_hitters(response):
    values = []
    for side, label in (("away", "원정"), ("home", "홈")):
        side_detail = _optional_mapping(response.get(side))
        names = {
            _text(row.get("player_id"), ""): _text(row.get("name"), "이름 미확보")
            for row in _mapping_rows(side_detail.get("lineup"))
        }
        velocity = _optional_mapping(side_detail.get("pitch_velocity"))
        hitters = _mapping_rows(velocity.get("good_hitters"))[:3]
        rendered = [
            f"{names.get(_text(row.get('player_id'), ''), _text(row.get('player_id'), '타자'))} "
            f"({_avg_pair(row.get('pitch_avg'), row.get('velocity_avg'))})"
            for row in hitters
        ]
        values.append(f"{label}: " + (", ".join(rendered) if rendered else "미확보"))
    return " / ".join(values)


def _quality(game):
    flags = _text_list(_optional_mapping(game.get("quality")).get("flags"))
    if game.get("status") == "blocked":
        error = _optional_mapping(game.get("error"))
        return "차단: " + _text(error.get("message"), "입력 검증 실패")
    return flags or "특이사항 없음"


def _ordered_products(products):
    present = set(products)
    return tuple(name for name in _PRODUCT_ORDER if name in present) + tuple(
        sorted(present.difference(_PRODUCT_ORDER))
    )


def _raw_probabilities(raw):
    labels = {
        "home": "홈",
        "away": "원정",
        "tie": "무승부",
        "over": "오버",
        "under": "언더",
        "push": "적특",
        "cover": "핸디 승",
        "fail": "핸디 패",
    }
    ordered = ("home", "away", "tie", "over", "under", "push", "cover", "fail")
    if any(type(key) is not str or not key.strip() for key in raw):
        raise ValueError("raw probability keys must be non-empty strings")
    values = []
    for key in (*ordered, *sorted(set(raw).difference(ordered))):
        if key not in raw:
            continue
        probability = _validated_probability(raw[key])
        if probability is not None:
            values.append(
                f"{_inline(labels.get(key, key))} "
                f"{_inline(_probability(probability))}"
            )
    return ", ".join(values) or "미확보"


def _validated_count(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"slate count {label} must be a non-negative integer")
    return value


def _mapping(value, label):
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping")
    return value


def _optional_mapping(value):
    return value if isinstance(value, Mapping) else {}


def _mapping_rows(value):
    if not isinstance(value, Sequence) or isinstance(
        value, (str, bytes, bytearray)
    ):
        return []
    return [row for row in value if isinstance(row, Mapping)]


def _nested_number(value, key, nested_key):
    return _optional_mapping(value.get(key)).get(nested_key)


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _decimal(value, digits):
    number = _finite(value)
    return "미확보" if number is None else f"{number:.{digits}f}"


def _probability(value):
    number = _validated_probability(value)
    return "-" if number is None else f"{number * 100:.1f}%"


def _validated_probability(value):
    if value is None:
        return None
    number = _finite(value)
    if number is None or not 0.0 <= number <= 1.0:
        raise LiveInputError(
            "report probability must be finite and between 0 and 1"
        )
    return number


def _avg_pair(pitch, velocity):
    return f"{_avg(pitch)}/{_avg(velocity)}"


def _avg(value):
    number = _finite(value)
    if number is None:
        return "미확보"
    rendered = f"{number:.3f}"
    return rendered[1:] if rendered.startswith("0.") else rendered


def _text(value, default):
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


def _text_list(value):
    if not isinstance(value, Sequence) or isinstance(
        value, (str, bytes, bytearray)
    ):
        return ""
    return ", ".join(item.strip() for item in value if isinstance(item, str) and item.strip())


def _diagnostic_limitations(value):
    if not isinstance(value, Sequence) or isinstance(
        value, (str, bytes, bytearray)
    ):
        return ""
    labels = (
        _diagnostic_limitation_label(item.strip())
        for item in value
        if isinstance(item, str) and item.strip()
    )
    return ", ".join(dict.fromkeys(labels))


def _diagnostic_limitation_label(reason):
    if reason == FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON:
        return shadow_guardrail_reason_label(reason)
    return shadow_guardrail_reason_label(reason) or reason


def _cell(value):
    return _escape_gfm_text(value, table_cell=True)


def _inline(value):
    return _escape_gfm_text(value, table_cell=False)


def _escape_gfm_text(value, *, table_cell):
    normalized = str(value).replace("\r", " ").replace("\n", " ").strip()
    link_parentheses = _gfm_link_parentheses(normalized)
    rendered = []
    for index, character in enumerate(normalized):
        if character == "\\":
            rendered.append("\\\\")
        elif character == "|" and table_cell:
            rendered.append("\\|")
        elif character == ":" and _is_url_scheme_colon(normalized, index):
            rendered.append("&#58;")
        elif character == "." and _is_www_autolink_dot(normalized, index):
            rendered.append("&#46;")
        elif character == "@":
            rendered.append("&#64;")
        elif character in "()" and index in link_parentheses:
            rendered.append("&#40;" if character == "(" else "&#41;")
        elif character in _GFM_TEXT_ENTITIES and _is_active_gfm_meta(
            normalized, index, table_cell=table_cell
        ):
            rendered.append(_GFM_TEXT_ENTITIES[character])
        else:
            rendered.append(html.escape(character, quote=True))
    return "".join(rendered)


def _is_active_gfm_meta(value, index, *, table_cell):
    if table_cell:
        return True
    character = value[index]
    previous = value[index - 1] if index > 0 else ""
    following = value[index + 1] if index + 1 < len(value) else ""
    if character == "_":
        return not (previous.isalnum() and following.isalnum())
    if character in {"-", "+"}:
        return (
            (not previous or previous.isspace())
            and (not following or following.isspace())
        )
    return True


def _gfm_link_parentheses(value):
    indexes = set()
    depth = 0
    for index, character in enumerate(value):
        if character == "(" and (depth > 0 or value[index - 1 : index] == "]"):
            depth += 1
            indexes.add(index)
        elif character == ")" and depth > 0:
            indexes.add(index)
            depth -= 1
    return indexes


def _is_url_scheme_colon(value, index):
    if value[index + 1 : index + 3] != "//":
        return False
    prefix = value[max(0, index - 5) : index].casefold()
    return prefix.endswith("http") or prefix.endswith("https")


def _is_www_autolink_dot(value, index):
    if value[max(0, index - 3) : index].casefold() != "www":
        return False
    return index == 3 or not value[index - 4].isalnum()


def _safe_component(value, label):
    if not isinstance(value, str) or _SAFE_COMPONENT.fullmatch(value) is None:
        raise ValueError(f"{label} is not a safe path component")


def _close_owned_fds(*descriptors):
    errors = []
    for descriptor in descriptors:
        if descriptor < 0:
            continue
        try:
            os.close(descriptor)
        except Exception as error:
            errors.append(error)
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise ExceptionGroup("file descriptor cleanup failures", errors)


def _open_directory(path, label):
    try:
        lexical = os.lstat(path)
        if stat.S_ISLNK(lexical.st_mode) or not stat.S_ISDIR(lexical.st_mode):
            raise FileExistsError(f"{label} must be a real directory")
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (
                lexical.st_dev,
                lexical.st_ino,
            ):
                raise OSError(f"{label} was replaced while opening")
        except BaseException:
            _close_owned_fds(descriptor)
            raise
        return descriptor
    except FileExistsError:
        raise
    except OSError as error:
        raise OSError(f"cannot open {label}") from error


def _open_child_directory(root_fd, name):
    try:
        os.mkdir(name, mode=0o755, dir_fd=root_fd)
    except FileExistsError:
        lexical = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if stat.S_ISLNK(lexical.st_mode) or not stat.S_ISDIR(lexical.st_mode):
            raise FileExistsError("report date path must be a real directory")
    try:
        return os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_fd,
        )
    except OSError as error:
        raise FileExistsError("report date directory cannot be opened safely") from error


def _open_existing_child_directory(root_fd, name):
    try:
        lexical = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if stat.S_ISLNK(lexical.st_mode) or not stat.S_ISDIR(lexical.st_mode):
            raise LiveInputError("artifact date path must be a real directory")
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_fd,
        )
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (
                lexical.st_dev,
                lexical.st_ino,
            ):
                raise LiveInputError("artifact date directory was replaced")
        except BaseException:
            _close_owned_fds(descriptor)
            raise
        return descriptor
    except LiveInputError:
        raise
    except OSError as error:
        raise LiveInputError("artifact date directory cannot be opened safely") from error


def _verify_directory(path, descriptor, label):
    opened = os.fstat(descriptor)
    lexical = os.lstat(path)
    if (
        stat.S_ISLNK(lexical.st_mode)
        or not stat.S_ISDIR(lexical.st_mode)
        or (opened.st_dev, opened.st_ino) != (lexical.st_dev, lexical.st_ino)
    ):
        raise OSError(f"{label} was replaced")


def _verify_child_directory(root_fd, name, descriptor):
    opened = os.fstat(descriptor)
    lexical = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    if (
        stat.S_ISLNK(lexical.st_mode)
        or not stat.S_ISDIR(lexical.st_mode)
        or (opened.st_dev, opened.st_ino) != (lexical.st_dev, lexical.st_ino)
    ):
        raise OSError("report date directory was replaced")


def _write_immutable_text_at(directory_fd, filename, text):
    encoded = text.encode("utf-8")
    temporary_fd = -1
    temporary_name = None
    temporary_identity = None
    final_identity = None
    try:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
        )
        for _attempt in range(32):
            temporary_name = f".{filename}.{secrets.token_hex(16)}.tmp"
            try:
                temporary_fd = os.open(
                    temporary_name,
                    flags,
                    0o600,
                    dir_fd=directory_fd,
                )
                break
            except FileExistsError:
                continue
        if temporary_fd < 0:
            raise FileExistsError("cannot allocate private report temp file")
        temporary = os.fstat(temporary_fd)
        temporary_identity = (temporary.st_dev, temporary.st_ino)
        view = memoryview(encoded)
        while view:
            written = os.write(temporary_fd, view)
            if written <= 0:
                raise OSError("short immutable report write")
            view = view[written:]
        os.fchmod(temporary_fd, 0o644)
        os.fsync(temporary_fd)
        named_temp = os.stat(
            temporary_name, dir_fd=directory_fd, follow_symlinks=False
        )
        if (
            not stat.S_ISREG(named_temp.st_mode)
            or (named_temp.st_dev, named_temp.st_ino) != temporary_identity
        ):
            raise OSError("immutable report temp file was replaced")
        try:
            os.link(
                temporary_name,
                filename,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            final_identity = _verify_existing_report(
                directory_fd, filename, encoded
            )
        else:
            final_identity = _verify_published_report(
                directory_fd,
                filename,
                encoded,
                expected_identity=temporary_identity,
            )
            os.fsync(directory_fd)
            _verify_published_report(
                directory_fd,
                filename,
                encoded,
                expected_identity=final_identity,
            )
    finally:
        cleanup_errors = []
        if temporary_fd >= 0:
            try:
                os.close(temporary_fd)
            except Exception as error:
                cleanup_errors.append(error)
        retained_owned_temp = False
        if temporary_name is not None and temporary_identity is not None:
            try:
                retained = os.stat(
                    temporary_name,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
                retained_owned_temp = (
                    retained.st_dev,
                    retained.st_ino,
                ) == temporary_identity
            except FileNotFoundError:
                pass
            except Exception as error:
                cleanup_errors.append(error)
        if retained_owned_temp:
            try:
                os.unlink(temporary_name, dir_fd=directory_fd)
                os.fsync(directory_fd)
            except FileNotFoundError:
                pass
            except Exception as error:
                cleanup_errors.append(error)
        if cleanup_errors:
            if len(cleanup_errors) == 1:
                raise cleanup_errors[0]
            raise ExceptionGroup(
                "immutable report cleanup failures", cleanup_errors
            )
    _verify_published_report(
        directory_fd,
        filename,
        encoded,
        expected_identity=final_identity,
    )


def _verify_existing_report(directory_fd, filename, encoded):
    try:
        return _verify_published_report(directory_fd, filename, encoded)
    except OSError as error:
        raise FileExistsError(
            f"immutable report cannot be verified: {filename}"
        ) from error


def _verify_published_report(
    directory_fd, filename, encoded, *, expected_identity=None
):
    descriptor = -1
    try:
        descriptor = os.open(
            filename,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
        opened_before = os.fstat(descriptor)
        existing = _read_fd(descriptor)
        opened_after = os.fstat(descriptor)
        named = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    identity = (opened_before.st_dev, opened_before.st_ino)
    if (
        not stat.S_ISREG(opened_before.st_mode)
        or identity != (opened_after.st_dev, opened_after.st_ino)
        or identity != (named.st_dev, named.st_ino)
        or (expected_identity is not None and identity != expected_identity)
        or existing != encoded
    ):
        raise FileExistsError(f"immutable report already exists: {filename}")
    return identity


__all__ = [
    "PinnedReportRoot",
    "render_live_game_report",
    "render_live_slate_report",
    "write_live_reports",
]
