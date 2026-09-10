"""V1 production picks beside V2 diagnostic displayed selections."""

from __future__ import annotations

from collections.abc import Mapping
import math
from typing import Any

from analysis_tools.model_v2.calibration_acceptance import (
    lifecycle_allows_first_five_shadow,
    normalize_live_game_artifact,
)
from analysis_tools.model_v2.guardrail_labels import (
    FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
)


class ComparisonError(ValueError):
    """A comparison input cannot be translated without changing its meaning."""


_PRODUCT_ORDER = (
    "full_game_side",
    "full_game_total",
    "full_game_handicap",
    "first_five_side",
    "first_five_total",
)
_KNOWN_MARKET_PRODUCT_IDS = frozenset((*_PRODUCT_ORDER, "first_five_handicap"))
_PRODUCT_KIND = {
    "full_game_side": "side",
    "full_game_total": "total",
    "full_game_handicap": "handicap",
    "first_five_side": "side",
    "first_five_total": "total",
}
# Three independently rounded six-decimal outcomes can accumulate 1.5e-6 error.
_PROBABILITY_TOLERANCE = 2e-6
_FLOAT_ROUNDOFF_CUSHION = 1e-12
_MARKET_STATUSES = {"available", "partial", "unavailable"}
_PRODUCT_STATUSES = {"available", "unavailable"}
_SUPPORTED_SEGMENTS = {"full_game", "first_five"}
_UNAVAILABLE_REASON_KEY = "_comparison_unavailable_reason"
_DISPLAYED_HANDICAP_FIELDS = frozenset(
    {"team_id", "line", "selection_probability"}
)


def compare_v1_v2(
    v1: Mapping | None,
    v2: Mapping,
    *,
    expected_calibration_lineage: Mapping | None = None,
    calibration_scheduled_first_pitch=None,
    calibration_max_age_days: int | None = None,
) -> dict:
    """Compare immutable V1 categories with V2 diagnostic product selections."""

    if v1 is not None and not isinstance(v1, Mapping):
        raise ComparisonError("v1 must be an object or null")
    if not isinstance(v2, Mapping):
        raise ComparisonError("v2 must be an object")
    if v1 is not None:
        v1 = _mapping(v1, "v1")
    v2 = _mapping(v2, "v2")
    if v2.get("schema_version") in {"v2-live-game.v1", "v2-live-game.v2"}:
        try:
            v2 = normalize_live_game_artifact(
                v2,
                expected_lineage=expected_calibration_lineage,
                max_age_days=calibration_max_age_days,
            )
        except ValueError as error:
            raise ComparisonError(str(error)) from error
    lifecycle_value = v2.get("calibration_lifecycle")
    first_five_shadow = False
    if v2.get("source_schema_version") == "v2-live-game.v2":
        first_five_shadow = (
            v2["calibration_lifecycle"]["states"]["first_five"]
            in {"shadow_monitoring", "promotion_eligible"}
        )
    elif lifecycle_value is not None:
        try:
            first_five_shadow = lifecycle_allows_first_five_shadow(
                lifecycle_value,
                expected=expected_calibration_lineage,
                scheduled_first_pitch=calibration_scheduled_first_pitch,
                max_age_days=calibration_max_age_days,
            )
        except ValueError as error:
            raise ComparisonError(str(error)) from error

    baseball, market = _v2_sections(v2)
    home_team, away_team = _teams(baseball, market)
    products, v2_directions = _v2_products(
        v2, baseball, market, home_team, away_team
    )
    _apply_market_limitations(products, market)
    _apply_first_five_total_quarantine(
        products, cleared=first_five_shadow
    )
    v1_priorities, v1_directions = _v1_priorities(v1, home_team, away_team)
    agreements = {
        name: _agreement(v1_directions.get(name), v2_directions.get(name))
        for name in _PRODUCT_ORDER
    }
    diagnostic = _diagnostic_priority(products)
    for product in products.values():
        product.pop("_diagnostic_blocked", None)

    return {
        "authority": {
            "production": "V1" if v1 is not None else "unavailable",
            "production_available": v1 is not None,
            "diagnostic": "V2",
            "v2_role": "diagnostic/shadow",
            "v2_replaces_v1": False,
        },
        "expected_scores": _expected_scores(baseball),
        "products": products,
        "agreements": agreements,
        "v1_final_priority": v1_priorities,
        "v2_diagnostic_priority": diagnostic,
        "integrated_priority_blocks": _integrated_priority_blocks(
            agreements,
            v1_directions,
            v2_directions,
            products,
            first_five_shadow=first_five_shadow,
        ),
        "monitoring": _monitoring_rows(v1_directions),
    }


