"""Deterministic Korean report rendering for confirmed-lineup publications."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
import math
from pathlib import Path
import re
from typing import Any

from analysis_tools.model_v2.comparison import ComparisonError, compare_v1_v2
from analysis_tools.model_v2.guardrail_labels import (
    FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
    RUN_CONVERSION_SUPPORT_ARTIFACT_UNAVAILABLE_REASON,
    STARTER_SURVIVAL_UNCERTAINTY_REASON,
    WEAK_UNDER_LATE_BULLPEN_TAIL_REASON,
    shadow_guardrail_reason_label,
)
from analysis_tools.model_v2.market import (
    MarketThresholdError,
    normalize_thresholds,
    translate_thresholds,
    validated_integrated_market_evaluation,
)
from analysis_tools.model_v2.sources import canonical_json_hash
from analysis_tools.model_v2.report import (
    normalize_short_window_signal,
    short_window_signal_summary,
)
from analysis_tools.pregame_pipeline.prepared_cache import read_strict_json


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
_PRODUCT_ALIASES = {
    "full_game_side": "full_game_side",
    "moneyline": "full_game_side",
    "side": "full_game_side",
    "full_game_total": "full_game_total",
    "full_game_handicap": "full_game_handicap",
    "run_line": "full_game_handicap",
    "first_five": "first_five_side",
    "first_five_side": "first_five_side",
    "first_five_total": "first_five_total",
}
_SIDE_PRODUCTS = frozenset({"full_game_side", "first_five_side"})
_TIER_LABELS = {"core": "핵심", "bridge": "연결"}
_INTEGRATED_COMPARISON_PRODUCTS = {
    "side_handicap_family_conflict": frozenset(
        {"full_game_side", "full_game_handicap"}
    ),
}
_INTEGRATED_COMPARISON_BLOCK_FIELDS = frozenset({"product", "reason"})
_LEGACY_PRIORITY_GUARDRAIL_FIELDS = {
    "minimum_bullpen_confidence",
    "weak_under_edge_ceiling",
    "newcomer_max_outs",
    "newcomer_max_pitch_mix_opportunities",
}
_CURRENT_PRIORITY_GUARDRAIL_FIELDS = _LEGACY_PRIORITY_GUARDRAIL_FIELDS | {
    "starter_survival_minimum_edge",
    "starter_uncertainty_threshold",
    "full_game_bullpen_tail_advantage",
    "late_bullpen_tail_risk_threshold",
}
_SAFE_TEAM_ID = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9._:-]*[A-Za-z0-9])?"
)
_FILTERED_REASON_LABELS = {
    FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON: (
        shadow_guardrail_reason_label(
            FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON
        )
    ),
    "winning_side_conflict": "경기 단일 승리 방향과 충돌한 우선순위 제외",
    "side_handicap_family_conflict": "승패와 1.5 핸디캡 방향 충돌로 사이드 계열 우선순위 제외",
    "weak_under_low_bullpen_confidence": "낮은 불펜 신뢰도와 근소한 언더가 겹쳐 우선순위 제외",
    "newcomer_starter_sample_gate": "소표본 선발의 이닝·구종 표본이 모두 작아 우선순위 제외",
    RUN_CONVERSION_SUPPORT_ARTIFACT_UNAVAILABLE_REASON: (
        "득점 전환 교정 근거가 없어 우선순위 제외"
    ),
}
def render_confirmed_report(
    packet,
    v1_captures,
    game_ids_or_v2_result,
    v2_result=None,
    *,
    short_window_signals=None,
) -> str:
    """Render one confirmed slate using structured packet, V1, and V2 data only.

    Direct callers may pass ``(packet, captures, v2_result)``. Publisher hooks
    pass ``(packet, capture_root, game_ids, v2_result)``. Authenticated
    report-only signals are explicit so persisted pre-Task9 packets retain
    their original rendering when no signal route is supplied.
    """

    if v2_result is None:
        requested_game_ids = None
        v2_result = game_ids_or_v2_result
    else:
        requested_game_ids = tuple(game_ids_or_v2_result)
    packet = _mapping(packet, "analysis packet")
    games = _ordered_games(packet, requested_game_ids)
    game_ids = tuple(game_id for game_id, _game in games)
    captures = _load_v1_captures(v1_captures, game_ids)
    v2_games = _load_v2_games(v2_result, game_ids)
    priority_rows, filtered, validated_markets = _priority_rows(
        games, captures, v2_games
    )

    lines = [
        "# KBO 확정 라인업 정밀분석",
        "",
        f"- 경기일: {_cell(packet.get('game_date', '미확보'))}",
        "- 운영 판단은 V1, V2는 진단 확률입니다.",
    ]
    lines.extend(_product_section(games, captures, v2_games, packet))
    lines.extend(_response_section(games, packet))
    lines.extend(_cycle_section(games, packet))
    lines.extend(_short_window_section(games, short_window_signals))
    lines.extend(_bullpen_section(games, packet))
    lines.extend(_review_section(games, captures, v2_games))
    lines.extend(_priority_section(priority_rows))
    lines.extend(
        _limitations_section(
            games,
            captures,
            v2_games,
            packet,
            filtered,
            validated_markets,
        )
    )
    return "\n".join(lines).rstrip() + "\n"


def _product_section(games, captures, v2_games, packet):
    lines = [
        "",
        "## 상품별 통합표",
        "",
        "| 경기 | 상품 | V1 선택 | V1 점수 | V2 표시 선택지 | "
        "V2 확률 | V1·V2 |",
        "| --- | --- | --- | ---: | --- | ---: | --- |",
    ]
    for game_id, game in games:
        capture = captures[game_id]
        v1_products = _v1_products(capture, packet, game_id)
        valid_priorities, _filtered = _capture_priorities(capture)
        scores = {}
        for priority in valid_priorities:
            product = priority["product"]
            scores[product] = max(
                float(priority["score"]), scores.get(product, -1.0)
            )
        comparison = _mapping_or_empty(
            v2_games[game_id].get("comparison")
        )
        v2_products = _mapping_or_empty(comparison.get("products"))
        agreements = _mapping_or_empty(comparison.get("agreements"))
        for product in _PRODUCT_ORDER:
            v2_product = _mapping_or_empty(v2_products.get(product))
            probability = _display_probability(
                v2_product.get("selection_probability"),
                tie_excluded=product in _SIDE_PRODUCTS,
            )
            agreement = {
                "agree": "일치",
                "disagree": "불일치",
                "unavailable": "비교 불가",
            }.get(str(agreements.get(product)), "비교 불가")
            lines.append(
                "| "
                + " | ".join(
                    (
                        _cell(game_id),
                        _cell(_PRODUCT_LABELS[product]),
                        _cell(v1_products.get(product, "미제시")),
                        _score(scores.get(product)),
                        _cell(_available_selection(v2_product.get("selection"))),
                        probability,
                        agreement,
                    )
                )
                + " |"
            )
    return lines


def _response_section(games, packet):
    lines = [
        "",
        "## 구종·구속 대응",
        "",
        "| 경기·팀 | 상대 선발(손·주 구종·구속) | 전체 구종/구속 AVG | "
        "1-6번 구종/구속 AVG | 대응 좋은 타자 |",
        "| --- | --- | --- | --- | --- |",
    ]
    aggregates = _mapping_or_empty(packet.get("response_aggregates"))
    responses = _mapping_or_empty(packet.get("hitter_responses"))
    mixes = _mapping_or_empty(packet.get("starter_pitch_mixes"))
    for game_id, game in games:
        game_aggregates = _mapping_or_empty(aggregates.get(game_id))
        for side, opponent_side in (("away", "home"), ("home", "away")):
            team_id = str(game.get(f"{side}_team_id", "미확보"))
            starter = _mapping_or_empty(game.get(f"{opponent_side}_starter"))
            starter_text = _starter_text(starter, mixes)
            team_response = _mapping_or_empty(game_aggregates.get(side))
            full = _mapping_or_empty(team_response.get("all"))
            top = _mapping_or_empty(team_response.get("top_six"))
            hitters = _good_hitters(
                game_id=game_id,
                side=side,
                lineup=game.get(f"{side}_lineup"),
                responses=responses,
            )
            lines.append(
                "| "
                + " | ".join(
                    (
                        _cell(f"{game_id} · {team_id}"),
                        _cell(starter_text),
                        _avg_pair(full),
                        _avg_pair(top),
                        _cell(hitters),
                    )
                )
                + " |"
            )
    return lines


def _cycle_section(games, packet):
    lines = [
        "",
        "## 타격 사이클",
        "",
        "| 팀·범위 | 시즌 전체(출루/장타) | 30일 | 7일 | 3일 | "
        "현재 요약 | 흐름 | 기준 시각 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    cycles = _mapping_or_empty(packet.get("batting_cycles"))
    seen = set()
    for _game_id, game in games:
        for side in ("away", "home"):
            team_id = str(game.get(f"{side}_team_id", "미확보"))
            if team_id in seen:
                continue
            seen.add(team_id)
            cycle = _mapping_or_empty(cycles.get(team_id))
            scopes = _cycle_scopes(cycle)
            for scope_label, scope in scopes:
                season, month, week, three_day, current = _cycle_windows(
                    scope
                )
                lines.append(
                    "| "
                    + " | ".join(
                        (
                            _cell(f"{team_id} · {scope_label}"),
                            _cycle_pair(season),
                            _cycle_pair(month),
                            _cycle_pair(week),
                            _cycle_pair(three_day),
                            _cycle_pair(current),
                            _cell(
                                _cycle_trend(
                                    season,
                                    current,
                                )
                            ),
                            _cell(
                                cycle.get(
                                    "source_as_of",
                                    cycle.get("as_of", "미확보"),
                                )
                            ),
                        )
                    )
                    + " |"
                )
    return lines


def _short_window_section(games, signals):
    if signals is None:
        return []
    routes = _normalize_short_window_routes(games, signals)
    rows = [
        (game_id, signal)
        for game_id, _game in games
        for signal in routes.get(game_id, ())
    ]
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


def _normalize_short_window_routes(games, signals):
    if not isinstance(signals, Mapping):
        raise ValueError(
            "short_window_signals must be a game-id keyed mapping"
        )
    known_games = {game_id: game for game_id, game in games}
    route_keys = tuple(signals)
    if any(type(game_id) is not str or not game_id for game_id in route_keys):
        raise ValueError("short_window_signals game IDs must be strings")
    if len(route_keys) != len(set(route_keys)):
        raise ValueError("short_window_signals game IDs must be unique")
    unknown = sorted(set(route_keys).difference(known_games))
    if unknown:
        raise ValueError(
            f"short_window_signals contains unknown game: {unknown[0]}"
        )

    normalized = {}
    for game_id in route_keys:
        values = signals[game_id]
        if not isinstance(values, Sequence) or isinstance(
            values, (str, bytes, bytearray)
        ):
            raise ValueError(
                f"short_window_signals game {game_id} must be a sequence"
            )
        game = known_games[game_id]
        teams = {
            game.get("away_team_id"),
            game.get("home_team_id"),
        }
        if None in teams or len(teams) != 2:
            raise ValueError(f"short-window game {game_id} teams are invalid")
        rows = []
        seen_teams = set()
        for value in values:
            signal = normalize_short_window_signal(value)
            team_id = signal["team_id"]
            if team_id not in teams:
                raise ValueError(
                    "short_window_signal team does not belong to game "
                    f"{game_id}"
                )
            if team_id in seen_teams:
                raise ValueError(
                    "duplicate short_window_signal team for game "
                    f"{game_id}"
                )
            seen_teams.add(team_id)
            rows.append(signal)
        normalized[game_id] = tuple(rows)
    return normalized


def _bullpen_section(games, packet):
    lines = [
        "",
        "## 불펜",
        "",
        "| 팀 | 핵심·연결 티어 | 직전 경기 기준 2연투 | 기준 시각 |",
        "| --- | --- | --- | --- |",
    ]
    bullpen = _mapping_or_empty(packet.get("bullpen"))
    try:
        operation_date = date.fromisoformat(str(packet.get("game_date")))
    except ValueError:
        operation_date = None
    seen = set()
    for _game_id, game in games:
        for side in ("away", "home"):
            team_id = str(game.get(f"{side}_team_id", "미확보"))
            if team_id in seen:
                continue
            seen.add(team_id)
            team = _mapping_or_empty(bullpen.get(team_id))
            all_relievers = _mapping_rows(team.get("relievers"))
            relievers = [
                row
                for row in all_relievers
                if row.get("role_tier") in _TIER_LABELS
            ]
            relievers.sort(
                key=lambda row: (
                    tuple(_TIER_LABELS).index(row["role_tier"]),
                    str(row.get("player_id", "")),
                )
            )
            tier_text = ", ".join(_reliever_text(row) for row in relievers)
            cutoff = _bullpen_cutoff(
                team.get("effective_date", team.get("as_of")),
                operation_date,
            )
            consecutive = ", ".join(
                str(row.get("name") or row.get("player_id"))
                for row in all_relievers
                if _is_consecutive(
                    row.get("recent_appearances"),
                    cutoff=cutoff,
                )
            )
            lines.append(
                "| "
                + " | ".join(
                    (
                        _cell(team_id),
                        _cell(tier_text or "미확보"),
                        _cell(consecutive or "없음"),
                        _cell(
                            team.get(
                                "effective_date",
                                team.get("as_of", "미확보"),
                            )
                        ),
                    )
                )
                + " |"
            )
    return lines


def _review_section(games, captures, v2_games):
    lines = ["", "## 경기 리뷰", ""]
    for game_id, game in games:
        capture = captures[game_id]
        categorical = _mapping_or_empty(capture.get("categorical"))
        away = str(game.get("away_team_id", "원정"))
        home = str(game.get("home_team_id", "홈"))
        score = categorical.get("explicit_score")
        if (
            isinstance(score, Sequence)
            and not isinstance(score, (str, bytes, bytearray))
            and len(score) == 2
            and all(type(value) is int and value >= 0 for value in score)
        ):
            v1_score = f"{away} {score[0]}:{score[1]} {home}"
        else:
            v1_score = "미제시"
        full = _mapping_or_empty(
            _mapping_or_empty(
                v2_games[game_id].get("baseball_projection")
            ).get("full_game")
        )
        away_mean = _mapping_or_empty(full.get("away")).get("mean")
        home_mean = _mapping_or_empty(full.get("home")).get("mean")
        v2_score = (
            f"{away} {_decimal(away_mean, 1)}점, "
            f"{home} {_decimal(home_mean, 1)}점"
        )
        products = _v1_products(capture, {}, game_id)
        summary = ", ".join(
            products[product]
            for product in _PRODUCT_ORDER
            if product in products
        )
        lines.append(
            f"- **{_inline(game_id)}**: V1 예상점수 {_inline(v1_score)}. "
            f"구조화 선택은 {_inline(summary or '미제시')}. "
            f"V2 예상 득점은 {_inline(v2_score)}."
        )
    return lines


def _priority_section(rows):
    lines = [
        "",
        "## 통합 우선순위",
        "",
        "| 순위 | 경기 | 상품 | 선택 | V1 점수 |",
        "| ---: | --- | --- | --- | ---: |",
    ]
    if not rows:
        return [*lines, "| - | - | - | V1 구조화 우선순위 미제시 | - |"]
    for rank, row in enumerate(rows, 1):
        lines.append(
            f"| {rank} | {_cell(row['game_id'])} | "
            f"{_cell(_PRODUCT_LABELS[row['product']])} | "
            f"{_cell(row['selection'])} | {_score(row['score'])} |"
        )
    return lines


def _limitations_section(
    games,
    captures,
    v2_games,
    packet,
    filtered,
    validated_markets,
):
    limitations = []
    raw = packet.get("data_limitations")
    if isinstance(raw, Sequence) and not isinstance(
        raw, (str, bytes, bytearray)
    ):
        limitations.extend(
            str(value).strip() for value in raw if str(value).strip()
        )
    for game_id, _game in games:
        v2_game = v2_games[game_id]
        quality = _mapping_or_empty(v2_game.get("quality"))
        data_quality = _mapping_or_empty(v2_game.get("data_quality"))
        for value in (
            *_text_rows(quality.get("flags")),
            *_text_rows(data_quality.get("limitations")),
        ):
            limitations.append(f"{game_id}: {value}")
        v1_products = _v1_products(captures[game_id], packet, game_id)
        comparison = _mapping_or_empty(v2_game.get("comparison"))
        v2_products = _mapping_or_empty(comparison.get("products"))
        for product in _PRODUCT_ORDER:
            v1_selection = v1_products.get(product)
            v2_selection = _mapping_or_empty(
                v2_products.get(product)
            ).get("selection")
            if (
                isinstance(v1_selection, str)
                and isinstance(v2_selection, str)
                and v1_selection != v2_selection
            ):
                limitations.append(
                    f"{game_id} {_PRODUCT_LABELS[product]}: V1·V2 방향 불일치"
                )
        comparison = _mapping_or_empty(v2_game.get("comparison"))
        for row in _mapping_rows(comparison.get("monitoring")):
            if row.get("reason") == "v1_first_five_under_bias_monitor":
                limitations.append(
                    f"{game_id}: V1 5이닝 언더 편향 감사 표본 수집 중(우선순위 비차단)"
                )
        market = _mapping_or_empty(v2_game.get("market_evaluation"))
        diagnostic_blocks = []
        diagnostic_rows = (
            _mapping_rows(market.get("priority_blocks"))
            if game_id in validated_markets
            else ()
        )
        for row in diagnostic_rows:
            block = _normalize_shadow_diagnostic_block(v2_game, row, game_id)
            if block is None:
                continue
            label = shadow_guardrail_reason_label(block["reason"])
            if label is None or block in diagnostic_blocks:
                continue
            diagnostic_blocks.append(block)
            limitations.append(
                f"{game_id}: V2 진단 제한 - "
                f"{_shadow_guardrail_scope(block)}: {label}"
            )
    limitations.extend(
        f"{game_id} {product}: "
        f"{_FILTERED_REASON_LABELS.get(reason, reason)}"
        for game_id, product, reason in filtered
    )
    lines = ["", "## 제한 사항", ""]
    if not limitations:
        return [*lines, "- 없음"]
    return [
        *lines,
        *(f"- {_inline(value)}" for value in dict.fromkeys(limitations)),
    ]


def _ordered_games(packet, requested_game_ids):
    confirmed = _mapping(
        packet.get("confirmed_lineups"), "confirmed lineups"
    )
    if requested_game_ids is not None and (
        len(requested_game_ids) != len(set(requested_game_ids))
        or set(requested_game_ids) != set(confirmed)
    ):
        raise ValueError("report game IDs do not match confirmed lineups")
    rows = []
    for game_id, value in confirmed.items():
        if not isinstance(game_id, str):
            raise ValueError("confirmed game IDs must be strings")
        game = _mapping(value, f"confirmed lineup {game_id}")
        if game.get("game_id", game_id) != game_id:
            raise ValueError("confirmed lineup game ID mismatch")
        try:
            first_pitch = datetime.fromisoformat(
                str(game["scheduled_first_pitch"])
            )
        except (KeyError, ValueError) as error:
            raise ValueError("scheduled first pitch is invalid") from error
        if first_pitch.utcoffset() is None:
            raise ValueError("scheduled first pitch must be timezone-aware")
        rows.append((first_pitch, game_id, game))
    rows.sort(key=lambda value: (value[0], value[1]))
    return tuple((game_id, game) for _pitch, game_id, game in rows)


def _load_v1_captures(value, game_ids):
    if isinstance(value, (str, Path)):
        root = Path(value)
        captures = {
            game_id: read_strict_json(
                root / f"{game_id}.json",
                label="validated V1 capture",
            )
            for game_id in game_ids
        }
    else:
        captures = _mapping(value, "validated V1 captures")
    result = {}
    for game_id in game_ids:
        capture = _mapping(
            captures.get(game_id), f"validated V1 capture {game_id}"
        )
        if capture.get("game_id") != game_id:
            raise ValueError("V1 capture game ID mismatch")
        result[game_id] = capture
    return result


def _load_v2_games(value, game_ids):
    slate = _mapping(value, "V2 result")
    rows = _mapping(slate.get("games"), "V2 games")
    if set(rows) != set(game_ids):
        raise ValueError("V2 result game IDs do not match confirmed lineups")
    result = {}
    for game_id in game_ids:
        row = _mapping(rows[game_id], f"V2 game {game_id}")
        if row.get("schema_version") == "v2-live-game.v1":
            game = row
        elif isinstance(row.get("artifact"), Mapping):
            game = _mapping(row["artifact"], f"V2 artifact {game_id}")
        elif row.get("artifact_path"):
            game = read_strict_json(
                Path(str(row["artifact_path"])),
                label=f"V2 artifact {game_id}",
            )
        else:
            game = row
        if game.get("game_id", game_id) != game_id:
            raise ValueError("V2 game ID mismatch")
        _validate_confirmed_v2_game(game, game_id)
        result[game_id] = game
    return result


def _validate_confirmed_v2_game(game, game_id):
    data_quality = game.get("data_quality")
    if (
        game.get("status") != "projected"
        or not isinstance(data_quality, Mapping)
        or data_quality.get("classification") != "source-backed"
    ):
        raise ValueError(
            f"confirmed report requires a source-backed projected V2 game: {game_id}"
        )

    priority_context = game.get("priority_context")
    policy = (
        priority_context.get("priority_guardrails")
        if isinstance(priority_context, Mapping)
        else None
    )
    policy_fields = frozenset(policy) if isinstance(policy, Mapping) else None
    market = game.get("market_evaluation")
    blocks = market.get("priority_blocks") if isinstance(market, Mapping) else None
    if (
        not isinstance(policy, Mapping)
        or policy_fields
        not in {
            frozenset(_LEGACY_PRIORITY_GUARDRAIL_FIELDS),
            frozenset(_CURRENT_PRIORITY_GUARDRAIL_FIELDS),
        }
        or not isinstance(blocks, Sequence)
        or isinstance(blocks, (str, bytes, bytearray))
    ):
        raise ValueError(
            f"confirmed report requires an executed priority guardrail contract: {game_id}"
        )
    _validate_priority_guardrail_policy(policy, policy_fields, game_id)
    _validate_bullpen_confidence(priority_context, game_id)
    if policy_fields == frozenset(_LEGACY_PRIORITY_GUARDRAIL_FIELDS):
        reasons = {
            row.get("reason") for row in blocks if isinstance(row, Mapping)
        }
        if (
            reasons
            & {
                STARTER_SURVIVAL_UNCERTAINTY_REASON,
                WEAK_UNDER_LATE_BULLPEN_TAIL_REASON,
            }
            or "starter_survival" in priority_context
            or "bullpen_tail_risk" in priority_context
        ):
            raise ValueError(
                f"legacy priority guardrail contract cannot use current evidence: {game_id}"
            )
        return
    for row in blocks:
        if isinstance(row, Mapping):
            _normalize_shadow_diagnostic_block(game, row, game_id)
    _validate_shadow_guardrail_evidence(priority_context, game_id)


def _normalize_shadow_diagnostic_block(game, row, game_id):
    reason = row.get("reason")
    if reason not in {
        FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
        STARTER_SURVIVAL_UNCERTAINTY_REASON,
        WEAK_UNDER_LATE_BULLPEN_TAIL_REASON,
    }:
        return None

    if reason == FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON:
        if (
            set(row) != {"reason", "kind", "segment"}
            or row.get("kind") != "total"
            or row.get("segment") != "first_five"
        ):
            raise ValueError(f"invalid shadow diagnostic block: {game_id}")
        comparison = game.get("comparison")
        products = (
            comparison.get("products")
            if isinstance(comparison, Mapping)
            else None
        )
        product = (
            products.get("first_five_total")
            if isinstance(products, Mapping)
            else None
        )
        limitations = (
            product.get("limitations")
            if isinstance(product, Mapping)
            else None
        )
        if (
            not isinstance(product, Mapping)
            or product.get("available") is not True
            or not isinstance(limitations, Sequence)
            or isinstance(limitations, (str, bytes, bytearray))
            or reason not in limitations
        ):
            raise ValueError(f"invalid shadow diagnostic block: {game_id}")
        return {
            "reason": reason,
            "kind": "total",
            "segment": "first_five",
        }

    if reason == STARTER_SURVIVAL_UNCERTAINTY_REASON:
        kind = row.get("kind")
        expected_fields = {
            "reason",
            "kind",
            "segment",
            "team_id",
        }
        if kind == "handicap":
            expected_fields.add("line")
        if (
            set(row) != expected_fields
            or kind not in {"side", "handicap"}
            or row.get("segment")
            not in ({"full_game", "first_five"} if kind == "side" else {"full_game"})
            or not _valid_shadow_team_id(game, row.get("team_id"))
        ):
            raise ValueError(f"invalid shadow diagnostic block: {game_id}")
        block = {
            "reason": reason,
            "kind": kind,
            "segment": row["segment"],
            "team_id": row["team_id"],
        }
        if kind == "handicap":
            line = _finite(row["line"])
            if line not in {-1.5, 1.5}:
                raise ValueError(f"invalid shadow diagnostic block: {game_id}")
            block["line"] = line
        _validate_shadow_product_binding(game, block, game_id)
        return block

    if (
        set(row) != {"reason", "kind", "segment", "direction", "line"}
        or row.get("kind") != "total"
        or row.get("segment") != "full_game"
        or row.get("direction") != "under"
    ):
        raise ValueError(f"invalid shadow diagnostic block: {game_id}")
    line = _finite(row["line"])
    if line is None or line <= 0.0:
        raise ValueError(f"invalid shadow diagnostic block: {game_id}")
    block = {
        "reason": reason,
        "kind": "total",
        "segment": "full_game",
        "direction": "under",
        "line": line,
    }
    _validate_shadow_product_binding(game, block, game_id)
    return block


def _validate_priority_guardrail_policy(policy, fields, game_id):
    invalid = False
    minimum_confidence = _finite(policy["minimum_bullpen_confidence"])
    weak_edge = _finite(policy["weak_under_edge_ceiling"])
    invalid |= minimum_confidence is None or not 0.0 <= minimum_confidence <= 1.0
    invalid |= weak_edge is None or not 0.0 < weak_edge <= 0.25
    invalid |= (
        type(policy["newcomer_max_outs"]) is not int
        or policy["newcomer_max_outs"] < 0
    )
    invalid |= (
        type(policy["newcomer_max_pitch_mix_opportunities"]) is not int
        or policy["newcomer_max_pitch_mix_opportunities"] < 0
    )
    if fields == frozenset(_CURRENT_PRIORITY_GUARDRAIL_FIELDS):
        starter_edge = _finite(policy["starter_survival_minimum_edge"])
        uncertainty = _finite(policy["starter_uncertainty_threshold"])
        tail_advantage = _finite(policy["full_game_bullpen_tail_advantage"])
        tail_risk = _finite(policy["late_bullpen_tail_risk_threshold"])
        invalid |= starter_edge is None or not 0.0 <= starter_edge <= 1.0
        invalid |= uncertainty is None or not 0.0 <= uncertainty <= 4.0
        invalid |= tail_advantage is None or not 0.0 <= tail_advantage <= 1.0
        invalid |= tail_risk is None or not 0.0 <= tail_risk <= 1.0
    if invalid:
        raise ValueError(
            f"confirmed report requires an executed priority guardrail contract: {game_id}"
        )


def _validate_bullpen_confidence(priority_context, game_id):
    if "bullpen_confidence" not in priority_context:
        return
    confidence = priority_context["bullpen_confidence"]
    if not isinstance(confidence, Mapping) or set(confidence) != {"home", "away"}:
        raise ValueError(f"invalid bullpen confidence: {game_id}")
    values = [_finite(confidence[side]) for side in ("home", "away")]
    if any(value is None or not 0.0 <= value <= 1.0 for value in values):
        raise ValueError(f"invalid bullpen confidence: {game_id}")


def _validate_shadow_product_binding(game, block, game_id):
    product_name = _priority_block_product(block)
    comparison = game.get("comparison")
    products = (
        comparison.get("products") if isinstance(comparison, Mapping) else None
    )
    product = products.get(product_name) if isinstance(products, Mapping) else None
    limitations = product.get("limitations") if isinstance(product, Mapping) else None
    if (
        not isinstance(product, Mapping)
        or product.get("available") is not True
        or not isinstance(limitations, Sequence)
        or isinstance(limitations, (str, bytes, bytearray))
        or block["reason"] not in limitations
        or not _shadow_block_matches_displayed_product(block, product)
    ):
        raise ValueError(f"invalid shadow diagnostic block: {game_id}")


def _shadow_block_matches_displayed_product(block, product):
    kind = block["kind"]
    selection = product.get("selection")
    if type(selection) is not str:
        return False
    if kind == "side":
        suffix = "5이닝 승" if block["segment"] == "first_five" else "승"
        return (
            product.get("team_id") == block["team_id"]
            and selection == f"{block['team_id']} {suffix}"
        )
    if kind == "handicap":
        line = _finite(product.get("line"))
        return (
            product.get("team_id") == block["team_id"]
            and line == block["line"]
            and selection == f"{block['team_id']} {block['line']:+g}"
        )
    line = _finite(product.get("line"))
    return line == block["line"] and selection == f"{block['line']:g} 언더"


def _valid_shadow_team_id(game, team_id):
    if (
        type(team_id) is not str
        or len(team_id) > 128
        or _SAFE_TEAM_ID.fullmatch(team_id) is None
    ):
        return False
    full_game = game.get("baseball_projection")
    full_game = (
        full_game.get("full_game") if isinstance(full_game, Mapping) else None
    )
    if not isinstance(full_game, Mapping):
        return False
    return team_id in {full_game.get("home_team"), full_game.get("away_team")}


def _validate_shadow_guardrail_evidence(priority_context, game_id):
    _validate_starter_survival_evidence(priority_context, game_id)
    _validate_bullpen_tail_risk_evidence(priority_context, game_id)


def _validate_starter_survival_evidence(priority_context, game_id):
    evidence = priority_context.get("starter_survival")
    if not isinstance(evidence, Mapping) or set(evidence) != {"home", "away"}:
        raise ValueError(f"invalid starter survival evidence: {game_id}")
    for side in ("home", "away"):
        row = evidence[side]
        if not isinstance(row, Mapping) or set(row) != {
            "expected_outs",
            "exit_before_5",
            "uncertainty",
        }:
            raise ValueError(f"invalid starter survival evidence: {game_id}")
        expected_outs = _finite(row["expected_outs"])
        exit_before_5 = _finite(row["exit_before_5"])
        uncertainty = _finite(row["uncertainty"])
        if (
            expected_outs is None
            or not 0.0 <= expected_outs <= 27.0
            or exit_before_5 is None
            or not 0.0 <= exit_before_5 <= 1.0
            or uncertainty is None
            or uncertainty < 0.0
        ):
            raise ValueError(f"invalid starter survival evidence: {game_id}")


def _validate_bullpen_tail_risk_evidence(priority_context, game_id):
    evidence = priority_context.get("bullpen_tail_risk")
    if not isinstance(evidence, Mapping) or set(evidence) != {"home", "away"}:
        raise ValueError(f"invalid bullpen tail risk evidence: {game_id}")
    for side in ("home", "away"):
        row = evidence[side]
        if not isinstance(row, Mapping) or set(row) != {
            "risk",
            "variance_weight",
            "effective_sigma",
        }:
            raise ValueError(f"invalid bullpen tail risk evidence: {game_id}")
        risk = _finite(row["risk"])
        weight = _finite(row["variance_weight"])
        sigma = _finite(row["effective_sigma"])
        if (
            risk is None
            or not 0.0 <= risk <= 1.0
            or weight is None
            or not 0.0 <= weight <= 1.0
            or sigma is None
            or not 0.0 <= sigma <= 1.0
            or not math.isclose(
                sigma,
                weight * risk,
                rel_tol=1e-12,
                abs_tol=1e-12,
            )
        ):
            raise ValueError(f"invalid bullpen tail risk evidence: {game_id}")


def _v1_products(capture, packet, game_id):
    categorical = _mapping_or_empty(capture.get("categorical"))
    products = {}
    side = categorical.get("side")
    if isinstance(side, str) and side:
        products["full_game_side"] = f"{side} 승"
    first_five = categorical.get("first_five")
    if isinstance(first_five, str) and first_five:
        products["first_five_side"] = f"{first_five} 5이닝 승"
    run_line = _mapping_or_empty(categorical.get("run_line"))
    if (
        isinstance(run_line.get("team_id"), str)
        and type(run_line.get("line")) in (int, float)
    ):
        products["full_game_handicap"] = (
            f"{run_line['team_id']} {float(run_line['line']):+g}"
        )
    totals = _mapping_or_empty(categorical.get("totals"))
    thresholds = _mapping_or_empty(
        _mapping_or_empty(packet.get("market_thresholds")).get(game_id)
    )
    for product, key in (
        ("full_game_total", "full_game"),
        ("first_five_total", "first_five"),
    ):
        direction = totals.get(key)
        if direction not in {"over", "under"}:
            continue
        threshold_key = (
            "full_game_total"
            if product == "full_game_total"
            else "first_five_total"
        )
        line = thresholds.get(threshold_key)
        prefix = (
            f"{float(line):g} "
            if type(line) in (int, float) and math.isfinite(float(line))
            else ""
        )
        products[product] = prefix + (
            "오버" if direction == "over" else "언더"
        )
    return products


def _priority_rows(games, captures, v2_games):
    game_order = {game_id: index for index, (game_id, _game) in enumerate(games)}
    rows = []
    filtered = []
    validated_markets = set()
    for game_id, _game in games:
        valid, rejected = _capture_priorities(captures[game_id])
        blocks, market_is_valid = _integrated_priority_blocks(
            v2_games[game_id], captures[game_id]
        )
        if market_is_valid:
            validated_markets.add(game_id)
        for row in valid:
            matching = [
                block
                for block in blocks.get(row["product"], ())
                if _priority_block_matches(row, block)
            ]
            if not matching:
                rows.append({**row, "game_id": game_id})
            else:
                filtered.extend(
                    (game_id, row["product"], block["reason"])
                    for block in matching
                )
        filtered.extend(
            (game_id, product, "winning_side_conflict")
            for product in rejected
        )
    product_order = {
        product: index for index, product in enumerate(_PRODUCT_ORDER)
    }
    rows.sort(
        key=lambda row: (
            -float(row["score"]),
            product_order[row["product"]],
            game_order[row["game_id"]],
            row["selection"],
        )
    )
    return rows, tuple(filtered), frozenset(validated_markets)


def _integrated_priority_blocks(v2_game, v1_capture):
    blocked = {}
    market = _mapping_or_empty(v2_game.get("market_evaluation"))
    try:
        legacy_rows = validated_integrated_market_evaluation(
            market,
            v2_game.get("baseball_projection"),
            v2_game.get("priority_context"),
        )
    except (MarketThresholdError, TypeError, ValueError):
        partial_block = _verified_partial_first_five_quarantine(
            market,
            v2_game.get("baseball_projection"),
            v2_game.get("priority_context"),
        )
        if partial_block is None:
            return blocked, False
        blocked["first_five_total"] = [partial_block]
        return blocked, True

    comparison = _mapping_or_empty(v2_game.get("comparison"))
    comparison_rows = comparison.get("integrated_priority_blocks")
    for reason, expected_products in _INTEGRATED_COMPARISON_PRODUCTS.items():
        if (
            not isinstance(comparison_rows, Sequence)
            or isinstance(comparison_rows, (str, bytes, bytearray))
            or not all(isinstance(row, Mapping) for row in comparison_rows)
        ):
            continue
        family_rows = [
            row for row in comparison_rows if row.get("reason") == reason
        ]
        if len(family_rows) != len(expected_products):
            continue
        if any(
            set(row) != _INTEGRATED_COMPARISON_BLOCK_FIELDS
            or type(row.get("product")) is not str
            or type(row.get("reason")) is not str
            or row["reason"] != reason
            for row in family_rows
        ):
            continue
        if {row["product"] for row in family_rows} != expected_products:
            continue
        if not _comparison_pair_has_causal_conflict(
            v2_game,
            comparison,
            v1_capture,
        ):
            continue
        for row in family_rows:
            product = row["product"]
            blocked.setdefault(product, []).append(dict(row))

    for row in legacy_rows:
        product = _priority_block_product(row)
        if product is not None:
            blocked.setdefault(product, []).append(dict(row))
    for row in _mapping_rows(market.get("priority_blocks")):
        if (
            set(row) == {"kind", "segment", "reason"}
            and row.get("kind") == "total"
            and row.get("segment") == "first_five"
            and row.get("reason")
            == FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON
        ):
            blocked.setdefault("first_five_total", []).append(dict(row))
    return blocked, True


def _verified_partial_first_five_quarantine(
    market, baseball_projection, priority_context
):
    expected_block = {
        "kind": "total",
        "segment": "first_five",
        "reason": FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
    }
    products = market.get("products")
    if (
        market.get("status") != "partial"
        or not isinstance(products, Mapping)
        or set(products) != {"first_five_total"}
    ):
        return None

    threshold_snapshot = market.get("threshold_snapshot")
    try:
        normalized = normalize_thresholds(threshold_snapshot)
        expected_market = translate_thresholds(
            baseball_projection,
            threshold_snapshot,
            priority_context=priority_context,
        )
        if any(
            canonical_json_hash(market.get(field))
            != canonical_json_hash(expected_market.get(field))
            for field in (
                "status",
                "products",
                "priorities",
                "priority_blocks",
                "unavailable_products",
                "data_quality",
            )
        ):
            return None
    except (MarketThresholdError, TypeError, ValueError):
        return None

    provenance = market.get("provenance")
    if not isinstance(provenance, Mapping) or dict(provenance) != dict(
        normalized.provenance
    ):
        return None
    blocks = market.get("priority_blocks")
    if not isinstance(blocks, list) or blocks.count(expected_block) != 1:
        return None
    return dict(expected_block)


def _comparison_pair_has_causal_conflict(v2_game, comparison, v1_capture):
    market = v2_game.get("market_evaluation")
    market_products = (
        market.get("products") if isinstance(market, Mapping) else None
    )
    if not isinstance(market_products, Mapping) or not all(
        product in market_products
        for product in ("full_game_side", "full_game_handicap")
    ):
        return False
    projection = v2_game.get("baseball_projection")
    full_game = (
        projection.get("full_game")
        if isinstance(projection, Mapping)
        else None
    )
    market_side = market_products.get("full_game_side")
    if not isinstance(full_game, Mapping) or not isinstance(
        market_side, Mapping
    ):
        return False
    home_team = full_game.get("home_team")
    away_team = full_game.get("away_team")
    if (
        type(home_team) is not str
        or type(away_team) is not str
        or home_team == away_team
        or _SAFE_TEAM_ID.fullmatch(home_team) is None
        or _SAFE_TEAM_ID.fullmatch(away_team) is None
        or market_side.get("home_team") != home_team
        or market_side.get("away_team") != away_team
    ):
        return False
    try:
        expected = compare_v1_v2(v1_capture, v2_game)
    except (ComparisonError, TypeError, ValueError):
        return False
    expected_rows = expected.get("integrated_priority_blocks")
    expected_family_rows = (
        [
            row
            for row in expected_rows
            if isinstance(row, Mapping)
            and row.get("reason") == "side_handicap_family_conflict"
        ]
        if isinstance(expected_rows, Sequence)
        and not isinstance(expected_rows, (str, bytes, bytearray))
        else None
    )
    if (
        expected_family_rows is None
        or len(expected_family_rows) != 2
        or {
            canonical_json_hash(row)
            for row in expected_family_rows
        }
        != {
            canonical_json_hash(
                {
                    "product": product,
                    "reason": "side_handicap_family_conflict",
                }
            )
            for product in ("full_game_side", "full_game_handicap")
        }
    ):
        return False
    products = comparison.get("products")
    expected_products = expected.get("products")
    if not isinstance(products, Mapping) or not isinstance(
        expected_products, Mapping
    ):
        return False
    participants = {home_team, away_team}
    if any(
        not isinstance(products.get(product), Mapping)
        or products[product].get("team_id") not in participants
        for product in ("full_game_side", "full_game_handicap")
    ):
        return False
    try:
        return all(
            isinstance(products.get(product), Mapping)
            and isinstance(expected_products.get(product), Mapping)
            and canonical_json_hash(products[product])
            == canonical_json_hash(expected_products[product])
            for product in ("full_game_side", "full_game_handicap")
        )
    except (TypeError, ValueError):
        return False


def _priority_block_matches(priority, block):
    direction = block.get("direction")
    if direction is not None and _total_direction(priority["selection"]) != direction:
        return False
    team_id = block.get("team_id")
    if team_id is not None:
        selected_team = _winning_selection_team(
            priority["product"], priority["selection"]
        )
        if (
            not isinstance(selected_team, str)
            or selected_team.casefold() != str(team_id).casefold()
        ):
            return False
    line = block.get("line")
    if line is not None:
        pattern = (
            r".+?\s+([+-]1\.5)"
            if priority["product"] == "full_game_handicap"
            else r"([0-9]+(?:\.[0-9]+)?)\s+.+"
        )
        match = re.fullmatch(pattern, priority["selection"].strip())
        if match is None or float(match.group(1)) != float(line):
            return False
    return True


def _priority_block_product(row):
    product = row.get("product")
    if product in _PRODUCT_ORDER:
        return product
    kind = row.get("kind")
    segment = row.get("segment", "full_game")
    return {
        ("side", "full_game"): "full_game_side",
        ("side", "first_five"): "first_five_side",
        ("handicap", "full_game"): "full_game_handicap",
        ("total", "full_game"): "full_game_total",
        ("total", "first_five"): "first_five_total",
    }.get((kind, segment))


def _shadow_guardrail_scope(row):
    product = _priority_block_product(row)
    values = [_PRODUCT_LABELS.get(product, "상품 미확보")]
    team_id = row.get("team_id")
    if team_id is not None and str(team_id).strip():
        values.append(f"팀 {str(team_id).strip()}")
    direction = row.get("direction")
    if direction is not None and str(direction).strip():
        normalized = str(direction).strip()
        values.append(
            "방향 "
            + {"under": "언더", "over": "오버"}.get(
                normalized.casefold(), normalized
            )
        )
    if "line" in row:
        line = _finite(row.get("line"))
        rendered = f"{line:g}" if line is not None else str(row.get("line"))
        values.append(f"기준선 {rendered}")
    return " · ".join(values)


def _capture_priorities(capture):
    categorical = _mapping_or_empty(capture.get("categorical"))
    priorities = categorical.get("priority_scores")
    if not isinstance(priorities, Sequence) or isinstance(
        priorities, (str, bytes, bytearray)
    ):
        return [], []
    valid = []
    filtered = []
    winning_team = _categorical_winning_team(categorical)
    for raw in priorities:
        if not isinstance(raw, Mapping):
            continue
        product = _PRODUCT_ALIASES.get(raw.get("product"))
        selection = raw.get("selection")
        score = raw.get("score")
        if (
            product is None
            or not isinstance(selection, str)
            or type(score) not in (int, float)
            or not math.isfinite(float(score))
            or not 0 <= float(score) <= 100
        ):
            continue
        if not _priority_matches(product, selection, categorical):
            filtered.append(product)
            continue
        if (
            product in {
                "full_game_side",
                "first_five_side",
                "full_game_handicap",
            }
            and winning_team is not None
            and _winning_selection_team(product, selection) != winning_team
        ):
            filtered.append(product)
            continue
        valid.append(
            {
                "product": product,
                "selection": selection,
                "score": float(score),
            }
        )
    return valid, filtered


def _priority_matches(product, selection, categorical):
    if product == "full_game_side":
        return _team_selection(selection) == categorical.get("side")
    if product == "first_five_side":
        return _team_selection(selection) == categorical.get("first_five")
    if product == "full_game_handicap":
        run_line = _mapping_or_empty(categorical.get("run_line"))
        team = run_line.get("team_id")
        line = run_line.get("line")
        match = re.fullmatch(
            rf"{re.escape(str(team))}\s+([+-]1\.5)", selection.strip()
        )
        return bool(
            match
            and type(line) in (int, float)
            and float(match.group(1)) == float(line)
        )
    totals = _mapping_or_empty(categorical.get("totals"))
    expected = totals.get(
        "full_game"
        if product == "full_game_total"
        else "first_five"
    )
    return _total_direction(selection) == expected


def _categorical_winning_team(categorical):
    for value in (
        categorical.get("side"),
        categorical.get("first_five"),
        _mapping_or_empty(categorical.get("run_line")).get("team_id"),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _winning_selection_team(product, selection):
    if product in _SIDE_PRODUCTS:
        return _team_selection(selection)
    if product == "full_game_handicap":
        match = re.fullmatch(r"(.+?)\s+[+-]1\.5", selection.strip())
        return match.group(1).strip() if match else None
    return None


def _team_selection(selection):
    value = selection.strip()
    for suffix in (" 5이닝 승", " 승", " win"):
        if value.casefold().endswith(suffix.casefold()):
            return value[: -len(suffix)].strip()
    return None


def _total_direction(selection):
    value = selection.strip().casefold()
    if value.endswith((" 오버", " over")) or value in {"오버", "over"}:
        return "over"
    if value.endswith((" 언더", " under")) or value in {"언더", "under"}:
        return "under"
    return None


def _starter_text(starter, mixes):
    starter_id = starter.get("player_id")
    name = str(starter.get("name") or starter_id or "미확보")
    hand = {"R": "우", "L": "좌"}.get(starter.get("hand"), "손 미확보")
    profile = _mapping_or_empty(mixes.get(starter_id))
    full_mix = profile.get("full_pitch_mix")
    if not isinstance(full_mix, Sequence) or isinstance(
        full_mix, (str, bytes, bytearray)
    ):
        return f"{name}({hand}) · 구종 미확보"
    pitch_rows = [row for row in full_mix if isinstance(row, Mapping)]
    pitch_rows.sort(
        key=lambda row: (
            -_finite_or(row.get("usage"), 0.0),
            str(row.get("pitch_type", "")),
        )
    )
    pitch_labels = []
    for row in pitch_rows[:3]:
        pitch = str(row.get("pitch_type") or "미확보")
        usage = _optional_rate(row.get("usage"))
        pitch_labels.append(
            f"{pitch} {usage * 100:.1f}%" if usage is not None else pitch
        )

    velocity_mix = profile.get("top3_velocity_mix")
    if not isinstance(velocity_mix, Sequence) or isinstance(
        velocity_mix, (str, bytes, bytearray)
    ):
        velocity_rows = pitch_rows
    else:
        velocity_rows = [
            row for row in velocity_mix if isinstance(row, Mapping)
        ]
        velocity_rows.sort(
            key=lambda row: (
                -_finite_or(row.get("usage"), 0.0),
                str(row.get("pitch_type", "")),
            )
        )
    velocity_labels = []
    for row in velocity_rows[:3]:
        velocity = row.get("velocity_kph")
        if type(velocity) in (int, float) and math.isfinite(float(velocity)):
            velocity_labels.append(
                f"{str(row.get('pitch_type') or '미확보')} "
                f"{float(velocity):.1f}km/h"
            )
    pitch_text = ", ".join(pitch_labels) if pitch_labels else "구종 미확보"
    velocity_text = (
        ", ".join(velocity_labels) if velocity_labels else "미확보"
    )
    return f"{name}({hand}) · {pitch_text} · 구속 {velocity_text}"


def _good_hitters(*, game_id, side, lineup, responses):
    names = {}
    slots = {}
    for row in _mapping_rows(lineup):
        player_id = row.get("player_id")
        if isinstance(player_id, str):
            names[player_id] = str(row.get("name") or player_id)
            slots[player_id] = row.get("slot", 99)
    rows = []
    prefix = f"{game_id}:{side}:"
    for key, response in responses.items():
        if not isinstance(key, str) or not key.startswith(prefix):
            continue
        response = _mapping_or_empty(response)
        player_id = response.get("player_id")
        pitch = _optional_rate(response.get("pitch_avg"))
        velocity = _optional_rate(response.get("velocity_avg"))
        if not isinstance(player_id, str) or pitch is None or velocity is None:
            continue
        rows.append(
            (
                -((pitch + velocity) / 2.0),
                slots.get(player_id, 99),
                player_id,
                names.get(player_id, player_id),
                pitch,
                velocity,
            )
        )
    rows.sort()
    return ", ".join(
        f"{name} {pitch:.3f}/{velocity:.3f}"
        for _mean, _slot, _player_id, name, pitch, velocity in rows[:3]
    ) or "미확보"


def _reliever_text(row):
    name = str(row.get("name") or row.get("player_id") or "미확보")
    tier = _TIER_LABELS.get(row.get("role_tier"), "미분류")
    availability = _optional_rate(row.get("availability"))
    availability_text = (
        f"{availability * 100:.1f}%"
        if availability is not None
        else "미확보"
    )
    return f"{name}({tier}, 가용 {availability_text})"


def _bullpen_cutoff(effective_value, operation_date):
    if operation_date is None or not effective_value:
        return None
    try:
        effective = datetime.fromisoformat(str(effective_value))
        effective_date = effective.date()
    except ValueError:
        try:
            effective_date = date.fromisoformat(str(effective_value))
        except ValueError:
            return None
    previous_day = operation_date - timedelta(days=1)
    if effective_date not in {previous_day, operation_date}:
        return None
    return previous_day


def _is_consecutive(value, *, cutoff):
    if cutoff is None:
        return False
    rows = _mapping_rows(value)
    pitches_by_date = {}
    for row in rows:
        try:
            game_date = date.fromisoformat(str(row.get("game_date")))
        except (TypeError, ValueError):
            continue
        pitches = row.get("pitches")
        if type(pitches) is int and pitches >= 0:
            pitches_by_date[game_date] = (
                pitches_by_date.get(game_date, 0) + pitches
            )
    parsed = sorted(pitches_by_date.items(), reverse=True)
    return bool(
        len(parsed) >= 2
        and parsed[0][1] > 0
        and parsed[1][1] > 0
        and parsed[0][0] == cutoff
        and (parsed[0][0] - parsed[1][0]).days == 1
    )


def _mapping(value, label):
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping")
    return value


def _mapping_or_empty(value):
    return value if isinstance(value, Mapping) else {}


def _mapping_rows(value):
    if not isinstance(value, Sequence) or isinstance(
        value, (str, bytes, bytearray)
    ):
        return []
    return [row for row in value if isinstance(row, Mapping)]


def _text_rows(value):
    if not isinstance(value, Sequence) or isinstance(
        value, (str, bytes, bytearray)
    ):
        return []
    return [str(row).strip() for row in value if str(row).strip()]


def _avg_pair(value):
    pitch = _optional_rate(value.get("pitch_avg"))
    velocity = _optional_rate(value.get("velocity_avg"))
    if pitch is None or velocity is None:
        return "미확보"
    return f"{pitch:.3f}/{velocity:.3f}"


def _cycle_scopes(cycle):
    overall = cycle.get("overall")
    opposing = cycle.get("opposing_hand")
    if isinstance(overall, Mapping):
        rows = [("통합", overall)]
        if isinstance(opposing, Mapping):
            rows.append(("상대손", opposing))
        return rows
    return [("통합", cycle)]


def _cycle_windows(scope):
    windows = _mapping_or_empty(scope.get("windows"))
    if isinstance(scope.get("windows"), Mapping):
        season = _mapping_or_empty(scope.get("season"))
        month = _mapping_or_empty(windows.get("30day"))
        week = _mapping_or_empty(windows.get("7day"))
        three_day = _mapping_or_empty(windows.get("3day"))
        current = (
            _mapping_or_empty(scope.get("current"))
            or three_day
            or week
            or month
            or season
        )
        return season, month, week, three_day, current
    nested = any(
        isinstance(scope.get(key), Mapping)
        for key in (
            "season",
            "month",
            "30_day",
            "week",
            "7_day",
            "3_day",
            "three_day",
        )
    )
    if nested:
        season = _mapping_or_empty(scope.get("season"))
        month = _first_mapping(scope, "month", "30_day", "30d")
        week = _first_mapping(scope, "week", "7_day", "7d")
        three_day = _first_mapping(scope, "3_day", "three_day", "3d")
        return (
            season,
            month,
            week,
            three_day,
            three_day or week or month or season,
        )
    current = _cycle_rates(scope)
    traffic_change = _finite(scope.get("traffic_change"))
    damage_change = _finite(scope.get("damage_change"))
    if (
        current
        and traffic_change is not None
        and damage_change is not None
    ):
        season = {
            "traffic_rate": current["traffic_rate"] - traffic_change,
            "damage_rate": current["damage_rate"] - damage_change,
        }
        return season, {}, {}, {}, current
    return current, {}, {}, {}, current


def _first_mapping(scope, *keys):
    for key in keys:
        value = scope.get(key)
        if isinstance(value, Mapping):
            return value
    return {}


def _cycle_rates(value):
    traffic = _optional_rate(
        _mapping_or_empty(value.get("traffic")).get(
            "rate", value.get("traffic_rate")
        )
    )
    damage = _optional_rate(
        _mapping_or_empty(value.get("damage")).get(
            "rate", value.get("damage_rate")
        )
    )
    if traffic is None or damage is None:
        return {}
    return {"traffic_rate": traffic, "damage_rate": damage}


def _cycle_pair(value):
    rates = _cycle_rates(value)
    if not rates:
        return "미확보"
    return f"{rates['traffic_rate']:.3f}/{rates['damage_rate']:.3f}"


def _cycle_trend(season, recent):
    baseline = _cycle_rates(season)
    current = _cycle_rates(recent)
    if not baseline or not current:
        return "판단 보류"
    changes = (
        current["traffic_rate"] - baseline["traffic_rate"],
        current["damage_rate"] - baseline["damage_rate"],
    )
    if all(change > 0.005 for change in changes):
        return "상승"
    if all(change < -0.005 for change in changes):
        return "하락"
    if all(abs(change) <= 0.005 for change in changes):
        return "보합"
    return "혼조"


def _display_probability(value, *, tie_excluded):
    probability = _optional_rate(value)
    if probability is None:
        return "-"
    suffix = " (무승부 제외)" if tie_excluded else ""
    return f"{probability * 100:.1f}%{suffix}"


def _available_selection(value):
    if isinstance(value, str) and value.strip():
        return value
    return "이용 불가"


def _optional_rate(value):
    parsed = _finite(value)
    if parsed is None or not 0 <= parsed <= 1:
        return None
    return parsed


def _finite(value):
    if type(value) not in (int, float):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def _finite_or(value, default):
    parsed = _finite(value)
    return default if parsed is None else parsed


def _decimal(value, places):
    parsed = _finite(value)
    return "미확보" if parsed is None else f"{parsed:.{places}f}"


def _score(value):
    parsed = _finite(value)
    if parsed is None:
        return "-"
    return f"{parsed:g}"


def _integer(value):
    return str(value) if type(value) is int and value >= 0 else "미확보"


def _cell(value):
    return _inline(str(value)).replace("|", "&#124;").replace("\n", " ")


def _inline(value):
    return str(value).replace("~", "&#126;")


render_confirmed_report.publication_revision = "confirmed-report-runtime-v3"
render_confirmed_report.publication_config = {
    "cycle_minimum_plate_appearances_source": (
        "live.cycle_minimum_plate_appearances"
    )
}
render_confirmed_report.publication_dependencies = (
    {
        "identity": "analysis_tools.pregame_pipeline.prepared_cache",
        "object": read_strict_json,
        "revision": "read-strict-json-runtime-v1",
    },
)