def _integrated_priority_blocks(
    agreements,
    v1_directions,
    v2_directions,
    products,
    *,
    first_five_shadow=False,
):
    blocks = []
    v1_handicap = v1_directions.get("full_game_handicap")
    v2_handicap = v2_directions.get("full_game_handicap")
    if (
        agreements.get("full_game_side") == "agree"
        and agreements.get("full_game_handicap") == "disagree"
        and _handicap_teams_conflict(v1_handicap, v2_handicap)
    ):
        blocks.extend(
            {
                "product": product,
                "reason": "side_handicap_family_conflict",
            }
            for product in ("full_game_side", "full_game_handicap")
        )
    first_five = products.get("first_five_total", {})
    if (
        not first_five_shadow
        and
        "first_five_total" in v1_directions
        and first_five.get("available") is True
    ):
        blocks.append(
            {
                "product": "first_five_total",
                "reason": FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON,
            }
        )
    return blocks


def _handicap_teams_conflict(v1_direction, v2_direction):
    return (
        isinstance(v1_direction, tuple)
        and isinstance(v2_direction, tuple)
        and len(v1_direction) >= 2
        and len(v2_direction) >= 2
        and v1_direction[0] == "handicap"
        and v2_direction[0] == "handicap"
        and v1_direction[1] != v2_direction[1]
    )


def _monitoring_rows(v1_directions):
    if v1_directions.get("first_five_total") != ("total", "under"):
        return []
    return [
        {
            "model": "V1",
            "product": "first_five_total",
            "selection": "under",
            "reason": "v1_first_five_under_bias_monitor",
        }
    ]


def _v2_sections(v2: Mapping) -> tuple[Mapping, Mapping]:
    if "baseball_projection" in v2:
        baseball = _mapping(v2["baseball_projection"], "v2.baseball_projection")
    else:
        baseball = v2
    market_value = v2.get("market_evaluation", {})
    if market_value is None:
        market_value = {}
    market = _mapping(market_value, "v2.market_evaluation")
    status = _optional_status(market, "v2.market_evaluation", _MARKET_STATUSES)
    unavailable_products = _market_unavailable_products(market)
    if unavailable_products:
        if status is None:
            raise ComparisonError(
                "v2.market_evaluation.status is required when "
                "unavailable_products are present"
            )
        market["unavailable_products"] = unavailable_products
    if "products" in market:
        market_products = _mapping(
            market["products"], "v2.market_evaluation.products"
        )
        if market_products and status is None:
            raise ComparisonError(
                "v2.market_evaluation.status is required when products are present"
            )
    return baseball, market


def _teams(baseball: Mapping, market: Mapping) -> tuple[str, str]:
    winner = _optional_mapping(baseball.get("winner_summary"), "winner_summary")
    full_game = _optional_mapping(baseball.get("full_game"), "full_game")
    side = _find_product({}, market, "full_game_side", "side")
    available_side = side if side and not _unavailable_reason(side) else None
    home = _first_text(
        available_side.get("home_team") if available_side else None,
        winner.get("home_team"),
        full_game.get("home_team"),
        baseball.get("home_team"),
        default="HOME",
    )
    away = _first_text(
        available_side.get("away_team") if available_side else None,
        winner.get("away_team"),
        full_game.get("away_team"),
        baseball.get("away_team"),
        default="AWAY",
    )
    if home.casefold() == away.casefold():
        raise ComparisonError("home and away teams must differ")
    return home, away


def _v2_products(v2, baseball, market, home_team, away_team):
    direct_products = v2.get("products", {})
    if direct_products is None:
        direct_products = {}
    direct_products = _mapping(direct_products, "v2.products")

    products: dict[str, dict[str, Any]] = {}
    directions: dict[str, tuple[Any, ...]] = {}

    side_source = _find_product(direct_products, market, "full_game_side", "side")
    side = _side_product(
        "full_game_side",
        side_source,
        _full_game_probabilities(baseball),
        home_team,
        away_team,
        "승",
    )
    products["full_game_side"] = side[0]
    if side[1] is not None:
        directions["full_game_side"] = side[1]

    total_source = _find_product(direct_products, market, "full_game_total", "total")
    total = _total_product("full_game_total", total_source)
    products["full_game_total"] = total[0]
    if total[1] is not None:
        directions["full_game_total"] = total[1]

    handicap_source = _find_product(
        direct_products, market, "full_game_handicap", "handicap"
    )
    handicap = _handicap_product(handicap_source, home_team, away_team)
    products["full_game_handicap"] = handicap[0]
    if handicap[1] is not None:
        directions["full_game_handicap"] = handicap[1]

    first = _optional_mapping(baseball.get("first_five"), "first_five")
    first_home = _first_text(first.get("home_team"), default=home_team)
    first_away = _first_text(first.get("away_team"), default=away_team)
    first_source = _find_product(
        direct_products, market, "first_five_side", "first5_side"
    )
    first_side = _side_product(
        "first_five_side",
        first_source,
        _segment_probabilities(first, "first_five"),
        first_home,
        first_away,
        "5이닝 승",
    )
    products["first_five_side"] = first_side[0]
    if first_side[1] is not None:
        directions["first_five_side"] = first_side[1]

    first_total_source = _find_product(
        direct_products, market, "first_five_total", "first5_total"
    )
    first_total = _total_product("first_five_total", first_total_source)
    products["first_five_total"] = first_total[0]
    if first_total[1] is not None:
        directions["first_five_total"] = first_total[1]
    return products, directions


def _full_game_probabilities(baseball: Mapping) -> dict[str, float] | None:
    winner = _optional_mapping(baseball.get("winner_summary"), "winner_summary")
    full_game = _optional_mapping(baseball.get("full_game"), "full_game")
    for source, label in (
        (winner, "winner_summary"),
        (full_game, "full_game"),
        (baseball, "v2"),
    ):
        probabilities = _probability_fields(source, label)
        if probabilities is not None:
            return probabilities
    return None


def _segment_probabilities(segment: Mapping, label: str):
    if not segment:
        return None
    return _probability_fields(segment, label)


def _probability_fields(source: Mapping, label: str):
    names = (
        "home_win_probability",
        "away_win_probability",
        "tie_probability",
    )
    present = [name in source for name in names]
    if not any(present):
        return None
    if not all(present):
        raise ComparisonError(f"{label} must provide home, away, and tie probabilities")
    values = {
        "home": _probability(source[names[0]], f"{label}.{names[0]}"),
        "away": _probability(source[names[1]], f"{label}.{names[1]}"),
        "tie": _probability(source[names[2]], f"{label}.{names[2]}"),
    }
    _coherent_probability_total(values, label)
    return values


def _side_product(name, source, fallback_probabilities, home_team, away_team, suffix):
    reason = _unavailable_reason(source)
    if reason is not None:
        if fallback_probabilities is not None:
            return _unavailable_side(reason, fallback_probabilities), None
        return _unavailable(reason), None
    direct = _direct_side(source, name, home_team, away_team)
    probabilities = None
    if source is not None:
        raw = source.get("probabilities")
        if raw is not None:
            raw = _mapping(raw, f"{name}.probabilities")
            names = ("home", "away", "tie")
            if not all(key in raw for key in names):
                raise ComparisonError(f"{name}.probabilities must include home, away, and tie")
            probabilities = {
                key: _probability(raw[key], f"{name}.probabilities.{key}")
                for key in names
            }
            _coherent_probability_total(probabilities, name)
            home_team = _first_text(source.get("home_team"), default=home_team)
            away_team = _first_text(source.get("away_team"), default=away_team)
    probabilities = probabilities or fallback_probabilities
    if probabilities is None:
        if direct is None:
            return _unavailable("probabilities_unavailable"), None
        team, direction, selection_probability = direct
        if selection_probability < 0.5:
            raise ComparisonError(
                f"{name} direct probability must be at least 0.5"
            )
        if selection_probability == 0.5 and direction != "home":
            raise ComparisonError(
                f"{name} direct selection contradicts deterministic tie-break"
            )
        other = "away" if direction == "home" else "home"
        conditional = {
            direction: selection_probability,
            other: 1.0 - selection_probability,
        }
        raw_probabilities = None
    else:
        decisive = probabilities["home"] + probabilities["away"]
        if decisive <= 0.0:
            return _unavailable_side("no_decisive_probability", probabilities), None
        conditional = {
            "home": probabilities["home"] / decisive,
            "away": probabilities["away"] / decisive,
        }
        direction = "home" if conditional["home"] >= conditional["away"] else "away"
        team = home_team if direction == "home" else away_team
        raw_probabilities = dict(probabilities)
        if direct is not None:
            direct_team, direct_direction, direct_probability = direct
            if direct_direction != direction:
                raise ComparisonError(
                    f"{name} direct selection contradicts computed selection"
                )
            if not _within_probability_tolerance(
                direct_probability, conditional[direction]
            ):
                raise ComparisonError(
                    f"{name} direct probability contradicts computed probability"
                )
            team = direct_team
    product = {
        "available": True,
        "selection": f"{team} {suffix}",
        "selection_probability": conditional[direction],
        "probability_basis": "무승부 제외 표시 선택지 적중확률",
        "raw_probabilities": raw_probabilities,
        "conditional_probabilities": conditional,
        "team_id": team,
        "limitations": [],
    }
    return product, ("team", _team_key(team, home_team, away_team))


def _direct_side(source, name, home_team, away_team):
    if source is None:
        return None
    has_selection = "selection" in source
    has_probability = "probability" in source
    if has_selection != has_probability:
        raise ComparisonError(
            f"{name} direct side requires selection and probability"
        )
    if not has_selection:
        return None
    team = _v1_team(source["selection"], home_team, away_team, f"{name}.selection")
    direction = _team_key(team, home_team, away_team)
    probability = _probability(source["probability"], f"{name}.probability")
    return team, direction, probability


def _unavailable_side(reason, probabilities):
    product = _unavailable(reason)
    product.update(
        {
            "probability_basis": "무승부 제외 표시 선택지 적중확률",
            "raw_probabilities": dict(probabilities),
            "conditional_probabilities": None,
        }
    )
    return product


def _total_product(name: str, source: Mapping | None):
    if source is None:
        return _unavailable("threshold_product_unavailable"), None
    reason = _unavailable_reason(source)
    if reason is not None:
        return _unavailable(reason), None
    line = _nonnegative_number(source.get("line"), f"{name}.line")
    raw = source.get("probabilities")
    limitations: list[str] = []
    if raw is not None:
        raw = _mapping(raw, f"{name}.probabilities")
        if "under" not in raw or "over" not in raw:
            raise ComparisonError(f"{name}.probabilities must include under and over")
        probabilities = {
            "under": _probability(raw["under"], f"{name}.probabilities.under"),
            "over": _probability(raw["over"], f"{name}.probabilities.over"),
            "push": _probability(raw.get("push", 0.0), f"{name}.probabilities.push"),
        }
        _coherent_probability_total(probabilities, name)
        if probabilities["under"] == probabilities["over"]:
            direction = "under"
            limitations.append("equal_under_over_probability")
        else:
            direction = (
                "under"
                if probabilities["under"] > probabilities["over"]
                else "over"
            )
        selection_probability = probabilities[direction]
    else:
        direction = _total_direction(source.get("selection"), f"{name}.selection")
        selection_probability = _probability(
            source.get("probability"), f"{name}.probability"
        )
        probabilities = {
            "under": selection_probability if direction == "under" else None,
            "over": selection_probability if direction == "over" else None,
            "push": None,
        }
    korean = "언더" if direction == "under" else "오버"
    return {
        "available": True,
        "selection": f"{_format_number(line)} {korean}",
        "selection_probability": selection_probability,
        "probability_basis": "표시 선택지 적중확률",
        "line": line,
        "raw_probabilities": probabilities,
        "push_probability": probabilities["push"],
        "limitations": limitations,
    }, ("total", direction)


def _handicap_product(source: Mapping | None, home_team: str, away_team: str):
    if source is None:
        return _unavailable("threshold_product_unavailable"), None
    reason = _unavailable_reason(source)
    if reason is not None:
        return _unavailable(reason), None
    stated_team = _first_text(source.get("team_id"), source.get("selection"))
    if stated_team is None:
        raise ComparisonError("full_game_handicap requires a stated team")
    stated_team = _canonical_team(stated_team, home_team, away_team)
    line = _number(source.get("line"), "full_game_handicap.line")
    if line not in {-1.5, 1.5}:
        raise ComparisonError("full_game_handicap supports only exact +/-1.5 lines")
    raw = source.get("probabilities")
    no_cover = None
    if raw is not None:
        raw = _mapping(raw, "full_game_handicap.probabilities")
        cover = _probability(raw.get("cover"), "full_game_handicap.probabilities.cover")
        if "no_cover" in raw:
            no_cover = _probability(
                raw["no_cover"], "full_game_handicap.probabilities.no_cover"
            )
            _coherent_probability_total(
                {"cover": cover, "no_cover": no_cover}, "full_game_handicap"
            )
    else:
        cover = _probability(
            source.get("probability"), "full_game_handicap.probability"
        )
    displayed = source.get("displayed_selection")
    if displayed is not None:
        if no_cover is None:
            raise ComparisonError(
                "full_game_handicap displayed selection requires cover and no_cover"
            )
        selected_team, selected_line, selection_probability = (
            _explicit_handicap_selection(
                displayed,
                stated_team,
                line,
                cover,
                no_cover,
                home_team,
                away_team,
            )
        )
    elif cover >= 0.5:
        selected_team = stated_team
        selected_line = line
        selection_probability = cover
    else:
        selected_team = _opponent(stated_team, home_team, away_team)
        selected_line = -line
        selection_probability = 1.0 - cover
    return {
        "available": True,
        "selection": f"{selected_team} {_format_signed_line(selected_line)}",
        "selection_probability": selection_probability,
        "probability_basis": "표시 핸디캡 적중확률",
        "team_id": selected_team,
        "line": selected_line,
        "raw_team_id": stated_team,
        "raw_line": line,
        "raw_cover_probability": cover,
        "limitations": [],
    }, ("handicap", _team_key(selected_team, home_team, away_team), selected_line)


def _explicit_handicap_selection(
    value,
    stated_team,
    stated_line,
    cover,
    no_cover,
    home_team,
    away_team,
):
    displayed = _mapping(value, "full_game_handicap.displayed_selection")
    if set(displayed) != _DISPLAYED_HANDICAP_FIELDS:
        raise ComparisonError(
            "full_game_handicap.displayed_selection fields do not match contract"
        )
    selected_text = _first_text(displayed["team_id"])
    selected_team = _canonical_team(selected_text, home_team, away_team)
    selected_line = _number(
        displayed["line"], "full_game_handicap.displayed_selection.line"
    )
    selection_probability = _probability(
        displayed["selection_probability"],
        "full_game_handicap.displayed_selection.selection_probability",
    )
    if selection_probability < 0.5:
        raise ComparisonError(
            "full_game_handicap displayed probability must be at least 0.5"
        )

    if selected_team == stated_team:
        expected_line = stated_line
        selected_field = "cover"
    else:
        expected_line = -stated_line
        selected_field = "no_cover"
    if selected_line != expected_line:
        raise ComparisonError(
            "full_game_handicap displayed line contradicts displayed team"
        )
    if selection_probability == 0.5 and selected_team != stated_team:
        raise ComparisonError(
            "full_game_handicap displayed selection contradicts tie-break"
        )

    expected_public = {
        selected_field: selection_probability,
        "no_cover" if selected_field == "cover" else "cover": (
            1.0 - selection_probability
        ),
    }
    public = {"cover": cover, "no_cover": no_cover}
    if any(
        round(expected_public[field], 6) != public[field]
        for field in ("cover", "no_cover")
    ):
        raise ComparisonError(
            "full_game_handicap displayed probability contradicts public probabilities"
        )
    return selected_team, selected_line, selection_probability


def _find_product(direct: Mapping, market: Mapping, *names: str):
    market_products = market.get("products", {})
    if market_products is None:
        market_products = {}
    market_products = _mapping(market_products, "market_evaluation.products")
    authoritative_reason = _market_unavailability(market, names[0])
    for name in names:
        if name in market_products:
            product_label = f"market_evaluation.products.{name}"
            source = _product_source(
                market_products[name], product_label, market.get("status")
            )
            if authoritative_reason is not None:
                source[_UNAVAILABLE_REASON_KEY] = authoritative_reason
            return source
    if authoritative_reason is not None:
        return {_UNAVAILABLE_REASON_KEY: authoritative_reason}
    for name in names:
        if name in direct:
            product_label = f"v2.products.{name}"
            return _product_source(direct[name], product_label, None)
    return None


def _market_unavailability(market, product_name):
    if market.get("status") == "unavailable":
        return "market_status_unavailable"
    unavailable = _market_unavailable_products(market)
    if product_name in unavailable:
        return "market_product_unavailable"
    return None


def _market_unavailable_products(market: Mapping) -> dict[Any, str]:
    unavailable = market.get("unavailable_products", {})
    if unavailable is None:
        unavailable = {}
    unavailable = _mapping(unavailable, "market_evaluation.unavailable_products")

    normalized = {}
    for name, reason in unavailable.items():
        if type(name) is not str or name not in _KNOWN_MARKET_PRODUCT_IDS:
            raise ComparisonError(
                "market_evaluation.unavailable_products key must be an exact "
                "supported product ID"
            )
        label = f"market_evaluation.unavailable_products.{name}"
        if type(reason) is not str or not reason.strip():
            raise ComparisonError(f"{label} must be a non-empty string")
        normalized[name] = reason.strip()
    return normalized


def _product_source(value, label, container_status):
    source = dict(_mapping(value, label))
    reason = None
    if "eligible" in source:
        eligible = source["eligible"]
        if type(eligible) is not bool:
            raise ComparisonError(f"{label}.eligible must be boolean")
        if not eligible:
            reason = "product_ineligible"
    if "available" in source:
        available = source["available"]
        if type(available) is not bool:
            raise ComparisonError(f"{label}.available must be boolean")
        if not available:
            reason = reason or "product_marked_unavailable"
    status = _optional_status(source, label, _PRODUCT_STATUSES)
    if status == "unavailable":
        reason = reason or "product_status_unavailable"
    if container_status == "unavailable":
        reason = "market_status_unavailable"
    source.pop(_UNAVAILABLE_REASON_KEY, None)
    if reason is not None:
        source[_UNAVAILABLE_REASON_KEY] = reason
    return source


def _optional_status(source, label, allowed):
    if "status" not in source:
        return None
    status = source["status"]
    if type(status) is not str or status not in allowed:
        raise ComparisonError(f"{label}.status is unsupported")
    return status


def _unavailable_reason(source):
    if source is None:
        return None
    return source.get(_UNAVAILABLE_REASON_KEY)


def _apply_market_limitations(products: dict[str, dict[str, Any]], market: Mapping):
    blocks = market.get("priority_blocks", [])
    if blocks is None:
        blocks = []
    if not isinstance(blocks, list):
        raise ComparisonError("market_evaluation.priority_blocks must be a list")
    for index, block_value in enumerate(blocks):
        block = _mapping(block_value, f"priority_blocks[{index}]")
        reason = block.get("reason")
        if type(reason) is not str or not reason:
            raise ComparisonError(f"priority_blocks[{index}].reason must be text")
        blocked_products = _block_products(block)
        if not blocked_products:
            raise ComparisonError(
                f"priority_blocks[{index}] does not identify a supported product"
            )
        for product_name in blocked_products:
            if not _block_matches_product(block, products[product_name]):
                continue
            if reason not in products[product_name]["limitations"]:
                products[product_name]["limitations"].append(reason)
            if not (
                product_name == "first_five_total"
                and reason == FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON
            ):
                products[product_name]["_diagnostic_blocked"] = True

    unavailable = _market_unavailable_products(market)
    for name, reason in unavailable.items():
        if name in products and not products[name]["available"]:
            products[name]["limitations"].append(reason)


def _apply_first_five_total_quarantine(products, *, cleared=False):
    if cleared:
        return
    product = products.get("first_five_total")
    if not isinstance(product, Mapping) or product.get("available") is not True:
        return
    limitations = product["limitations"]
    if FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON not in limitations:
        limitations.append(FIRST_FIVE_TOTAL_CALIBRATION_PENDING_REASON)


def _block_products(block: Mapping) -> list[str]:
    product = block.get("product")
    kind = block.get("kind")
    if product is not None and type(product) is not str:
        raise ComparisonError("priority block product must be text")
    if kind is not None and type(kind) is not str:
        raise ComparisonError("priority block kind must be text")

    segment = block.get("segment")
    if "segment" in block and (
        type(segment) is not str or segment not in _SUPPORTED_SEGMENTS
    ):
        raise ComparisonError("priority block segment is unsupported")

    target = None
    if product is not None:
        if product not in _PRODUCT_ORDER:
            raise ComparisonError("priority block product is unsupported")
        target = product
        if kind is not None and kind not in {product, _PRODUCT_KIND[product]}:
            raise ComparisonError("priority block product and kind disagree")
    elif kind in _PRODUCT_ORDER:
        target = kind
    elif kind in {"side", "total", "handicap"}:
        effective_segment = segment or "full_game"
        if kind == "handicap" and effective_segment == "first_five":
            raise ComparisonError(
                "first-five handicap priority blocks are unsupported"
            )
        target = {
            ("side", "full_game"): "full_game_side",
            ("side", "first_five"): "first_five_side",
            ("total", "full_game"): "full_game_total",
            ("total", "first_five"): "first_five_total",
            ("handicap", "full_game"): "full_game_handicap",
        }[(kind, effective_segment)]
    else:
        return []

    expected_segment = (
        "first_five" if target.startswith("first_five") else "full_game"
    )
    if segment is not None and segment != expected_segment:
        raise ComparisonError("priority block segment contradicts its product")
    return [target]


def _block_matches_product(block: Mapping, product: Mapping) -> bool:
    team_id = block.get("team_id")
    if team_id is not None and str(product.get("team_id", "")).casefold() != str(
        team_id
    ).casefold():
        return False
    line = block.get("line")
    if line is not None:
        product_line = product.get("line")
        if not isinstance(product_line, (int, float)) or isinstance(
            product_line, bool
        ):
            return False
        if float(product_line) != float(line):
            return False
    direction = block.get("direction")
    if direction is not None:
        selection = str(product.get("selection", "")).casefold()
        if direction == "under" and not selection.endswith(("언더", "under")):
            return False
        if direction == "over" and not selection.endswith(("오버", "over")):
            return False
    return True


def _diagnostic_priority(products: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    candidates = []
    for order, name in enumerate(_PRODUCT_ORDER):
        product = products[name]
        if not product["available"] or product.get("_diagnostic_blocked", False):
            continue
        candidates.append(
            {
                "product": name,
                "kind": _PRODUCT_KIND[name],
                "selection": product["selection"],
                "selection_probability": product["selection_probability"],
                "team_id": product.get("team_id"),
                "_order": order,
            }
        )
    _remove_opposite_exposures(candidates, products)
    candidates.sort(key=lambda row: (-row["selection_probability"], row["_order"]))
    for row in candidates:
        row.pop("_order")
        if row["team_id"] is None:
            row.pop("team_id")
    return candidates


def _remove_opposite_exposures(candidates, products):
    by_product = {row["product"]: row for row in candidates}
    side = by_product.get("full_game_side")
    handicap = by_product.get("full_game_handicap")
    if side is None or handicap is None:
        return
    if side["team_id"].casefold() == handicap["team_id"].casefold():
        return
    higher = min(
        (side, handicap),
        key=lambda row: (-row["selection_probability"], row["_order"]),
    )
    lower = handicap if higher is side else side
    candidates.remove(lower)
    products[lower["product"]]["limitations"].append("opposite_side_conflict")


def _v1_priorities(v1, home_team, away_team):
    if v1 is None:
        return [], {}
    source = v1.get("categorical", v1)
    source = _mapping(source, "v1.categorical")
    priorities = []
    directions = {}
    for key, value in source.items():
        normalized_key = str(key).casefold()
        if normalized_key == "side":
            team = _v1_team(value, home_team, away_team, "v1.side")
            direction = ("team", _team_key(team, home_team, away_team))
            _append_v1(
                priorities, directions, "full_game_side", f"{team} 승", direction
            )
        elif normalized_key in {"run_line", "handicap"}:
            is_split_handicap = (
                normalized_key == "handicap"
                and "handicap_side" in source
                and not isinstance(value, Mapping)
            )
            if is_split_handicap:
                team = _v1_team(
                    source["handicap_side"],
                    home_team,
                    away_team,
                    "v1.handicap_side",
                )
                line = _number(value, "v1.handicap")
            else:
                item = _mapping(value, f"v1.{key}")
                team = _v1_team(
                    item.get("team_id", item.get("selection")),
                    home_team,
                    away_team,
                    f"v1.{key}.team_id",
                )
                line = _number(item.get("line"), f"v1.{key}.line")
            if line not in {-1.5, 1.5}:
                raise ComparisonError("V1 handicap supports only exact +/-1.5 lines")
            direction = (
                "handicap",
                _team_key(team, home_team, away_team),
                line,
            )
            _append_v1(
                priorities,
                directions,
                "full_game_handicap",
                f"{team} {_format_signed_line(line)}",
                direction,
            )
        elif normalized_key == "first_five":
            team = _v1_team(value, home_team, away_team, "v1.first_five")
            direction = ("team", _team_key(team, home_team, away_team))
            _append_v1(
                priorities,
                directions,
                "first_five_side",
                f"{team} 5이닝 승",
                direction,
            )
        elif normalized_key == "totals":
            totals = _mapping(value, "v1.totals")
            for segment, direction_value in totals.items():
                product = _v1_total_product(segment)
                if product is None:
                    continue
                direction = _total_direction(direction_value, f"v1.totals.{segment}")
                selection = "언더" if direction == "under" else "오버"
                _append_v1(
                    priorities,
                    directions,
                    product,
                    selection,
                    ("total", direction),
                )
        elif normalized_key in {"total", "full_game_total", "first_five_total"}:
            product = (
                "first_five_total"
                if normalized_key == "first_five_total"
                else "full_game_total"
            )
            direction = _total_direction(value, f"v1.{key}")
            selection = "언더" if direction == "under" else "오버"
            _append_v1(
                priorities,
                directions,
                product,
                selection,
                ("total", direction),
            )
    return priorities, directions


def _append_v1(priorities, directions, product, selection, direction):
    if product in directions:
        raise ComparisonError(f"V1 contains duplicate {product} selections")
    directions[product] = direction
    priorities.append({"product": product, "selection": selection})


def _v1_total_product(value: Any):
    key = str(value).casefold().replace("-", "_").replace(" ", "_")
    if key in {"full_game", "full", "game"}:
        return "full_game_total"
    if key in {"first_five", "first5", "first_5", "f5"}:
        return "first_five_total"
    return None


def _agreement(v1_direction, v2_direction):
    if v1_direction is None or v2_direction is None:
        return "unavailable"
    return "agree" if v1_direction == v2_direction else "disagree"


def _expected_scores(baseball: Mapping):
    score = _optional_mapping(baseball.get("score_summary"), "score_summary")
    full = _optional_mapping(baseball.get("full_game"), "full_game")
    first = _optional_mapping(baseball.get("first_five"), "first_five")
    return {
        "full_game": {
            "home": _optional_nonnegative_number(
                _first_value(
                    baseball.get("home_expected_runs"),
                    _nested_value(score, "home", "mean"),
                    _nested_value(full, "home", "mean"),
                ),
                "expected_scores.full_game.home",
            ),
            "away": _optional_nonnegative_number(
                _first_value(
                    baseball.get("away_expected_runs"),
                    _nested_value(score, "away", "mean"),
                    _nested_value(full, "away", "mean"),
                ),
                "expected_scores.full_game.away",
            ),
        },
        "first_five": {
            "home": _optional_nonnegative_number(
                _nested_value(first, "home", "mean"),
                "expected_scores.first_five.home",
            ),
            "away": _optional_nonnegative_number(
                _nested_value(first, "away", "mean"),
                "expected_scores.first_five.away",
            ),
        },
    }


def _unavailable(reason: str):
    return {
        "available": False,
        "selection": None,
        "selection_probability": None,
        "limitations": [reason],
    }


def _mapping(value: Any, label: str) -> Mapping:
    if not isinstance(value, Mapping):
        raise ComparisonError(f"{label} must be an object")
    try:
        return dict(value)
    except Exception as error:
        raise ComparisonError(f"{label} cannot be materialized") from error


def _optional_mapping(value: Any, label: str) -> Mapping:
    if value is None:
        return {}
    return _mapping(value, label)


def _number(value: Any, label: str) -> float:
    if type(value) not in (int, float):
        raise ComparisonError(f"{label} must be numeric")
    try:
        result = float(value)
    except (OverflowError, TypeError, ValueError) as error:
        raise ComparisonError(f"{label} must be finite") from error
    if not math.isfinite(result):
        raise ComparisonError(f"{label} must be finite")
    return result


def _nonnegative_number(value: Any, label: str):
    result = _number(value, label)
    if result < 0:
        raise ComparisonError(f"{label} must be nonnegative")
    return result


def _optional_nonnegative_number(value: Any, label: str):
    if value is None:
        return None
    return _nonnegative_number(value, label)


def _probability(value: Any, label: str):
    result = _number(value, label)
    if not 0.0 <= result <= 1.0:
        raise ComparisonError(f"{label} must be between 0 and 1")
    return result


def _coherent_probability_total(values: Mapping[str, float], label: str):
    if not _within_probability_tolerance(sum(values.values()), 1.0):
        raise ComparisonError(f"{label} probabilities must sum to 1")


def _within_probability_tolerance(left: float, right: float):
    return abs(left - right) <= (
        _PROBABILITY_TOLERANCE + _FLOAT_ROUNDOFF_CUSHION
    )


def _first_text(*values, default=None):
    for value in values:
        if value is None:
            continue
        if type(value) is not str or not value.strip():
            raise ComparisonError("team IDs must be non-empty text")
        return value.strip()
    return default


def _first_value(*values):
    return next((value for value in values if value is not None), None)


def _nested_value(source: Mapping, outer: str, inner: str):
    value = source.get(outer)
    if value is None:
        return None
    return _mapping(value, f"{outer}").get(inner)


def _canonical_team(value: str, home_team: str, away_team: str):
    key = _team_key(value, home_team, away_team)
    if key == "home":
        return home_team
    if key == "away":
        return away_team
    raise ComparisonError(f"team {value!r} does not match the game")


def _v1_team(value: Any, home_team: str, away_team: str, label: str):
    if type(value) is not str or not value.strip():
        raise ComparisonError(f"{label} must be a team selection")
    cleaned = value.strip()
    for suffix in ("5이닝 승", "승", " win"):
        if cleaned.casefold().endswith(suffix.casefold()):
            cleaned = cleaned[: -len(suffix)].strip()
    return _canonical_team(cleaned, home_team, away_team)


def _team_key(value: str, home_team: str, away_team: str):
    cleaned = value.strip().casefold()
    if cleaned in {"home", home_team.casefold()}:
        return "home"
    if cleaned in {"away", away_team.casefold()}:
        return "away"
    return cleaned


def _opponent(team: str, home_team: str, away_team: str):
    key = _team_key(team, home_team, away_team)
    if key == "home":
        return away_team
    if key == "away":
        return home_team
    raise ComparisonError(f"team {team!r} does not match the game")


def _total_direction(value: Any, label: str):
    if type(value) is not str:
        raise ComparisonError(f"{label} must be under or over")
    cleaned = value.strip().casefold()
    if cleaned in {"under", "u", "언더"}:
        return "under"
    if cleaned in {"over", "o", "오버"}:
        return "over"
    raise ComparisonError(f"{label} must be under or over")


def _format_number(value: float):
    return f"{value:g}"


def _format_signed_line(value: float):
    return f"{value:+.1f}"


__all__ = ["ComparisonError", "compare_v1_v2"]
