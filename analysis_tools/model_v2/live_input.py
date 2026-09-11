"""Validated compilation of live V2 baseball projection inputs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import os
from pathlib import Path, PurePosixPath
import re
from types import MappingProxyType
from typing import Any
import unicodedata

from pydantic import ValidationError

from .bullpen import fit_bullpen_model, normalize_reliever_role, project_bullpen
from .context import GameContextInput, project_game_context
from .features import build_recency_features, canonical_recency_label
from .handoff_residual import HandoffEvidenceError, compile_handoff_evidence
from .live_sources import (
    LiveSourceBundle,
    LiveSourceError,
    _MaterializationError,
    _mapping_items,
)
from .offense import _DEFAULT_LEAGUE, _RATE_FIELDS, project_lineup
from .run_conversion_support import (
    RUN_CONVERSION_MODEL_NEUTRAL_PRIORS,
    build_run_conversion_gate,
    load_run_conversion_support,
)
from .sources import canonical_json_hash
from .starter import StarterProjectionError, project_live_starter
from .simulation import (
    build_compiled_offense_lineage,
    validate_compiled_offense_lineage,
)


_LINEUP_SIZE = 9
_EWMA_HALF_LIFE_DAYS = 14.0
_KST_OFFSET = timedelta(hours=9)
_SOURCE_KINDS = frozenset(
    {
        "baseball_evidence",
        "game_context",
        "market_thresholds",
        "visual_response",
    }
)
_BUNDLE_SCHEMAS = {
    "baseball-evidence": "baseball-evidence-bundle.v1",
    "context": "game-context-bundle.v1",
    "market": "market-thresholds-bundle.v1",
    "visual": "visual-response-bundle.v1",
}
_FRESHNESS_FIELDS = frozenset(
    {"as_of", "generated_at", "captured_at", "updated_at", "effective_date"}
)
_MAX_COMPONENT_TIMESTAMP_DEPTH = 64
_MAX_BULLPEN_COUNT = 1_000_000
_CONTEXT_SOURCE_TIMESTAMPS_PATH = "/game_context/context/source_timestamps"
_CONTEXT_PARK_FACTOR_PATH = "/game_context/context/park_factor"
_LINEUP_REPORT_FIELDS = ("slot", "player_id", "name", "position")
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_GAME_ID = re.compile(
    r"^(?:[A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9._:-]{0,126}[A-Za-z0-9])$"
)
_SYNTHETIC_MINIMUM_CLASSIFICATION = "synthetic-minimum-v1"
_SYNTHETIC_MINIMUM_LIMITATIONS = (
    "fixture_contract_only",
    "not_historical_player_statistics",
)
_MAX_FIRST_FIVE_CALIBRATION_BYTES = 1024 * 1024
_MATERIALIZATION_STATE: ContextVar[dict[str, Any] | None] = ContextVar(
    "live_input_materialization_state", default=None
)


class LiveInputError(ValueError):
    """Raised when live projection inputs cannot be compiled safely."""


@dataclass(frozen=True)
class CompiledComponent:
    simulation: dict[str, Any]
    detail: dict[str, Any]
    quality_flags: tuple[str, ...]
    confidence: float

    def __post_init__(self):
        confidence = _rate(self.confidence, "confidence")
        object.__setattr__(self, "simulation", deepcopy(self.simulation))
        object.__setattr__(self, "detail", deepcopy(self.detail))
        object.__setattr__(self, "quality_flags", tuple(self.quality_flags))
        object.__setattr__(self, "confidence", confidence)


@dataclass(frozen=True)
class CompiledLiveGame:
    baseball_input: Mapping[str, Any]
    thresholds: Mapping[str, Any] | None
    priority_context: Mapping[str, Any]
    fitted_provenance: Mapping[str, str]
    source_hashes: tuple[str, ...]
    source_timestamps: Mapping[str, Any]
    quality: Mapping[str, Any]
    data_quality: Mapping[str, Any]
    response_detail: Mapping[str, Any]
    prospective_eligible: bool

    def __post_init__(self):
        object.__setattr__(self, "baseball_input", _freeze_contract(self.baseball_input))
        object.__setattr__(
            self,
            "thresholds",
            None if self.thresholds is None else _freeze_contract(self.thresholds),
        )
        object.__setattr__(
            self, "priority_context", _freeze_contract(self.priority_context)
        )
        object.__setattr__(
            self, "fitted_provenance", _freeze_contract(self.fitted_provenance)
        )
        object.__setattr__(self, "source_hashes", tuple(self.source_hashes))
        object.__setattr__(
            self, "source_timestamps", _freeze_contract(self.source_timestamps)
        )
        object.__setattr__(self, "quality", _freeze_contract(self.quality))
        object.__setattr__(
            self, "data_quality", _freeze_contract(self.data_quality)
        )
        object.__setattr__(
            self, "response_detail", _freeze_contract(self.response_detail)
        )
        object.__setattr__(
            self, "prospective_eligible", bool(self.prospective_eligible)
        )


def compile_bullpen(
    team_profile: Mapping[str, Any],
    starter_projection: Any,
    priors: Any,
    live_config: Any,
    *,
    scheduled_first_pitch: datetime | str | None = None,
) -> CompiledComponent:
    """Compile stable bullpen roles and current workload into run inputs."""

    try:
        profile = _materialize_live_value(team_profile)
        config = _materialize_live_value(live_config)
    except _MaterializationError as error:
        raise LiveInputError(
            f"could not materialize live bullpen input: {error}"
        ) from error
    return _compile_bullpen(
        profile,
        starter_projection,
        priors,
        config,
        scheduled_first_pitch=scheduled_first_pitch,
    )


def _compile_bullpen(
    profile: Any,
    starter_projection: Any,
    priors: Any,
    config: Any,
    *,
    scheduled_first_pitch: datetime | str | None = None,
) -> CompiledComponent:
    adapted = _adapt_bullpen_profile(profile)
    labels = _prior_family(priors, "bullpen-segment")
    innings = _positive_number(
        labels.get("innings"), "bullpen-segment innings"
    )
    runs = _finite_number(labels.get("runs"), "bullpen-segment runs")
    if runs < 0:
        raise LiveInputError("bullpen-segment runs must be nonnegative")
    expected_outs = _finite_number(
        getattr(starter_projection, "expected_outs", None),
        "starter_projection expected_outs",
    )
    if not 0.0 <= expected_outs <= 27.0:
        raise LiveInputError(
            "starter_projection expected_outs must be between 0 and 27"
        )

    model = fit_bullpen_model([adapted])
    projection = project_bullpen(
        model,
        adapted,
        starter_exit={
            "before_5": _projection_rate(starter_projection, "exit_before_5"),
            "before_6": _projection_rate(starter_projection, "exit_before_6"),
            "before_7": _projection_rate(starter_projection, "exit_before_6"),
        },
    )
    weight = _config_number(
        config,
        ("bullpen_quality_run_weight",),
        "bullpen_quality_run_weight",
        nonnegative=True,
    )
    bridge_innings = _config_number(
        config,
        ("bullpen_bridge_innings",),
        "bullpen_bridge_innings",
        positive=True,
    )
    late_innings = _config_number(
        config,
        ("bullpen_late_innings",),
        "bullpen_late_innings",
        positive=True,
    )
    league_runs_per_inning = runs / innings
    bridge_factor = (
        1.0
        + projection.team_penalty
        - (projection.bridge_quality - 0.5) * weight
    )
    late_factor = (
        1.0
        + projection.team_penalty
        - (projection.late_quality - 0.5) * weight
    )
    late_tail_risk = _bounded(projection.low_leverage_exposure)
    late_tail_variance_weight = _bullpen_late_tail_variance_weight(config)
    simulation = {
        "bridge_runs": max(
            0.0, league_runs_per_inning * bridge_innings * bridge_factor
        ),
        "late_runs": max(
            0.0, league_runs_per_inning * late_innings * late_factor
        ),
        "uncertainty": projection.uncertainty,
        "late_tail_risk": late_tail_risk,
        "late_tail_sigma": late_tail_variance_weight * late_tail_risk,
        "entry_band": entry_band_from_outs(expected_outs),
    }
    if not all(
        math.isfinite(float(simulation[name]))
        for name in (
            "bridge_runs",
            "late_runs",
            "uncertainty",
            "late_tail_risk",
            "late_tail_sigma",
        )
    ):
        raise LiveInputError("compiled bullpen simulation must be finite")
    handoff_priors = {
        "tier_appearance_probability": projection.tier_appearance_probability,
    }
    for name in (
        "league_inherited_runner_score_rate",
        "inherited_runner_prior_strength",
        "prior_candidate_availability",
        "prior_candidate_quality",
    ):
        value = getattr(priors, name, None)
        if value is not None:
            handoff_priors[name] = value
    try:
        handoff_cluster = compile_handoff_evidence(
            {
                "team_id": adapted["team_id"],
                "expected_outs": expected_outs,
                "scheduled_first_pitch": scheduled_first_pitch,
            },
            profile,
            handoff_priors,
        )
    except HandoffEvidenceError as error:
        raise LiveInputError(f"invalid bullpen handoff evidence: {error}") from error
    handoff_cluster["evidence"]["base_bridge_mean_runs"] = simulation["bridge_runs"]
    handoff_cluster["evidence"]["base_bridge_uncertainty"] = simulation["uncertainty"]
    simulation["handoff_cluster"] = handoff_cluster
    return CompiledComponent(
        simulation=simulation,
        detail=projection.to_dict(),
        quality_flags=(),
        confidence=_bounded(1.0 - projection.uncertainty),
    )


def entry_band_from_outs(expected_outs: float) -> str:
    outs = _finite_number(expected_outs, "expected_outs")
    if not 0.0 <= outs <= 27.0:
        raise LiveInputError("expected_outs must be between 0 and 27")
    if outs < 15.0:
        return "early"
    if outs <= 18.0:
        return "normal"
    return "late"


def compile_context(
    raw_context: Mapping[str, Any] | None,
    first_pitch: datetime | str,
    live_config: Any,
) -> CompiledComponent:
    """Compile game environment evidence without inventing missing values."""

    pitch = _kst_datetime(first_pitch, "first_pitch")
    try:
        config = _materialize_live_value(live_config)
        materialized_context = (
            None
            if raw_context is None
            else _materialize_live_value(raw_context)
        )
    except _MaterializationError as error:
        raise LiveInputError(
            f"could not materialize live context input: {error}"
        ) from error

    if raw_context is None:
        payload: dict[str, Any] = {
            "venue_id": "unknown",
            "roof_state": "unknown",
            "first_pitch": pitch,
        }
    else:
        payload = materialized_context
        if not isinstance(payload, Mapping):
            raise LiveInputError("raw_context must be a mapping or None")
        payload = dict(payload)
        supplied_pitch = payload.get(
            "first_pitch", payload.get("scheduled_first_pitch")
        )
        if supplied_pitch is not None and _kst_datetime(
            supplied_pitch, "context first_pitch"
        ) != pitch:
            raise LiveInputError("context first_pitch does not match game")
        payload.pop("scheduled_first_pitch", None)
        payload["first_pitch"] = pitch

    try:
        context_input = GameContextInput.model_validate(payload)
    except ValidationError as error:
        raise LiveInputError(f"invalid live context input: {error}") from error

    projection = project_game_context(
        context_input,
        base_confidence=_config_number(
            config,
            ("context_base_confidence",),
            "context_base_confidence",
            nonnegative=True,
        ),
    )
    detail = projection.to_dict()
    simulation = {
        "traffic_multiplier": projection.traffic_multiplier,
        "damage_multiplier": math.fsum(
            (
                projection.xbh_multiplier,
                projection.hr_multiplier,
                projection.runner_conversion_multiplier,
            )
        )
        / 3.0,
        "uncertainty": projection.uncertainty,
    }
    if not all(math.isfinite(float(value)) for value in simulation.values()):
        raise LiveInputError("compiled context simulation must be finite")
    return CompiledComponent(
        simulation=simulation,
        detail=detail,
        quality_flags=projection.uncertainty_flags,
        confidence=_bounded(
            projection.confidence * (1.0 - projection.uncertainty)
        ),
    )


def compile_live_game(
    game: Mapping[str, Any],
    bundle: LiveSourceBundle,
    priors: Any,
    config: Any,
    mode: str,
    *,
    live_artifact_version: str | None = None,
) -> CompiledLiveGame:
    """Compile one final snapshot into isolated baseball and market inputs."""

    if live_artifact_version not in {None, "v1", "v2"}:
        raise LiveInputError("live_artifact_version must be v1 or v2")
    try:
        return _compile_live_game(
            game,
            bundle,
            priors,
            config,
            mode,
            live_artifact_version=live_artifact_version,
        )
    except LiveInputError:
        raise
    except (LiveSourceError, StarterProjectionError) as error:
        raise LiveInputError(f"invalid live game input: {error}") from error


def _materialize_requested_game(game: Mapping[str, Any]) -> Any:
    try:
        return _materialize_live_value(game)
    except _MaterializationError as error:
        raise LiveInputError(
            f"could not materialize requested game: {error}"
        ) from error


def _source_reference(
    bundle: LiveSourceBundle, source_id: str
):
    try:
        return bundle.reference(source_id)
    except LiveSourceError:
        raise
    except _MaterializationError as error:
        raise LiveInputError(
            f"could not validate source reference: {error}"
        ) from error


def _source_payload(
    bundle: LiveSourceBundle, source_id: str
) -> dict[str, Any]:
    try:
        return bundle.payload(source_id)
    except LiveSourceError:
        raise
    except _MaterializationError as error:
        raise LiveInputError(
            f"could not materialize source payload: {error}"
        ) from error


@contextmanager
def _source_lane_context(source_id: str, lane: str):
    try:
        yield
    except LiveInputError as error:
        if str(error).startswith("source_id="):
            raise
        raise LiveInputError(
            f"source_id={source_id}; lane={lane}; {error}"
        ) from error
    except (LiveSourceError, StarterProjectionError) as error:
        raise LiveInputError(
            f"source_id={source_id}; lane={lane}; {error}"
        ) from error


def _compile_live_game(
    requested_game: Mapping[str, Any],
    bundle: LiveSourceBundle,
    priors: Any,
    config: Any,
    mode: str,
    *,
    live_artifact_version: str | None,
) -> CompiledLiveGame:
    if mode not in {"prospective", "replay"}:
        raise LiveInputError("mode must be prospective or replay")
    if not isinstance(bundle, LiveSourceBundle):
        raise LiveInputError("bundle must be a LiveSourceBundle")
    requested = _materialize_requested_game(requested_game)
    if not isinstance(requested, Mapping):
        raise LiveInputError("game must be a mapping")
    game_id = _required_text(requested, "game_id", "game")
    source_data_quality = {}

    final_source_id = bundle.manifest.final_snapshot_source_id
    with _source_lane_context(final_source_id, "final_snapshot"):
        final_reference = _source_reference(bundle, final_source_id)
        final_payload = _source_payload(bundle, final_source_id)
        snapshot, final_game_ids = _snapshot_game(final_payload, game_id)
        _validate_requested_game(requested, snapshot, bundle, final_reference)
        first_pitch = _kst_datetime(
            snapshot.get("scheduled_first_pitch"), "scheduled_first_pitch"
        )
        source_data_quality["final_snapshot"] = _source_data_quality(
            final_payload,
            final_source_id,
            "final snapshot",
        )

        referenced_ids = snapshot.get("referenced_source_ids", ())
        if not isinstance(referenced_ids, Sequence) or isinstance(
            referenced_ids, (str, bytes, bytearray)
        ):
            raise LiveInputError("referenced_source_ids must be a sequence")
        if any(
            type(source_id) is not str or not source_id
            for source_id in referenced_ids
        ):
            raise LiveInputError("referenced_source_ids must contain source IDs")
        if len(set(referenced_ids)) != len(referenced_ids):
            raise LiveInputError("referenced_source_ids must be unique")

    source_ids = (final_source_id, *tuple(referenced_ids))
    references = {final_source_id: final_reference}
    for source_id in referenced_ids:
        with _source_lane_context(source_id, "source_reference"):
            references[source_id] = _source_reference(bundle, source_id)
    for source_id, reference in references.items():
        with _source_lane_context(source_id, reference.kind):
            if reference.game_id is not None and reference.game_id != game_id:
                raise LiveInputError(
                    "source game identity does not match requested game"
                )
    payloads = {}
    for source_id in source_ids:
        with _source_lane_context(source_id, references[source_id].kind):
            payloads[source_id] = _source_payload(bundle, source_id)
    lanes = _source_lanes(tuple(referenced_ids), references)
    evidence_source_id = lanes["baseball_evidence"]
    with _source_lane_context(evidence_source_id, "baseball_evidence"):
        evidence_source_payload = payloads[evidence_source_id]
        baseball_evidence = _lane_game_payload(
            evidence_source_payload,
            game_id,
            "baseball-evidence",
            final_game_ids,
        )
        _validate_evidence_game(baseball_evidence, snapshot)
        source_data_quality["baseball_evidence"] = _source_data_quality(
            evidence_source_payload,
            evidence_source_id,
            "baseball-evidence",
        )
    evidence = baseball_evidence
    context_source_id = lanes["game_context"]
    context_payload = None
    if context_source_id is not None:
        with _source_lane_context(context_source_id, "game_context"):
            context_payload = _lane_game_payload(
                payloads[context_source_id],
                game_id,
                "context",
                final_game_ids,
            )
            _validate_lane_game(context_payload, snapshot, "context")
            source_data_quality["game_context"] = _source_data_quality(
                payloads[context_source_id],
                context_source_id,
                "context",
            )
    market_source_id = lanes["market_thresholds"]
    market_payload = None
    if market_source_id is not None:
        with _source_lane_context(market_source_id, "market_thresholds"):
            market_payload = _lane_game_payload(
                payloads[market_source_id],
                game_id,
                "market",
                final_game_ids,
            )
            _validate_lane_game(market_payload, snapshot, "market")
            source_data_quality["market_thresholds"] = _source_data_quality(
                payloads[market_source_id],
                market_source_id,
                "market",
            )
    visual_source_id = lanes["visual_response"]
    visual_payload = None
    if visual_source_id is not None:
        with _source_lane_context(visual_source_id, "visual_response"):
            visual_payload = _lane_game_payload(
                payloads[visual_source_id],
                game_id,
                "visual",
                final_game_ids,
            )
            _validate_lane_game(visual_payload, snapshot, "visual")
            source_data_quality["visual_response"] = _source_data_quality(
                payloads[visual_source_id],
                visual_source_id,
                "visual",
            )
            evidence = _merge_visual_evidence(
                evidence, visual_payload, snapshot
            )
    data_quality = _aggregate_source_data_quality(source_data_quality)
    source_timestamps: dict[str, Any] = {
        "manifest": {"generated_at": bundle.manifest.generated_at.isoformat()},
        "sources": {
            source_id: {"captured_at": references[source_id].captured_at.isoformat()}
            for source_id in sorted(references)
        },
        "snapshot": {},
    }
    if snapshot.get("source_captured_at") is not None:
        source_timestamps["snapshot"]["source_captured_at"] = (
            _kst_datetime(
                snapshot.get("source_captured_at"), "source_captured_at"
            ).isoformat()
        )
    if mode == "prospective":
        _validate_prospective_times(
            snapshot,
            bundle.manifest.generated_at,
            references,
            first_pitch,
            final_source_id,
        )

    away_team = _required_text(snapshot, "away_team_id", "game")
    home_team = _required_text(snapshot, "home_team_id", "game")
    if away_team == home_team:
        raise LiveInputError("home and away team identity must differ")
    with _source_lane_context(evidence_source_id, "baseball_evidence"):
        away_evidence = _team_evidence(evidence, "away", away_team)
        home_evidence = _team_evidence(evidence, "home", home_team)
        away_lineup = _resolve_lineup(
            snapshot.get("away_lineup"), away_evidence, away_team
        )
        home_lineup = _resolve_lineup(
            snapshot.get("home_lineup"), home_evidence, home_team
        )
        away_starter_profile = _resolve_starter_profile(
            snapshot.get("away_starter"), away_evidence, away_team
        )
        home_starter_profile = _resolve_starter_profile(
            snapshot.get("home_starter"), home_evidence, home_team
        )
        _validate_global_player_ids(
            away_lineup,
            home_lineup,
            away_starter_profile,
            home_starter_profile,
        )
    if mode == "prospective":
        with _source_lane_context(final_source_id, "final_snapshot"):
            _require_final_lineup(snapshot.get("away_lineup"), "away")
            _require_final_lineup(snapshot.get("home_lineup"), "home")

    raw_context = (
        context_payload.get("context") if context_payload is not None else None
    )
    component_source_contexts = {
        "/final_snapshot": (final_source_id, "final_snapshot"),
        "/baseball_evidence": (evidence_source_id, "baseball_evidence"),
    }
    for path, source_id, lane in (
        ("/visual_response", visual_source_id, "visual_response"),
        ("/game_context", context_source_id, "game_context"),
        ("/market_thresholds", market_source_id, "market_thresholds"),
    ):
        if source_id is not None:
            component_source_contexts[path] = (source_id, lane)
    component_timestamps = _component_timestamps(
        snapshot,
        baseball_evidence,
        visual_payload,
        context_payload,
        market_payload,
        first_pitch,
        mode,
        component_source_contexts,
    )
    source_timestamps["components"] = component_timestamps

    live_config = _live_config(config)
    with _source_lane_context(evidence_source_id, "baseball_evidence"):
        away_offense = compile_offense(
            away_lineup,
            away_evidence["hitters"],
            away_evidence.get("visual", {}),
            away_evidence.get("batting_cycle"),
            priors,
            live_config,
        )
        home_offense = compile_offense(
            home_lineup,
            home_evidence["hitters"],
            home_evidence.get("visual", {}),
            home_evidence.get("batting_cycle"),
            priors,
            live_config,
        )
    prior_strength = _positive_number(
        getattr(priors, "response_prior_strength", None),
        "response_prior_strength",
    )
    starter_priors = _prior_family(priors, "starter-appearance")
    pitcher_only_ratio_bounds = getattr(
        priors, "pitcher_only_ratio_bounds", None
    )
    pitcher_only_ratio_bounds_status = getattr(
        priors, "pitcher_only_ratio_bounds_status", "legacy_neutral"
    )
    with _source_lane_context(evidence_source_id, "baseball_evidence"):
        away_starter = project_live_starter(
            away_starter_profile,
            starter_priors,
            prior_strength,
            home_offense.detail["starter_opponent_baseline"],
            pitcher_only_ratio_bounds=pitcher_only_ratio_bounds,
        )
        home_starter = project_live_starter(
            home_starter_profile,
            starter_priors,
            prior_strength,
            away_offense.detail["starter_opponent_baseline"],
            pitcher_only_ratio_bounds=pitcher_only_ratio_bounds,
        )
        away_bullpen = compile_bullpen(
            away_evidence["bullpen"],
            away_starter,
            priors,
            live_config,
            scheduled_first_pitch=first_pitch,
        )
        home_bullpen = compile_bullpen(
            home_evidence["bullpen"],
            home_starter,
            priors,
            live_config,
            scheduled_first_pitch=first_pitch,
        )

    if context_source_id is None:
        context = compile_context(raw_context, first_pitch, live_config)
    else:
        with _source_lane_context(context_source_id, "game_context"):
            context = compile_context(raw_context, first_pitch, live_config)

    fitted_provenance = _fitted_provenance(priors, bundle)
    away_offense_sources = _scoped_offense_sources(
        game_id=game_id,
        side="away",
        team_id=away_team,
        final_source_id=final_source_id,
        evidence_source_id=evidence_source_id,
        visual_source_id=visual_source_id,
        lineup=away_lineup,
        evidence=away_evidence,
    )
    home_offense_sources = _scoped_offense_sources(
        game_id=game_id,
        side="home",
        team_id=home_team,
        final_source_id=final_source_id,
        evidence_source_id=evidence_source_id,
        visual_source_id=visual_source_id,
        lineup=home_lineup,
        evidence=home_evidence,
    )
    try:
        away_offense_simulation = _bind_offense_lineage(
            away_offense.simulation,
            "away",
            away_team,
            away_offense_sources,
            fitted_provenance["fitted_artifact_hash"],
        )
        home_offense_simulation = _bind_offense_lineage(
            home_offense.simulation,
            "home",
            home_team,
            home_offense_sources,
            fitted_provenance["fitted_artifact_hash"],
        )
    except ValueError as error:
        raise LiveInputError(f"compiled offense lineage is invalid: {error}") from error
    quality_flags = [
        *(f"away_offense:{flag}" for flag in away_offense.quality_flags),
        *(f"home_offense:{flag}" for flag in home_offense.quality_flags),
        *(f"away_bullpen:{flag}" for flag in away_bullpen.quality_flags),
        *(f"home_bullpen:{flag}" for flag in home_bullpen.quality_flags),
        *(f"context:{flag}" for flag in context.quality_flags),
    ]
    if pitcher_only_ratio_bounds_status != "fitted":
        quality_flags.append(
            "starter_pitcher_ratio_bounds_unavailable:"
            f"{pitcher_only_ratio_bounds_status}"
        )
    prospective_eligible = (
        mode == "prospective" and not data_quality["synthetic"]
    )
    if data_quality["synthetic"]:
        quality_flags.append("synthetic_minimum_input")
    if mode == "replay":
        quality_flags.append("retrospective_replay")

    if live_artifact_version == "v1":
        first_five_calibration = _legacy_first_five_calibration()
    else:
        first_five_calibration = _compile_first_five_calibration(
            bundle=bundle,
            live_config=live_config,
            scheduled_first_pitch=first_pitch,
            park_id=_required_text(snapshot, "venue_id", "game"),
            away_starter=away_starter.to_dict(),
            home_starter=home_starter.to_dict(),
        )
    if first_five_calibration["status"] == "calibrated":
        _validate_calibrated_offense_input(
            away_offense_simulation, "away", away_team
        )
        _validate_calibrated_offense_input(
            home_offense_simulation, "home", home_team
        )
    if first_five_calibration["status"] == "legacy_uncalibrated":
        quality_flags.append("first_five_calibration_artifact_unavailable")
    if live_artifact_version == "v1":
        run_conversion_gate = build_run_conversion_gate(
            home_offense.detail["run_conversion_evidence"],
            away_offense.detail["run_conversion_evidence"],
            None,
        )
    else:
        run_conversion_gate = _compile_run_conversion_gate(
            bundle=bundle,
            live_config=live_config,
            scheduled_first_pitch=first_pitch,
            home_offense=home_offense,
            away_offense=away_offense,
        )
    if run_conversion_gate["status"] == "artifact_unavailable":
        quality_flags.append("run_conversion_support_artifact_unavailable")

    thresholds = (
        market_payload.get("thresholds") if market_payload is not None else None
    )
    if market_source_id is not None:
        with _source_lane_context(market_source_id, "market_thresholds"):
            if thresholds is not None and not isinstance(thresholds, Mapping):
                raise LiveInputError("thresholds must be a mapping")
            if thresholds is not None:
                _validate_finite_contract(thresholds, "thresholds")
    baseball_input = {
        "home_team": home_team,
        "away_team": away_team,
        "home_starter": home_starter.to_dict(),
        "away_starter": away_starter.to_dict(),
        "home_offense": home_offense_simulation,
        "away_offense": away_offense_simulation,
        "bullpen": {
            "home": home_bullpen.simulation,
            "away": away_bullpen.simulation,
        },
        "context": context.simulation,
        "first_five_calibration": first_five_calibration,
    }
    late_tail_variance_weight = _bullpen_late_tail_variance_weight(live_config)
    priority_context = {
        "priority_guardrails": _priority_guardrail_policy(config),
        "run_conversion_gate": run_conversion_gate,
        "bullpen_tail_risk": {
            "home": {
                "risk": home_bullpen.simulation["late_tail_risk"],
                "variance_weight": late_tail_variance_weight,
                "effective_sigma": home_bullpen.simulation["late_tail_sigma"],
            },
            "away": {
                "risk": away_bullpen.simulation["late_tail_risk"],
                "variance_weight": late_tail_variance_weight,
                "effective_sigma": away_bullpen.simulation["late_tail_sigma"],
            },
        },
        "bullpen_confidence": {
            "home": home_bullpen.confidence,
            "away": away_bullpen.confidence,
        },
        "starter_sample": {
            "home": _starter_sample_evidence(home_starter_profile),
            "away": _starter_sample_evidence(away_starter_profile),
        },
        "starter_survival": {
            "home": {
                "expected_outs": home_starter.expected_outs,
                "exit_before_5": home_starter.exit_before_5,
                "uncertainty": home_starter.uncertainty,
            },
            "away": {
                "expected_outs": away_starter.expected_outs,
                "exit_before_5": away_starter.exit_before_5,
                "uncertainty": away_starter.uncertainty,
            },
        },
        "starter_collapse": {
            "home": home_starter.collapse_probability,
            "away": away_starter.collapse_probability,
        },
    }
    home_opponent_starter, home_response_flags = _starter_report(
        away_starter_profile, away_evidence["starter"]
    )
    away_opponent_starter, away_response_flags = _starter_report(
        home_starter_profile, home_evidence["starter"]
    )
    quality_flags.extend(
        f"home_response:{flag}" for flag in home_response_flags
    )
    quality_flags.extend(
        f"away_response:{flag}" for flag in away_response_flags
    )
    response_detail = {
        "home": {
            "lineup": _lineup_report(home_lineup["players"]),
            "opponent_starter": home_opponent_starter,
            "pitch_velocity": home_offense.detail["response_summary"],
        },
        "away": {
            "lineup": _lineup_report(away_lineup["players"]),
            "opponent_starter": away_opponent_starter,
            "pitch_velocity": away_offense.detail["response_summary"],
        },
    }
    return CompiledLiveGame(
        baseball_input=baseball_input,
        thresholds=None if thresholds is None else dict(thresholds),
        priority_context=priority_context,
        fitted_provenance=fitted_provenance,
        source_hashes=tuple(
            sorted({reference.sha256 for reference in references.values()})
        ),
        source_timestamps=source_timestamps,
        quality={
            "flags": tuple(dict.fromkeys(quality_flags)),
            "component_confidence": {
                "away_offense": away_offense.confidence,
                "home_offense": home_offense.confidence,
                "away_bullpen": away_bullpen.confidence,
                "home_bullpen": home_bullpen.confidence,
                "context": context.confidence,
            },
            "component_timestamps": component_timestamps,
        },
        data_quality=data_quality,
        response_detail=response_detail,
        prospective_eligible=prospective_eligible,
    )


def _adapt_bullpen_profile(profile: Any) -> dict[str, Any]:
    if not isinstance(profile, Mapping):
        raise LiveInputError("bullpen team profile must be a mapping")
    team_id = _required_text(profile, "team_id", "bullpen profile")
    raw_relievers = profile.get("relievers")
    if not isinstance(raw_relievers, Sequence) or isinstance(
        raw_relievers, (str, bytes, bytearray)
    ) or not raw_relievers:
        raise LiveInputError("bullpen profile relievers must be a non-empty sequence")
    legacy_role_map = {
        "core": "closer",
        "bridge": "trusted_bridge",
        "middle": "middle",
        "low": "low_leverage",
    }
    tier_role_map = {
        "A": "closer",
        "B": "trusted_bridge",
        "C": "middle",
        "D": "low_leverage",
    }
    relievers = []
    seen = set()
    for raw in raw_relievers:
        if not isinstance(raw, Mapping):
            raise LiveInputError("bullpen reliever rows must be mappings")
        player_id = _required_text(raw, "player_id", "bullpen reliever")
        if player_id in seen:
            raise LiveInputError("bullpen reliever player IDs must be unique")
        seen.add(player_id)
        raw_tier = raw.get("role_tier")
        tier_role = None
        if raw_tier is not None:
            if not isinstance(raw_tier, str) or not raw_tier.strip():
                raise LiveInputError("bullpen reliever role_tier is invalid")
            tier_key = raw_tier.strip()
            tier_role = tier_role_map.get(
                tier_key.upper(), legacy_role_map.get(tier_key.lower())
            )
            if tier_role is None:
                raise LiveInputError("bullpen reliever role_tier is invalid")
        role = raw.get("role")
        if role is None:
            role = tier_role
        if not isinstance(role, str) or not role.strip():
            raise LiveInputError("bullpen reliever role evidence is required")
        try:
            role = normalize_reliever_role(role)
        except ValueError as error:
            raise LiveInputError("bullpen reliever role is invalid") from error
        availability = None
        if "availability" in raw:
            availability = _rate(
                raw.get("availability"),
                f"bullpen reliever {player_id} availability",
            )
        appearances = raw.get("appearances")
        appearances_observed = appearances is not None
        if appearances is None:
            appearances = 0
        appearances = _bullpen_count(
            appearances, f"bullpen reliever {player_id} appearances"
        )
        recent = raw.get("recent_appearances")
        if recent is None:
            recent = _adapt_recent_appearances(raw, player_id)
        else:
            recent = _validate_recent_appearances(recent, player_id)
        high_leverage = _bullpen_count(
            raw.get(
                "high_leverage_appearances",
                0,
            ),
            f"bullpen reliever {player_id} high_leverage_appearances",
        )
        if appearances_observed and high_leverage > appearances:
            raise LiveInputError(
                "bullpen high_leverage_appearances cannot exceed appearances"
            )
        component_quality = _rate(
            raw.get("component_quality", 0.6),
            f"bullpen reliever {player_id} component_quality",
        )
        save_opportunities = _bullpen_count(
            raw.get("save_opportunities", 0),
            f"bullpen reliever {player_id} save_opportunities",
        )
        holds = _bullpen_count(
            raw.get("holds", 0),
            f"bullpen reliever {player_id} holds",
        )
        if appearances_observed and (
            save_opportunities > appearances or holds > appearances
        ):
            raise LiveInputError(
                "bullpen role opportunities cannot exceed appearances"
            )
        adapted_reliever = {
            "player_id": player_id,
            "role": role,
            "appearances": appearances,
            "high_leverage_appearances": high_leverage,
            "save_opportunities": save_opportunities,
            "holds": holds,
            "average_entry_inning": _finite_number(
                raw.get(
                    "average_entry_inning",
                    {
                        "closer": 8.5,
                        "trusted_bridge": 7.0,
                        "middle": 6.0,
                    }.get(role, 5.0),
                ),
                f"bullpen reliever {player_id} average_entry_inning",
            ),
            "inherited_runners": _bullpen_count(
                raw.get("inherited_runners", 0),
                f"bullpen reliever {player_id} inherited_runners",
            ),
            "component_quality": component_quality,
            "recent_appearances": recent,
        }
        if availability is not None:
            adapted_reliever["availability_probability"] = availability
        relievers.append(adapted_reliever)
    return {
        "team_id": team_id,
        "effective_date": profile.get("effective_date", profile.get("as_of")),
        "relievers": relievers,
    }


def _adapt_recent_appearances(
    raw: Mapping[str, Any], player_id: str
) -> list[dict[str, Any]]:
    pitches = raw.get("recent_pitches", ())
    runs = raw.get("recent_runs", ())
    for values, label in ((pitches, "recent_pitches"), (runs, "recent_runs")):
        if not isinstance(values, Sequence) or isinstance(
            values, (str, bytes, bytearray)
        ):
            raise LiveInputError(f"bullpen reliever {player_id} {label} must be a sequence")
    if len(runs) > len(pitches):
        raise LiveInputError("bullpen recent_runs cannot exceed recent_pitches")
    result = []
    for offset, pitch_value in enumerate(pitches):
        pitch_value = _bullpen_count(pitch_value, "bullpen recent pitches")
        run_value = runs[offset] if offset < len(runs) else 0
        run_value = _bullpen_count(run_value, "bullpen recent runs")
        if pitch_value or run_value:
            result.append(
                {"days_ago": offset + 1, "pitches": pitch_value, "runs": run_value}
            )
    return result


def _validate_recent_appearances(
    recent: Any, player_id: str
) -> list[dict[str, Any]]:
    if not isinstance(recent, Sequence) or isinstance(
        recent, (str, bytes, bytearray)
    ):
        raise LiveInputError(
            f"bullpen reliever {player_id} recent_appearances must be a sequence"
        )
    result = []
    for row in recent:
        if not isinstance(row, Mapping):
            raise LiveInputError("bullpen recent appearance rows must be mappings")
        days_ago = _bullpen_count(
            row.get("days_ago", 1), "bullpen recent days_ago"
        )
        if days_ago < 1:
            raise LiveInputError("bullpen recent days_ago must be a positive integer")
        result.append(
            {
                "days_ago": days_ago,
                "pitches": _bullpen_count(
                    row.get("pitches", 0), "bullpen recent pitches"
                ),
                "runs": _bullpen_count(
                    row.get("runs", 0), "bullpen recent runs"
                ),
                "leverage": row.get("leverage", ""),
            }
        )
    return result


def _bullpen_count(value: Any, label: str) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_BULLPEN_COUNT:
        raise LiveInputError(
            f"{label} must be an integer between 0 and {_MAX_BULLPEN_COUNT}"
        )
    return value


def _snapshot_game(
    payload: Mapping[str, Any], game_id: str
) -> tuple[dict[str, Any], frozenset[str]]:
    games = payload.get("games")
    if not isinstance(games, Sequence) or isinstance(
        games, (str, bytes, bytearray)
    ):
        raise LiveInputError("final snapshot must contain a games sequence")
    game_ids = _validated_game_ids(games, "final snapshot")
    matches = [row for row in games if row.get("game_id") == game_id]
    if len(matches) != 1:
        raise LiveInputError("final snapshot must contain exactly one requested game")
    return dict(matches[0]), frozenset(game_ids)


def _validate_requested_game(
    requested: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    bundle: LiveSourceBundle,
    final_reference: Any,
) -> None:
    for field in (
        "game_id",
        "game_date",
        "scheduled_first_pitch",
        "away_team_id",
        "home_team_id",
    ):
        if requested.get(field) != snapshot.get(field):
            raise LiveInputError(f"requested game {field} does not match final snapshot")
    if final_reference.game_id is not None and final_reference.game_id != snapshot.get(
        "game_id"
    ):
        raise LiveInputError("final snapshot game identity does not match source")
    if str(bundle.manifest.game_date) != snapshot.get("game_date"):
        raise LiveInputError("final snapshot game date does not match manifest")


def _validate_prospective_times(
    snapshot: Mapping[str, Any],
    generated_at: datetime,
    references: Mapping[str, Any],
    first_pitch: datetime,
    final_source_id: str,
) -> None:
    with _source_lane_context(final_source_id, "final_snapshot"):
        if generated_at >= first_pitch:
            raise LiveInputError(
                "final snapshot generated_at must be before first pitch"
            )
        if snapshot.get("source_captured_at") is not None:
            captured_at = _kst_datetime(
                snapshot.get("source_captured_at"), "source_captured_at"
            )
            if captured_at >= first_pitch:
                raise LiveInputError(
                    "final snapshot source_captured_at must be before first pitch"
                )
    for source_id, reference in references.items():
        with _source_lane_context(source_id, reference.kind):
            if reference.captured_at >= first_pitch:
                raise LiveInputError(
                    "source captured_at must be before first pitch"
                )


def _source_lanes(
    source_ids: tuple[str, ...], references: Mapping[str, Any]
) -> dict[str, str | None]:
    grouped = {kind: [] for kind in _SOURCE_KINDS}
    for source_id in source_ids:
        kind = references[source_id].kind
        if kind not in _SOURCE_KINDS:
            raise LiveInputError(
                f"source_id={source_id}; lane={kind}; "
                f"unknown source kind: {kind!r}"
            )
        grouped[kind].append(source_id)
    evidence_ids = grouped["baseball_evidence"]
    if not evidence_ids:
        raise LiveInputError("baseball_evidence source kind is required")
    if len(evidence_ids) > 1:
        raise LiveInputError(
            f"source_ids={','.join(evidence_ids)}; lane=baseball_evidence; "
            "duplicate source kind: baseball_evidence"
        )
    for kind in ("game_context", "market_thresholds", "visual_response"):
        if len(grouped[kind]) > 1:
            raise LiveInputError(
                f"source_ids={','.join(grouped[kind])}; lane={kind}; "
                f"duplicate source kind: {kind}"
            )
    return {
        "baseball_evidence": evidence_ids[0],
        "game_context": grouped["game_context"][0]
        if grouped["game_context"]
        else None,
        "market_thresholds": grouped["market_thresholds"][0]
        if grouped["market_thresholds"]
        else None,
        "visual_response": grouped["visual_response"][0]
        if grouped["visual_response"]
        else None,
    }


def _lane_game_payload(
    payload: Mapping[str, Any],
    game_id: str,
    lane: str,
    final_game_ids: frozenset[str],
) -> dict[str, Any]:
    games = payload.get("games")
    if games is None:
        return dict(payload)
    if payload.get("schema_version") != _BUNDLE_SCHEMAS[lane]:
        raise LiveInputError(f"{lane} bundle schema_version is invalid")
    if not isinstance(games, Sequence) or isinstance(
        games, (str, bytes, bytearray)
    ):
        raise LiveInputError(f"{lane} bundle games must be a sequence")
    game_ids = _validated_game_ids(games, f"{lane} bundle")
    if not set(game_ids).issubset(final_game_ids):
        raise LiveInputError(
            f"{lane} bundle contains game_id outside final snapshot"
        )
    matches = [row for row in games if row.get("game_id") == game_id]
    if len(matches) != 1:
        raise LiveInputError(
            f"{lane} bundle must contain exactly one requested game"
        )
    selected = dict(matches[0])
    if lane == "baseball-evidence":
        for field in (
            "data_classification",
            "fixture_profile_contract",
            "provenance",
        ):
            selected_value = selected.get(field)
            root_value = payload.get(field)
            compatible_fixture_marker = (
                field == "fixture_profile_contract"
                and isinstance(root_value, Mapping)
                and selected_value == root_value.get("name")
            )
            if (
                field in selected
                and selected_value != root_value
                and not compatible_fixture_marker
            ):
                raise LiveInputError(
                    f"{lane} bundle {field} conflicts with selected game"
                )
            if field in payload:
                selected[field] = deepcopy(payload[field])
    return selected


def _validated_game_ids(
    games: Sequence[Mapping[str, Any]], label: str
) -> tuple[str, ...]:
    game_ids = []
    for row in games:
        if not isinstance(row, Mapping):
            raise LiveInputError(f"{label} games must contain mappings")
        game_id = row.get("game_id")
        if type(game_id) is not str or _GAME_ID.fullmatch(game_id) is None:
            raise LiveInputError(f"{label} contains invalid game_id")
        game_ids.append(game_id)
    if len(set(game_ids)) != len(game_ids):
        raise LiveInputError(f"{label} contains duplicate game_id")
    return tuple(game_ids)


def _merge_visual_evidence(
    evidence: Mapping[str, Any],
    visual: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> dict[str, Any]:
    merged = deepcopy(dict(evidence))
    for side, team_field in (
        ("away", "away_team_id"),
        ("home", "home_team_id"),
    ):
        visual_team = visual.get(side)
        if not isinstance(visual_team, Mapping):
            raise LiveInputError(f"visual {side} team must be a mapping")
        expected_team = snapshot.get(team_field)
        if visual_team.get("team_id") != expected_team:
            raise LiveInputError(
                f"visual {side} team identity mismatch"
            )
        evidence_team = merged.get(side)
        if not isinstance(evidence_team, dict):
            raise LiveInputError(
                f"baseball-evidence {side} team must be a mapping"
            )
        if "visual" in evidence_team:
            raise LiveInputError(f"duplicate visual evidence for {side} team")
        evidence_team["visual"] = deepcopy(dict(visual_team))
    return merged


def _validate_evidence_game(
    evidence: Mapping[str, Any], snapshot: Mapping[str, Any]
) -> None:
    if evidence.get("schema_version") != "baseball-evidence.v1":
        raise LiveInputError("baseball-evidence schema_version is invalid")
    for field in ("game_id", "away_team_id", "home_team_id"):
        if evidence.get(field) != snapshot.get(field):
            raise LiveInputError(f"baseball-evidence {field} identity mismatch")


def _source_data_quality(
    source_payload: Mapping[str, Any],
    source_id: str,
    label: str,
) -> dict[str, Any]:
    classification = source_payload.get("data_classification")
    provenance = source_payload.get("provenance")
    fixture_contract = source_payload.get("fixture_profile_contract")
    if (
        _contains_synthetic_marker(source_payload)
        and classification != _SYNTHETIC_MINIMUM_CLASSIFICATION
    ):
        raise LiveInputError(
            f"{label} nested synthetic marker conflicts with top-level "
            "classification"
        )
    if classification is None:
        if fixture_contract is not None or (
            isinstance(provenance, Mapping)
            and provenance.get("data_classification") is not None
        ):
            raise LiveInputError(
                f"{label} synthetic classification is incomplete"
            )
        return {
            "classification": "source-backed",
            "synthetic": False,
            "source_id": source_id,
            "limitations": (),
        }
    if classification != _SYNTHETIC_MINIMUM_CLASSIFICATION:
        raise LiveInputError(
            f"{label} data_classification is unsupported"
        )
    if not isinstance(provenance, Mapping) or provenance.get(
        "data_classification"
    ) != classification:
        raise LiveInputError(
            f"{label} synthetic provenance is invalid"
        )
    if not isinstance(fixture_contract, Mapping) or fixture_contract.get(
        "name"
    ) != classification or fixture_contract.get("historical_player_rates") is not False:
        raise LiveInputError(
            f"{label} fixture profile contract is invalid"
        )
    original_hashes = provenance.get("original_source_hashes")
    if not isinstance(original_hashes, Mapping) or set(original_hashes) != {
        "final_snapshot",
        "visual_response",
    }:
        raise LiveInputError(
            f"{label} original_source_hashes are invalid"
        )
    normalized_hashes = {}
    for name, value in original_hashes.items():
        if type(value) is not str or _SHA256.fullmatch(value) is None:
            raise LiveInputError(
                f"{label} original_source_hashes are invalid"
            )
        normalized_hashes[name] = value
    return {
        "classification": classification,
        "synthetic": True,
        "source_id": source_id,
        "limitations": _SYNTHETIC_MINIMUM_LIMITATIONS,
        "original_source_hashes": dict(sorted(normalized_hashes.items())),
    }


def _aggregate_source_data_quality(
    source_qualities: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    synthetic = [
        quality
        for quality in source_qualities.values()
        if quality["synthetic"]
    ]
    if not synthetic:
        return dict(source_qualities["baseball_evidence"])

    baseline = synthetic[0]
    for quality in synthetic[1:]:
        if (
            quality["classification"] != baseline["classification"]
            or quality.get("original_source_hashes")
            != baseline.get("original_source_hashes")
        ):
            raise LiveInputError(
                "synthetic source provenance conflicts across consumed lanes"
            )
    return dict(baseline)


def _contains_synthetic_marker(value: Any) -> bool:
    pending = [value]
    while pending:
        current = pending.pop()
        if type(current) is str:
            if current == _SYNTHETIC_MINIMUM_CLASSIFICATION:
                return True
            continue
        if isinstance(current, Mapping):
            pending.extend(current.values())
        elif isinstance(current, Sequence) and not isinstance(
            current, (str, bytes, bytearray)
        ):
            pending.extend(current)
    return False


def _validate_lane_game(
    payload: Mapping[str, Any], snapshot: Mapping[str, Any], lane: str
) -> None:
    expected_schema = {
        "context": "game-context.v1",
        "market": "market-thresholds.v1",
        "visual": "visual-response.v1",
    }[lane]
    if payload.get("schema_version") != expected_schema:
        raise LiveInputError(f"{lane} payload schema_version is invalid")
    if payload.get("game_id") != snapshot.get("game_id"):
        raise LiveInputError(f"{lane} payload game identity mismatch")
    for field in ("away_team_id", "home_team_id"):
        if field in payload and payload[field] != snapshot.get(field):
            raise LiveInputError(f"{lane} payload team identity mismatch")


def _require_final_lineup(raw_lineup: Any, side: str) -> None:
    if not isinstance(raw_lineup, Mapping):
        raise LiveInputError(f"{side} final lineup must be a mapping")
    if raw_lineup.get("status") != "final" or raw_lineup.get(
        "final_lineup"
    ) is not True:
        raise LiveInputError(f"{side} final lineup is not confirmed")


def _component_timestamps(
    snapshot: Mapping[str, Any],
    evidence: Mapping[str, Any],
    visual_payload: Mapping[str, Any] | None,
    context_payload: Mapping[str, Any] | None,
    market_payload: Mapping[str, Any] | None,
    first_pitch: datetime,
    mode: str,
    source_contexts: Mapping[str, tuple[str, str]],
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    roots: list[tuple[str, Any]] = [
        ("/final_snapshot", snapshot),
        ("/baseball_evidence", evidence),
    ]
    if visual_payload is not None:
        roots.append(("/visual_response", visual_payload))
    if context_payload is not None:
        roots.append(("/game_context", context_payload))
    if market_payload is not None:
        roots.append(("/market_thresholds", market_payload))

    for path, payload in roots:
        source_id, lane = source_contexts[path]
        with _source_lane_context(source_id, lane):
            _walk_component_timestamps(
                result,
                path,
                payload,
                first_pitch,
                mode,
            )
    return {
        path: dict(sorted(fields.items()))
        for path, fields in sorted(result.items())
    }


def _walk_component_timestamps(
    result: dict[str, dict[str, str]],
    path: str,
    value: Any,
    first_pitch: datetime,
    mode: str,
    *,
    depth: int = 0,
    ancestors: set[int] | None = None,
) -> None:
    if depth > _MAX_COMPONENT_TIMESTAMP_DEPTH:
        raise LiveInputError("component timestamp structure exceeds maximum depth")
    is_mapping = isinstance(value, Mapping)
    is_sequence = isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    )
    if path == _CONTEXT_SOURCE_TIMESTAMPS_PATH and not is_mapping:
        raise LiveInputError("component context source_timestamps must be a mapping")
    if not is_mapping and not is_sequence:
        return

    active = set() if ancestors is None else ancestors
    marker = id(value)
    if marker in active:
        raise LiveInputError("component timestamp structure must be acyclic")
    active.add(marker)
    try:
        if is_mapping:
            keys = list(value)
            if any(type(key) is not str for key in keys):
                raise LiveInputError("component mappings must use string keys")
            if path == _CONTEXT_SOURCE_TIMESTAMPS_PATH:
                _record_named_context_timestamps(
                    result, path, value, first_pitch, mode
                )
                return
            _record_mapping_freshness(
                result, path, value, first_pitch, mode
            )
            if path == _CONTEXT_PARK_FACTOR_PATH and "effective_at" in value:
                _record_component_timestamp(
                    result,
                    path,
                    "effective_at",
                    value["effective_at"],
                    first_pitch,
                    mode,
                )
            for key in sorted(keys):
                if key in _FRESHNESS_FIELDS or (
                    path == _CONTEXT_PARK_FACTOR_PATH and key == "effective_at"
                ):
                    continue
                _walk_component_timestamps(
                    result,
                    _pointer_child(path, key),
                    value[key],
                    first_pitch,
                    mode,
                    depth=depth + 1,
                    ancestors=active,
                )
        else:
            for index, item in enumerate(value):
                _walk_component_timestamps(
                    result,
                    _pointer_child(path, str(index)),
                    item,
                    first_pitch,
                    mode,
                    depth=depth + 1,
                    ancestors=active,
                )
    finally:
        active.remove(marker)


def _record_named_context_timestamps(
    result: dict[str, dict[str, str]],
    path: str,
    value: Mapping[str, Any],
    first_pitch: datetime,
    mode: str,
) -> None:
    names = list(value)
    if any(type(name) is not str or not name for name in names):
        raise LiveInputError(
            "component context source timestamp names must be strings"
        )
    for name in sorted(names):
        _record_component_timestamp(
            result, path, name, value[name], first_pitch, mode
        )


def _record_mapping_freshness(
    result: dict[str, dict[str, str]],
    path: str,
    value: Mapping[str, Any],
    first_pitch: datetime,
    mode: str,
) -> None:
    for field in sorted(_FRESHNESS_FIELDS.intersection(value)):
        _record_component_timestamp(
            result, path, field, value[field], first_pitch, mode
        )


def _pointer_child(path: str, segment: str) -> str:
    escaped = segment.replace("~", "~0").replace("/", "~1")
    return f"{path}/{escaped}"


def _record_component_timestamp(
    result: dict[str, dict[str, str]],
    path: str,
    field: str,
    value: Any,
    first_pitch: datetime,
    mode: str,
) -> None:
    label = f"component {path}.{field}"
    timestamp = _kst_datetime(value, label)
    if mode == "prospective" and timestamp >= first_pitch:
        raise LiveInputError(f"{label} must be before first pitch")
    fields = result.setdefault(path, {})
    if field in fields:
        raise LiveInputError(f"duplicate component timestamp: {path}.{field}")
    fields[field] = timestamp.isoformat()


def _validate_global_player_ids(
    away_lineup: Mapping[str, Any],
    home_lineup: Mapping[str, Any],
    away_starter: Mapping[str, Any],
    home_starter: Mapping[str, Any],
) -> None:
    player_ids = [
        *(row["player_id"] for row in away_lineup["players"]),
        *(row["player_id"] for row in home_lineup["players"]),
        away_starter["starter_id"],
        home_starter["starter_id"],
    ]
    if len(player_ids) != len(set(player_ids)):
        raise LiveInputError("global player identities must be unique")


def _lineup_report(players: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    report = []
    for row in players:
        slot = row.get("slot")
        if type(slot) is not int or not 1 <= slot <= _LINEUP_SIZE:
            raise LiveInputError("lineup reporting slot must be an integer 1 through 9")
        player_id = row.get("player_id")
        if type(player_id) is not str or not player_id.strip():
            raise LiveInputError("lineup reporting player_id must be a string")
        item: dict[str, Any] = {"slot": slot, "player_id": player_id.strip()}
        for field in _LINEUP_REPORT_FIELDS[2:]:
            if field not in row:
                continue
            value = row[field]
            if type(value) is not str or not value.strip():
                raise LiveInputError(f"lineup reporting {field} must be a string")
            item[field] = " ".join(value.split())
        report.append(item)
    return report


def _team_evidence(
    evidence: Mapping[str, Any], side: str, expected_team: str
) -> dict[str, Any]:
    raw = evidence.get(side)
    if not isinstance(raw, Mapping):
        raise LiveInputError(f"baseball-evidence {side} team must be a mapping")
    team = dict(raw)
    required = ("hitters", "starter", "bullpen")
    for field in required:
        if not isinstance(team.get(field), Mapping):
            raise LiveInputError(f"{side} {field} evidence must be a mapping")
    for field in ("lineup", "hitters", "visual", "batting_cycle", "bullpen"):
        value = team.get(field)
        if isinstance(value, Mapping):
            _validate_team_id(value, expected_team, f"{side} {field}")
    starter = team["starter"]
    for field in ("identity", "profile"):
        value = starter.get(field)
        if not isinstance(value, Mapping):
            raise LiveInputError(f"{side} starter {field} must be a mapping")
        _validate_team_id(value, expected_team, f"{side} starter {field}")
    return team


def _validate_team_id(
    value: Mapping[str, Any], expected_team: str, label: str
) -> None:
    team_id = value.get("team_id")
    if team_id != expected_team:
        raise LiveInputError(f"{label} team identity mismatch")


def _resolve_lineup(
    raw_lineup: Any, evidence: Mapping[str, Any], team_id: str
) -> dict[str, Any]:
    if not isinstance(raw_lineup, Mapping):
        raise LiveInputError("lineup must be a mapping")
    _validate_team_id(raw_lineup, team_id, "lineup")
    players = raw_lineup.get("players")
    if not isinstance(players, Sequence) or isinstance(
        players, (str, bytes, bytearray)
    ) or len(players) != _LINEUP_SIZE:
        raise LiveInputError("lineup slots must contain exactly 1 through 9")
    slots = []
    resolved = []
    known_ids, names = _player_identity_index(evidence, team_id)
    for row in players:
        if not isinstance(row, Mapping):
            raise LiveInputError("lineup player rows must be mappings")
        _validate_team_id(row, team_id, "lineup player")
        slot = row.get("slot", row.get("lineup_slot"))
        if type(slot) is not int or not 1 <= slot <= _LINEUP_SIZE:
            raise LiveInputError("lineup slots must contain exactly 1 through 9")
        slots.append(slot)
        copied = dict(row)
        copied["team_id"] = team_id
        copied["player_id"] = _resolve_player_id(
            row, team_id, known_ids, names
        )
        copied["slot"] = slot
        resolved.append(copied)
    if sorted(slots) != list(range(1, _LINEUP_SIZE + 1)):
        raise LiveInputError("lineup slots must be unique 1 through 9")
    player_ids = [row["player_id"] for row in resolved]
    if len(set(player_ids)) != _LINEUP_SIZE:
        raise LiveInputError("lineup player identities must be unique")
    resolved.sort(key=lambda row: row["slot"])
    return {"team_id": team_id, "players": resolved}


def _player_identity_index(
    evidence: Mapping[str, Any], team_id: str
) -> tuple[dict[str, str], dict[tuple[str, str], set[str]]]:
    hitters = evidence["hitters"].get("players")
    if not isinstance(hitters, Sequence) or isinstance(
        hitters, (str, bytes, bytearray)
    ):
        raise LiveInputError("hitter evidence must contain players")
    known_ids: dict[str, str] = {}
    names: dict[tuple[str, str], set[str]] = {}
    for row in hitters:
        if not isinstance(row, Mapping):
            raise LiveInputError("hitter evidence rows must be mappings")
        _validate_team_id(row, team_id, "hitter evidence")
        player_id = _required_text(row, "player_id", "hitter evidence")
        if player_id in known_ids:
            raise LiveInputError("hitter evidence player IDs must be unique")
        name = _required_text(row, "name", "hitter evidence")
        normalized_name = _normalized_name(name)
        known_ids[player_id] = normalized_name
        names.setdefault((team_id, normalized_name), set()).add(player_id)
    return known_ids, names


def _resolve_player_id(
    row: Mapping[str, Any],
    team_id: str,
    known_ids: Mapping[str, str],
    names: Mapping[tuple[str, str], set[str]],
) -> str:
    player_id = row.get("player_id")
    if player_id is not None:
        if not isinstance(player_id, str) or player_id.strip() not in known_ids:
            raise LiveInputError("unresolved player identity")
        resolved_id = player_id.strip()
        if "name" in row:
            supplied_name = row["name"]
            if (
                not isinstance(supplied_name, str)
                or _normalized_name(supplied_name) != known_ids[resolved_id]
            ):
                raise LiveInputError("player identity name does not match evidence")
        return resolved_id
    name = row.get("name")
    if not isinstance(name, str) or not name.strip():
        raise LiveInputError("unresolved player identity")
    matches = names.get((team_id, _normalized_name(name)), set())
    if len(matches) != 1:
        raise LiveInputError("unresolved player identity")
    return next(iter(matches))


def _resolve_starter_profile(
    current: Any, evidence: Mapping[str, Any], team_id: str
) -> dict[str, Any]:
    if not isinstance(current, Mapping):
        raise LiveInputError("unresolved player identity for starter")
    _validate_team_id(current, team_id, "starter")
    starter = evidence["starter"]
    identity = starter["identity"]
    profile = starter["profile"]
    evidence_id = identity.get("player_id", profile.get("starter_id"))
    if not isinstance(evidence_id, str) or not evidence_id.strip():
        raise LiveInputError("unresolved player identity for starter")
    evidence_name = _required_text(identity, "name", "starter evidence")
    profile_name = profile.get("name")
    if profile_name is not None and (
        not isinstance(profile_name, str)
        or _normalized_name(profile_name) != _normalized_name(evidence_name)
    ):
        raise LiveInputError("starter profile name identity mismatch")
    current_id = current.get("player_id")
    if current_id is not None:
        if not isinstance(current_id, str) or current_id.strip() != evidence_id.strip():
            raise LiveInputError("unresolved player identity for starter")
        if "name" in current:
            current_name = current["name"]
            if (
                not isinstance(current_name, str)
                or _normalized_name(current_name) != _normalized_name(evidence_name)
            ):
                raise LiveInputError("starter identity name does not match evidence")
        resolved_id = evidence_id.strip()
    else:
        current_name = current.get("name")
        if (
            not isinstance(current_name, str)
            or _normalized_name(current_name) != _normalized_name(evidence_name)
        ):
            raise LiveInputError("unresolved player identity for starter")
        resolved_id = evidence_id.strip()
    profile_id = profile.get("starter_id", profile.get("player_id"))
    if profile_id != resolved_id:
        raise LiveInputError("starter profile player identity mismatch")
    return dict(profile)


def _starter_report(
    profile: Mapping[str, Any], starter_evidence: Mapping[str, Any]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    identity = starter_evidence.get("identity")
    if not isinstance(identity, Mapping):
        raise LiveInputError("starter evidence identity must be a mapping")
    starter_id = _required_text(profile, "starter_id", "starter profile")
    name = _required_text(identity, "name", "starter evidence")
    flags = []
    profile_hand, profile_invalid = _normalized_starter_handedness(
        profile.get("handedness")
    )
    identity_hand, identity_invalid = _normalized_starter_handedness(
        identity.get("handedness")
    )
    if profile_invalid or identity_invalid:
        handedness = None
        flags.append("opponent_starter_invalid_handedness")
    elif (
        profile_hand is not None
        and identity_hand is not None
        and profile_hand != identity_hand
    ):
        handedness = None
        flags.append("opponent_starter_conflicting_handedness")
    else:
        handedness = profile_hand or identity_hand

    raw_mix = profile.get("pitch_mix", ())
    if raw_mix is None:
        raw_mix = ()
    if not isinstance(raw_mix, Sequence) or isinstance(
        raw_mix, (str, bytes, bytearray)
    ):
        raw_mix = ()
        flags.append("opponent_starter_invalid_pitch_mix")
    pitches = []
    seen = set()
    for index, raw_pitch in enumerate(raw_mix):
        if not isinstance(raw_pitch, Mapping):
            flags.append("opponent_starter_invalid_pitch_mix")
            continue
        try:
            pitch_type = _required_text(
                raw_pitch, "pitch_type", f"starter pitch_mix[{index}]"
            )
            usage = _rate(
                raw_pitch.get("usage"), f"starter pitch_mix[{index}] usage"
            )
        except LiveInputError:
            flags.append("opponent_starter_invalid_pitch_mix")
            continue
        normalized = unicodedata.normalize("NFKC", pitch_type).casefold()
        if normalized in seen:
            flags.append("opponent_starter_duplicate_pitch_type")
            continue
        seen.add(normalized)
        pitches.append({"pitch_type": pitch_type, "usage": usage})
    pitches.sort(key=lambda row: (-row["usage"], row["pitch_type"]))
    return (
        {
            "starter_id": starter_id,
            "name": name,
            "handedness": handedness,
            "main_pitches": pitches[:3],
        },
        tuple(dict.fromkeys(flags)),
    )


def _normalized_starter_handedness(value: Any) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    if not isinstance(value, str):
        return None, True
    token = unicodedata.normalize("NFKC", value).strip().casefold()
    token = "".join(character for character in token if character not in " _-")
    aliases = {
        "r": "R",
        "right": "R",
        "righthanded": "R",
        "rhp": "R",
        "우": "R",
        "우투": "R",
        "우완": "R",
        "우투우타": "R",
        "우투좌타": "R",
        "l": "L",
        "left": "L",
        "lefthanded": "L",
        "lhp": "L",
        "좌": "L",
        "좌투": "L",
        "좌완": "L",
        "좌투좌타": "L",
        "좌투우타": "L",
    }
    normalized = aliases.get(token)
    return normalized, normalized is None


def _normalized_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    return " ".join(normalized.split()).casefold()


def _fitted_provenance(priors: Any, bundle: LiveSourceBundle) -> dict[str, str]:
    provenance_method = getattr(priors, "provenance", None)
    if not callable(provenance_method):
        raise LiveInputError("priors must provide fitted provenance")
    provenance = provenance_method()
    if not isinstance(provenance, Mapping):
        raise LiveInputError("fitted provenance must be a mapping")
    expected = bundle.manifest.fitted_contract.model_dump(mode="python")
    for field, value in expected.items():
        if provenance.get(field) != value:
            raise LiveInputError(f"fitted provenance {field} mismatch")
    return {field: str(value) for field, value in provenance.items()}


def _prior_family(priors: Any, family: str) -> Mapping[str, Any]:
    means = getattr(priors, "label_means", priors)
    if not isinstance(means, Mapping):
        raise LiveInputError("priors must provide fitted label means")
    labels = means.get(family)
    if not isinstance(labels, Mapping):
        raise LiveInputError(f"priors must provide {family} label means")
    return labels


def _projection_rate(projection: Any, field: str) -> float:
    return _rate(getattr(projection, field, None), f"starter_projection {field}")


def _live_config(config: Any) -> Any:
    if isinstance(config, Mapping) and "live" in config:
        return config["live"]
    if hasattr(config, "live"):
        return getattr(config, "live")
    return config


def _bullpen_late_tail_variance_weight(config: Any) -> float:
    label = "bullpen_late_tail_variance_weight"
    weight = _config_number(config, (label,), label, nonnegative=True)
    if weight > 1.0:
        raise LiveInputError(f"{label} must be between 0 and 1")
    return weight


def _priority_guardrail_policy(config: Any) -> dict[str, Any]:
    market = config.get("market") if isinstance(config, Mapping) else getattr(
        config, "market", None
    )
    if market is None:
        raise LiveInputError("model config must provide market priority guardrails")
    policy = (
        market.get("priority_guardrails")
        if isinstance(market, Mapping)
        else getattr(market, "priority_guardrails", None)
    )
    if policy is None:
        raise LiveInputError("model config must provide market priority guardrails")
    if hasattr(policy, "model_dump"):
        policy = policy.model_dump(mode="python")
    if not isinstance(policy, Mapping):
        raise LiveInputError("market priority guardrails must be a mapping")
    return dict(policy)


def _kst_datetime(value: Any, label: str) -> datetime:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise LiveInputError(f"{label} must be timezone-aware KST") from error
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise LiveInputError(f"{label} must be timezone-aware KST")
    if parsed.tzinfo is None or parsed.utcoffset() != _KST_OFFSET:
        raise LiveInputError(f"{label} must be timezone-aware KST")
    return parsed


def _required_text(row: Mapping[str, Any], key: str, label: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise LiveInputError(f"{label} {key} must be a non-empty string")
    return value.strip()


def _freeze_contract(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: _freeze_contract(item) for key, item in value.items()}
        )
    if isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        return tuple(_freeze_contract(item) for item in value)
    return value


def _validate_finite_contract(value: Any, label: str) -> None:
    if isinstance(value, Mapping):
        for item in value.values():
            _validate_finite_contract(item, label)
        return
    if isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        for item in value:
            _validate_finite_contract(item, label)
        return
    if type(value) in (int, float):
        try:
            finite = math.isfinite(float(value))
        except OverflowError as error:
            raise LiveInputError(f"{label} numbers must be finite") from error
        if not finite:
            raise LiveInputError(f"{label} numbers must be finite")


def compile_offense(
    lineup: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    hitter_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    visual_players: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    batting_cycle: Mapping[str, Any] | None,
    priors: Any,
    live_config: Any,
) -> CompiledComponent:
    """Compile a final batting order into simulation and reporting inputs."""

    try:
        normalized = tuple(
            _materialize_live_value(value)
            for value in (
                lineup,
                hitter_profiles,
                visual_players,
                batting_cycle,
                priors,
                live_config,
            )
        )
    except _MaterializationError as error:
        raise LiveInputError(
            f"could not materialize live offense input: {error}"
        ) from error
    return _compile_offense(*normalized)


def _materialize_live_value(value: Any) -> Any:
    is_mapping = isinstance(value, Mapping)
    is_sequence = isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    )
    if not is_mapping and not is_sequence:
        return value

    state = _MATERIALIZATION_STATE.get()
    token = None
    if state is None:
        state = {"active": set(), "depth": 0}
        token = _MATERIALIZATION_STATE.set(state)
    identity = id(value)
    try:
        if state["depth"] >= 64:
            raise _MaterializationError(
                "live input nesting depth exceeds 64"
            )
        if identity in state["active"]:
            raise _MaterializationError("cyclic live input structure")
        state["active"].add(identity)
        state["depth"] += 1
        try:
            if is_mapping:
                return {
                    key: _materialize_live_value(item)
                    for key, item in _mapping_items(value)
                }
            return [_materialize_live_value(item) for item in value]
        finally:
            state["depth"] -= 1
            state["active"].remove(identity)
    finally:
        if token is not None:
            _MATERIALIZATION_STATE.reset(token)


def _compile_offense(
    lineup: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    hitter_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    visual_players: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    batting_cycle: Mapping[str, Any] | None,
    priors: Any,
    live_config: Any,
) -> CompiledComponent:
    lineup_rows = _rows(lineup, "lineup", allow_empty=False)
    if len(lineup_rows) != _LINEUP_SIZE:
        raise LiveInputError("lineup must contain exactly nine players")
    ordered_lineup = sorted(lineup_rows, key=lambda row: _slot(row, "lineup"))
    slots = [_slot(row, "lineup") for row in ordered_lineup]
    if slots != list(range(1, _LINEUP_SIZE + 1)):
        raise LiveInputError("lineup must contain unique slots 1 through 9")
    player_ids = [_player_id(row, "lineup") for row in ordered_lineup]
    if len(set(player_ids)) != _LINEUP_SIZE:
        raise LiveInputError("lineup must contain nine unique players")

    profile_rows = _rows(hitter_profiles, "hitter_profiles", allow_empty=True)
    profiles_by_id = _index_players(profile_rows, "hitter_profiles")
    complete_profiles_by_id = {
        player_id: row
        for player_id, row in profiles_by_id.items()
        if _is_complete_hitter_profile(row)
    }
    secured_profiles = sum(
        player_id in complete_profiles_by_id for player_id in player_ids
    )
    minimum_profiles = _config_int(
        live_config,
        ("minimum_hitter_profiles",),
        "minimum_hitter_profiles",
        minimum=1,
        maximum=_LINEUP_SIZE,
    )
    if secured_profiles < minimum_profiles:
        raise LiveInputError(
            "hitter profile coverage "
            f"{secured_profiles}/{_LINEUP_SIZE} is below {minimum_profiles}"
        )

    visual_rows = _rows(visual_players, "visual_players", allow_empty=True)
    visual_by_id = _index_players(visual_rows, "visual_players")
    response_prior = _team_response_prior(priors)
    prior_strength = _response_prior_strength(priors)
    league = dict(_DEFAULT_LEAGUE)
    league["response"] = response_prior
    run_conversion_prior = _team_run_conversion_prior(priors)
    league["run_conversion"] = run_conversion_prior

    modeled_rows: list[dict[str, Any]] = []
    neutral_rows: list[dict[str, Any]] = []
    response_evidence: dict[str, dict[str, Any]] = {}
    visual_coverage = 0
    for lineup_row, player_id in zip(ordered_lineup, player_ids):
        slot = _slot(lineup_row, "lineup")
        profile = complete_profiles_by_id.get(player_id)
        row = deepcopy(profile) if profile is not None else {}
        row.update({"slot": slot, "player_id": player_id})

        evidence = _visual_evidence(visual_by_id.get(player_id), player_id)
        response_evidence[player_id] = evidence
        row["pitch_responses"] = _response_array(evidence, "pitch")
        row["velocity_responses"] = _response_array(evidence, "velocity")
        if evidence["secured"]:
            visual_coverage += 1
        modeled_rows.append(row)

        neutral = deepcopy(row)
        neutral["pitch_responses"] = []
        neutral["velocity_responses"] = []
        neutral_rows.append(neutral)

    projection = project_lineup(
        modeled_rows,
        league=league,
        prior_strength=prior_strength,
        phase="final",
    )
    neutral_projection = project_lineup(
        neutral_rows,
        league=league,
        prior_strength=prior_strength,
        phase="final",
    )
    cycle, cycle_flags = _compile_cycle(batting_cycle, live_config)
    full = projection["full_lineup"]
    cycle_traffic = cycle["traffic_adjustment"]
    cycle_damage = cycle["damage_adjustment"]

    confidence = _bounded(
        projection["confidence"] * secured_profiles / _LINEUP_SIZE
    )
    simulation = {
        "traffic_mean": _bounded(full["traffic_rate"] + cycle_traffic),
        "damage_mean": _bounded(full["damage_rate"] + cycle_damage),
        "conversion_mean": full["conversion_rate"],
        "full_lineup_expected_runs": max(0.0, full["expected_runs"]),
        "first_five_runs": max(0.0, full["expected_runs"] * 5.0 / 9.0),
        "uncertainty": max(0.0, 1.0 - confidence),
    }
    if not all(math.isfinite(float(value)) for value in simulation.values()):
        raise LiveInputError("compiled offense simulation must be finite")
    quality_flags = list(cycle_flags)
    if secured_profiles < _LINEUP_SIZE:
        quality_flags.append(
            f"partial_hitter_profiles:{secured_profiles}/{_LINEUP_SIZE}"
        )
    if visual_coverage < _LINEUP_SIZE:
        quality_flags.append(
            f"partial_visual_players:{visual_coverage}/{_LINEUP_SIZE}"
        )

    response_summary = _response_summary(
        ordered_lineup=ordered_lineup,
        secured_profiles=set(complete_profiles_by_id).intersection(player_ids),
        evidence=response_evidence,
        projection=projection,
        response_prior=response_prior,
    )
    conversion_evidence = _run_conversion_evidence(
        projection=projection,
        neutral_projection=neutral_projection,
        response_summary=response_summary,
        response_evidence=response_evidence,
        secured_profile_ids=set(complete_profiles_by_id).intersection(player_ids),
        ordered_lineup=ordered_lineup,
        visual_coverage=visual_coverage,
    )
    detail = {
        "baseline_traffic_mean": neutral_projection["full_lineup"]["traffic_rate"],
        "baseline_damage_mean": neutral_projection["full_lineup"]["damage_rate"],
        "baseline_conversion_mean": neutral_projection["full_lineup"][
            "conversion_rate"
        ],
        "run_conversion_prior": run_conversion_prior,
        "response_owner": "offense",
        "starter_opponent_baseline": {
            "traffic_rate": simulation["traffic_mean"],
            "damage_rate": simulation["damage_mean"],
        },
        "coverage": {
            "hitter_profiles": secured_profiles,
            "visual_players": visual_coverage,
            "lineup_size": _LINEUP_SIZE,
        },
        "cycle": cycle,
        "response_summary": response_summary,
        "lineup_projection": projection,
        "run_conversion_evidence": conversion_evidence,
    }
    return CompiledComponent(
        simulation=simulation,
        detail=detail,
        quality_flags=tuple(quality_flags),
        confidence=confidence,
    )


def _run_conversion_evidence(
    *,
    projection: Mapping[str, Any],
    neutral_projection: Mapping[str, Any],
    response_summary: Mapping[str, Any],
    response_evidence: Mapping[str, Mapping[str, Any]],
    secured_profile_ids: set[str],
    ordered_lineup: Sequence[Mapping[str, Any]],
    visual_coverage: int,
) -> dict[str, Any]:
    full = projection["full_lineup"]
    neutral_full = neutral_projection["full_lineup"]
    neutral_top_six = neutral_projection["top_six"]
    visual_opportunities = sum(
        int(evidence["pitch_opportunities"])
        + int(evidence["velocity_opportunities"])
        for evidence in response_evidence.values()
        if evidence["secured"]
    )
    visual_observed = visual_opportunities > 0
    traffic_lift = (
        full["traffic_rate"] - neutral_full["traffic_rate"]
        if visual_observed
        else None
    )
    damage_lift = (
        full["damage_rate"] - neutral_full["damage_rate"]
        if visual_observed
        else None
    )
    conversion_lift = (
        full["conversion_rate"] - neutral_full["conversion_rate"]
        if visual_observed
        else None
    )
    top_six_player_ids = [
        _player_id(row, "lineup")
        for row in ordered_lineup
        if _slot(row, "lineup") <= 6
    ]
    lineup_player_by_slot = {
        _slot(row, "lineup"): _player_id(row, "lineup")
        for row in ordered_lineup
    }
    secured_top_six_ids = set(top_six_player_ids).intersection(
        secured_profile_ids
    )
    top_six_profile_count = len(secured_top_six_ids)
    modeled_top_six = [
        batter for batter in projection["batters"]
        if batter["slot"] <= 6
        and top_six_player_ids[batter["slot"] - 1] in secured_top_six_ids
    ]
    neutral_modeled_top_six = {
        batter["slot"]: batter
        for batter in neutral_projection["batters"]
        if batter["slot"] <= 6
        and top_six_player_ids[batter["slot"] - 1] in secured_top_six_ids
    }
    top_six_expected_pa = sum(
        batter["expected_pa"] for batter in modeled_top_six
    )
    top_six_opportunities = int(round(top_six_expected_pa))
    top_six_observed = top_six_profile_count > 0 and top_six_opportunities > 0
    top_six_eligible = top_six_profile_count == 6 and top_six_observed
    top_six_xbh = (
        sum(
            batter["xbh_density"] * batter["expected_pa"]
            for batter in modeled_top_six
        ) / top_six_expected_pa
        if top_six_observed
        else None
    )
    top_six_xbh_prior = (
        sum(
            neutral_modeled_top_six[batter["slot"]]["xbh_density"]
            * batter["expected_pa"]
            for batter in modeled_top_six
        ) / top_six_expected_pa
        if top_six_observed
        else neutral_top_six["xbh_density"]
    )
    good_slots = {
        int(row["slot"]) for row in response_summary["good_hitters"]
        if int(row["slot"]) <= 6
    }
    top_six_visual_count = sum(
        response_evidence[player_id]["secured"]
        for player_id in top_six_player_ids
    )
    adjacency_observed = (
        top_six_profile_count == 6 and top_six_visual_count == 6
    )
    connected_pairs = (
        sum(slot in good_slots and slot + 1 in good_slots for slot in range(1, 6))
        if adjacency_observed
        else 0
    )
    adjacency_opportunities = 5 if adjacency_observed else 0
    secured_batters = [
        batter
        for batter in projection["batters"]
        if lineup_player_by_slot[batter["slot"]] in secured_profile_ids
    ]
    secured_expected_pa = sum(
        batter["expected_pa"] for batter in secured_batters
    )
    effective_pa = int(round(secured_expected_pa))
    gdp_observed = secured_expected_pa > 0.0
    gdp_exposure = (
        sum(
            batter["gdp_runner_drag"] * batter["expected_pa"]
            for batter in secured_batters
        )
        / secured_expected_pa
        if gdp_observed
        else None
    )

    def component(value, opportunities, prior, observed, eligible):
        return {
            "value": value,
            "opportunities": opportunities,
            "prior": prior,
            "observed": observed,
            "eligible": eligible,
        }

    return {
        "components": {
            "traffic_lift": component(
                traffic_lift,
                visual_opportunities,
                RUN_CONVERSION_MODEL_NEUTRAL_PRIORS["traffic_lift"],
                visual_observed,
                visual_observed,
            ),
            "damage_lift": component(
                damage_lift,
                visual_opportunities,
                RUN_CONVERSION_MODEL_NEUTRAL_PRIORS["damage_lift"],
                visual_observed,
                visual_observed,
            ),
            "conversion_lift": component(
                conversion_lift,
                visual_opportunities,
                RUN_CONVERSION_MODEL_NEUTRAL_PRIORS["conversion_lift"],
                visual_observed,
                visual_observed,
            ),
            "top_six_extra_base_hit_density": component(
                top_six_xbh,
                top_six_opportunities,
                top_six_xbh_prior,
                top_six_observed,
                top_six_eligible,
            ),
            "top_six_adjacency": {
                "connected_pairs": connected_pairs,
                "lineup_break_count": adjacency_opportunities - connected_pairs,
                "opportunities": adjacency_opportunities,
                "prior": RUN_CONVERSION_MODEL_NEUTRAL_PRIORS[
                    "top_six_adjacency"
                ],
                "observed": adjacency_observed,
                "eligible": adjacency_observed,
            },
            "ground_ball_double_play_exposure": component(
                gdp_exposure,
                effective_pa,
                RUN_CONVERSION_MODEL_NEUTRAL_PRIORS[
                    "ground_ball_double_play_exposure"
                ],
                gdp_observed,
                gdp_observed,
            ),
            "runner_advancement": component(
                None,
                0,
                RUN_CONVERSION_MODEL_NEUTRAL_PRIORS["runner_advancement"],
                False,
                False,
            ),
        },
        "coverage": {
            "visual_players": visual_coverage,
            "lineup_size": _LINEUP_SIZE,
            "effective_plate_appearances": effective_pa,
        },
    }


def _starter_sample_evidence(profile: Mapping[str, Any]) -> dict[str, Any]:
    outs = _finite_number(profile.get("outs"), "starter profile outs")
    pitch_mix = profile.get("pitch_mix_opportunities", 0)
    if outs < 0:
        raise LiveInputError("starter profile outs must be nonnegative")
    if type(pitch_mix) is not int or pitch_mix < 0:
        raise LiveInputError(
            "starter profile pitch_mix_opportunities must be nonnegative"
        )
    exit_opportunities = profile.get("exit_opportunities", 0)
    if type(exit_opportunities) is not int or exit_opportunities < 0:
        raise LiveInputError(
            "starter profile exit_opportunities must be nonnegative"
        )
    return {
        "outs": outs,
        "pitch_mix_opportunities": pitch_mix,
        "exit_opportunities": exit_opportunities,
        "exit_history_available": exit_opportunities > 0,
    }


def _rows(value: Any, name: str, *, allow_empty: bool) -> list[Mapping[str, Any]]:
    raw = value.get("players") if isinstance(value, Mapping) else value
    if isinstance(value, Mapping) and "players" not in value and allow_empty:
        raw = []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        raise LiveInputError(f"{name} must contain a players sequence")
    rows = list(raw)
    if not rows and not allow_empty:
        raise LiveInputError(f"{name} cannot be empty")
    if any(not isinstance(row, Mapping) for row in rows):
        raise LiveInputError(f"{name} rows must be mappings")
    return rows


def _index_players(
    rows: Sequence[Mapping[str, Any]], name: str
) -> dict[str, Mapping[str, Any]]:
    indexed: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        player_id = _player_id(row, name)
        if player_id in indexed:
            raise LiveInputError(f"{name} player IDs must be unique")
        indexed[player_id] = row
    return indexed


def _is_complete_hitter_profile(row: Mapping[str, Any]) -> bool:
    expected_pa = _profile_number(row.get("expected_pa"))
    if expected_pa is None or expected_pa <= 0:
        return False
    for field in _RATE_FIELDS:
        value = _profile_number(row.get(field))
        if value is None or not 0.0 <= value <= 1.0:
            return False
    return True


def _profile_number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _player_id(row: Mapping[str, Any], name: str) -> str:
    value = row.get("player_id")
    if not isinstance(value, str) or not value.strip():
        raise LiveInputError(f"{name} player_id must be a non-empty string")
    return value.strip()


def _slot(row: Mapping[str, Any], name: str) -> int:
    value = row.get("slot", row.get("lineup_slot"))
    if type(value) is not int or not 1 <= value <= _LINEUP_SIZE:
        raise LiveInputError(f"{name} slot must be an integer from 1 through 9")
    return value


def _visual_evidence(
    row: Mapping[str, Any] | None, player_id: str
) -> dict[str, Any]:
    if row is None:
        return {
            "pitch_avg": None,
            "velocity_avg": None,
            "pitch_opportunities": 0,
            "velocity_opportunities": 0,
            "secured": False,
        }
    pitch_avg, pitch_opportunities = _response_aggregate(
        row,
        array_key="pitch_responses",
        average_keys=("pitch_avg", "pitch_type_avg", "pitch_response_avg"),
        opportunity_keys=(
            "pitch_response_sample_sum",
            "pitch_sample",
            "pitch_opportunities",
        ),
        label=f"visual_players.{player_id}.pitch",
    )
    velocity_avg, velocity_opportunities = _response_aggregate(
        row,
        array_key="velocity_responses",
        average_keys=("velocity_avg", "velocity_response_avg"),
        opportunity_keys=(
            "velocity_response_sample_sum",
            "velocity_sample",
            "velocity_opportunities",
        ),
        label=f"visual_players.{player_id}.velocity",
    )
    return {
        "pitch_avg": pitch_avg,
        "velocity_avg": velocity_avg,
        "pitch_opportunities": pitch_opportunities,
        "velocity_opportunities": velocity_opportunities,
        "secured": pitch_opportunities > 0 and velocity_opportunities > 0,
    }


def _response_aggregate(
    row: Mapping[str, Any],
    *,
    array_key: str,
    average_keys: tuple[str, ...],
    opportunity_keys: tuple[str, ...],
    label: str,
) -> tuple[float | None, int]:
    average = _first(row, *average_keys)
    opportunities = _first(row, *opportunity_keys)
    if average is not None or opportunities is not None:
        if opportunities is None:
            raise LiveInputError(f"{label} aggregate requires AVG and opportunities")
        count = _opportunities(opportunities, f"{label} opportunities")
        if count == 0:
            return None, 0
        if average is None:
            raise LiveInputError(f"{label} aggregate requires AVG and opportunities")
        return _rate(average, f"{label} AVG"), count

    responses = row.get(array_key, [])
    if not isinstance(responses, Sequence) or isinstance(
        responses, (str, bytes, bytearray)
    ):
        raise LiveInputError(f"{label} responses must be a sequence")
    weighted_sum = 0.0
    total = 0
    for response in responses:
        if not isinstance(response, Mapping):
            raise LiveInputError(f"{label} response rows must be mappings")
        response_opportunities = _opportunities(
            _first(response, "opportunities", "total", "abs"),
            f"{label} opportunities",
        )
        if response_opportunities == 0:
            continue
        response_average = _rate(
            _first(response, "avg", "average", "AVG"), f"{label} AVG"
        )
        weighted_sum = math.fsum(
            (weighted_sum, response_average * response_opportunities)
        )
        total += response_opportunities
    return (weighted_sum / total if total else None), total


def _response_array(evidence: Mapping[str, Any], family: str) -> list[dict[str, Any]]:
    average = evidence[f"{family}_avg"]
    opportunities = evidence[f"{family}_opportunities"]
    if average is None or opportunities <= 0:
        return []
    label_key = "pitch_type" if family == "pitch" else "velocity_band"
    label = "opposing_starter_mix" if family == "pitch" else "opposing_starter_velocity"
    return [{label_key: label, "avg": average, "opportunities": opportunities}]


def _response_summary(
    *,
    ordered_lineup: Sequence[Mapping[str, Any]],
    secured_profiles: set[str],
    evidence: Mapping[str, Mapping[str, Any]],
    projection: Mapping[str, Any],
    response_prior: float,
) -> dict[str, Any]:
    batter_by_slot = {row["slot"]: row for row in projection["batters"]}
    report_rows = []
    good_hitters = []
    for lineup_row in ordered_lineup:
        slot = _slot(lineup_row, "lineup")
        player_id = _player_id(lineup_row, "lineup")
        response = evidence[player_id]
        batter = batter_by_slot[slot]
        report = {
            "player_id": player_id,
            "slot": slot,
            "expected_pa": batter["expected_pa"],
            **response,
        }
        report_rows.append(report)
        matchup = batter["matchup_response"]
        if (
            player_id in secured_profiles
            and response["secured"]
            and matchup["adjusted"] > response_prior
        ):
            good_hitters.append(
                {
                    "player_id": player_id,
                    "slot": slot,
                    "pitch_avg": response["pitch_avg"],
                    "velocity_avg": response["velocity_avg"],
                    "pitch_opportunities": response["pitch_opportunities"],
                    "velocity_opportunities": response["velocity_opportunities"],
                    "confidence": matchup["confidence"],
                    "adjusted_response": matchup["adjusted"],
                }
            )
    good_hitters.sort(key=lambda row: row["adjusted_response"], reverse=True)
    return {
        "team_response_prior": response_prior,
        "full_lineup": _weighted_response_view(report_rows, response_prior),
        "top_six": _weighted_response_view(
            [row for row in report_rows if row["slot"] <= 6],
            response_prior,
        ),
        "good_hitters": good_hitters,
    }


def _weighted_response_view(
    rows: Sequence[Mapping[str, Any]], response_prior: float
) -> dict[str, Any]:
    return {
        "pitch_avg": _weighted_optional(rows, "pitch_avg", response_prior),
        "velocity_avg": _weighted_optional(
            rows, "velocity_avg", response_prior
        ),
    }


def _weighted_optional(
    rows: Sequence[Mapping[str, Any]], field: str, response_prior: float
) -> float:
    total_weight = sum(row["expected_pa"] for row in rows)
    if total_weight <= 0:
        return response_prior
    return math.fsum(
        (response_prior if row[field] is None else row[field]) * row["expected_pa"]
        for row in rows
    ) / total_weight


def _compile_cycle(
    raw: Mapping[str, Any] | None, live_config: Any
) -> tuple[dict[str, Any], tuple[str, ...]]:
    minimum_pa = _config_int(
        live_config,
        ("cycle_minimum_plate_appearances", "cycle_min_pa"),
        "cycle_minimum_plate_appearances",
        minimum=1,
    )
    prior_pa = _config_number(
        live_config,
        ("cycle_prior_plate_appearances",),
        "cycle_prior_plate_appearances",
        positive=True,
    )
    traffic_cap = _config_number(
        live_config,
        ("cycle_max_traffic_adjustment",),
        "cycle_max_traffic_adjustment",
        nonnegative=True,
    )
    damage_cap = _config_number(
        live_config,
        ("cycle_max_damage_adjustment",),
        "cycle_max_damage_adjustment",
        nonnegative=True,
    )
    if raw is None or raw == {}:
        empty = _empty_recency()
        return (
            {
                "method": "single_ewma_residual",
                "traffic_adjustment": 0.0,
                "damage_adjustment": 0.0,
                "split_reliability": 0.0,
                "overall": {"traffic": empty, "damage": empty},
                "opposing_hand": None,
            },
            ("missing_batting_cycle",),
        )
    if not isinstance(raw, Mapping):
        raise LiveInputError("batting_cycle must be a mapping")

    overall_scope = raw.get("overall", raw)
    if not isinstance(overall_scope, Mapping):
        raise LiveInputError("batting_cycle overall scope must be a mapping")
    overall = {
        metric: _metric_recency(overall_scope, metric, minimum_pa)
        for metric in ("traffic", "damage")
    }
    split_scope = _first(raw, "opposing_hand", "opponent_hand", "hand_split", "split")
    split = None
    split_pa = 0
    if split_scope is not None:
        if not isinstance(split_scope, Mapping):
            raise LiveInputError("batting_cycle opposing-hand scope must be a mapping")
        split = {
            metric: _metric_recency(split_scope, metric, minimum_pa)
            for metric in ("traffic", "damage")
        }
        split_pa = _season_opportunities(split_scope)
    reliability = _stable_reliability(split_pa, prior_pa) if split is not None else 0.0

    residuals = {}
    for metric in ("traffic", "damage"):
        overall_residual = overall[metric]["ewma_residual"]
        split_residual = (
            split[metric]["ewma_residual"] if split is not None else overall_residual
        )
        residuals[metric] = math.fsum(
            (
                overall_residual * (1.0 - reliability),
                split_residual * reliability,
            )
        )
    return (
        {
            "method": "single_ewma_residual",
            "traffic_adjustment": _clamp(
                residuals["traffic"], -traffic_cap, traffic_cap
            ),
            "damage_adjustment": _clamp(
                residuals["damage"], -damage_cap, damage_cap
            ),
            "split_reliability": reliability,
            "overall": overall,
            "opposing_hand": split,
        },
        (),
    )


def _metric_recency(
    scope: Mapping[str, Any], metric: str, minimum_pa: int
) -> dict[str, Any]:
    change_key = f"{metric}_change"
    rate_key = f"{metric}_rate"
    if change_key in scope or rate_key in scope:
        current = _rate(scope.get(rate_key), f"batting_cycle.{rate_key}")
        change = _finite_number(
            scope.get(change_key, 0.0), f"batting_cycle.{change_key}"
        )
        baseline = current - change
        if not 0.0 <= baseline <= 1.0:
            raise LiveInputError(f"batting_cycle {metric} season baseline is invalid")
        opportunities = _opportunities(
            _first(scope, "plate_appearances", "opportunities", "pa"),
            "batting_cycle plate appearances",
        )
        return build_recency_features(
            season={"rate": baseline, "opportunities": opportunities},
            windows={
                "current": {
                    "rate": current,
                    "opportunities": opportunities,
                    "days_ago": 0,
                }
            },
            half_life_days=_EWMA_HALF_LIFE_DAYS,
            minimum_opportunities=minimum_pa,
        )

    season = scope.get("season")
    if not isinstance(season, Mapping):
        raise LiveInputError(f"batting_cycle {metric} requires a season mapping")
    season_input = _cycle_rate_input(season, metric, "season")
    raw_windows = scope.get("windows")
    if raw_windows is None:
        raw_windows = {
            key: value
            for key, value in scope.items()
            if key != "season" and isinstance(value, Mapping)
        }
    if not isinstance(raw_windows, Mapping):
        raise LiveInputError("batting_cycle windows must be a mapping")
    windows = {}
    seen_labels = set()
    for label, value in raw_windows.items():
        if not isinstance(label, str) or not isinstance(value, Mapping):
            raise LiveInputError("batting_cycle window entries must be named mappings")
        canonical_label = _canonical_window_label(label)
        if canonical_label in seen_labels:
            raise LiveInputError("batting_cycle window labels must be unique")
        seen_labels.add(canonical_label)
        if not _has_cycle_metric(value, metric):
            continue
        windows[canonical_label] = _cycle_rate_input(value, metric, label)
    windows = _disjoint_cycle_windows(
        windows,
        season=season_input,
        minimum_opportunities=minimum_pa,
    )
    return build_recency_features(
        season=season_input,
        windows=windows,
        half_life_days=_EWMA_HALF_LIFE_DAYS,
        minimum_opportunities=minimum_pa,
    )


def _disjoint_cycle_windows(
    windows: Mapping[str, Mapping[str, Any]],
    *,
    season: Mapping[str, Any],
    minimum_opportunities: int,
) -> dict[str, dict[str, Any]]:
    cumulative = sorted(
        (
            (days, label, dict(row))
            for label, row in windows.items()
            if (days := _cycle_window_days(label)) is not None
        ),
        reverse=True,
    )
    if not cumulative:
        return {label: dict(row) for label, row in windows.items()}
    _cumulative_cycle_difference(season, cumulative[0][2])
    for wider, narrower in zip(cumulative, cumulative[1:]):
        _cumulative_cycle_difference(wider[2], narrower[2])

    report_only_three_day = None
    modeled = []
    for days, label, row in cumulative:
        if days == 3 and row["opportunities"] < minimum_opportunities:
            report_only_three_day = (label, row)
        else:
            modeled.append((days, label, row))

    disjoint = {
        label: dict(row)
        for label, row in windows.items()
        if _cycle_window_days(label) is None
    }
    for wider, narrower in zip(modeled, modeled[1:]):
        row = _cumulative_cycle_difference(wider[2], narrower[2])
        if row is not None:
            disjoint[wider[1]] = row
    if modeled:
        disjoint[modeled[-1][1]] = dict(modeled[-1][2])
    if report_only_three_day is not None:
        disjoint[report_only_three_day[0]] = dict(report_only_three_day[1])
    return disjoint


def _cumulative_cycle_difference(
    wider: Mapping[str, Any], narrower: Mapping[str, Any]
) -> dict[str, Any] | None:
    opportunities = wider["opportunities"] - narrower["opportunities"]
    numerator = math.fsum(
        (
            wider["rate"] * wider["opportunities"],
            -narrower["rate"] * narrower["opportunities"],
        )
    )
    tolerance = 1e-12 * max(
        1.0,
        wider["opportunities"],
        abs(wider["rate"] * wider["opportunities"]),
        abs(narrower["rate"] * narrower["opportunities"]),
    )
    if opportunities < 0:
        raise LiveInputError(
            "cumulative cycle opportunities must decrease with shorter windows"
        )
    if numerator < -tolerance or numerator > opportunities + tolerance:
        raise LiveInputError("cumulative cycle weighted numerators are incoherent")
    if opportunities == 0:
        if abs(numerator) > tolerance:
            raise LiveInputError(
                "cumulative cycle identical opportunities require identical rates"
            )
        return None
    result = dict(wider)
    result["rate"] = _clamp(numerator / opportunities, 0.0, 1.0)
    result["opportunities"] = opportunities
    return result


def _cycle_window_days(label: str) -> int | None:
    canonical = canonical_recency_label(label)
    digits = canonical.removesuffix("day") if canonical.endswith("day") else ""
    return int(digits) if digits.isdigit() else None


def _cycle_rate_input(
    row: Mapping[str, Any], metric: str, label: str
) -> dict[str, Any]:
    nested = row.get(metric)
    source = nested if isinstance(nested, Mapping) else row
    rate_value = _first(source, f"{metric}_rate", "rate", "avg", "observed")
    opportunities = _opportunities(
        _first(source, "plate_appearances", "opportunities", "pa", "n", "sample"),
        f"batting_cycle {label} opportunities",
    )
    result = {
        "rate": _rate(rate_value, f"batting_cycle {label} {metric} rate"),
        "opportunities": opportunities,
    }
    days_ago = row.get("days_ago")
    if days_ago is not None:
        result["days_ago"] = max(
            0.0, _finite_number(days_ago, f"batting_cycle {label} days_ago")
        )
    return result


def _has_cycle_metric(row: Mapping[str, Any], metric: str) -> bool:
    return metric in row or f"{metric}_rate" in row


def _canonical_window_label(value: str) -> str:
    return canonical_recency_label(value)


def _season_opportunities(scope: Mapping[str, Any]) -> int:
    season = scope.get("season")
    source = season if isinstance(season, Mapping) else scope
    nested = source.get("traffic")
    source = nested if isinstance(nested, Mapping) else source
    return _opportunities(
        _first(source, "plate_appearances", "opportunities", "pa", "n", "sample"),
        "batting_cycle opposing-hand season opportunities",
    )


def _empty_recency() -> dict[str, Any]:
    return {
        "season_baseline": 0.0,
        "ewma_residual": 0.0,
        "opportunities": 0,
        "uncertainty": 1.0,
        "three_day_descriptive": None,
        "three_day_sample_eligible": False,
        "three_day_model_eligible": False,
        "three_day_cold_suppressed": False,
    }


def _team_response_prior(priors: Any) -> float:
    means = getattr(priors, "label_means", priors)
    if not isinstance(means, Mapping):
        raise LiveInputError("priors must provide fitted label means")
    team = means.get("team-game-segment", {})
    if not isinstance(team, Mapping):
        raise LiveInputError("team-game-segment priors must be a mapping")
    for key in ("response", "response_rate", "matchup_response"):
        if key in team:
            return _rate(team[key], f"team-game-segment.{key}")
    return float(_DEFAULT_LEAGUE["response"])


def _team_run_conversion_prior(priors: Any) -> float:
    team = _prior_family(priors, "team-game-segment")
    traffic = _positive_number(
        team.get("traffic"), "team-game-segment.traffic"
    )
    runs = _finite_number(team.get("runs"), "team-game-segment.runs")
    if runs < 0:
        raise LiveInputError("team-game-segment.runs must be nonnegative")
    return _rate(runs / traffic, "team-game-segment run conversion")


def _response_prior_strength(priors: Any) -> float:
    value = getattr(priors, "response_prior_strength", None)
    if value is None and isinstance(priors, Mapping):
        value = priors.get("response_prior_strength", 40.0)
    return _positive_number(value, "response prior strength")


def _legacy_first_five_calibration() -> dict[str, Any]:
    return {
        "schema_version": "first-five-calibration-runtime.v1",
        "status": "legacy_uncalibrated",
        "artifact_sha256": None,
        "effective_share": 5.0 / 9.0,
        "source_quality_reason": "first_five_calibration_artifact_unavailable",
    }


def _compile_first_five_calibration(
    *,
    bundle: LiveSourceBundle,
    live_config: Any,
    scheduled_first_pitch: datetime,
    park_id: str,
    away_starter: Mapping[str, Any],
    home_starter: Mapping[str, Any],
) -> dict[str, Any]:
    # Imported lazily because calibration_data reuses the live compiler when it
    # rebuilds trusted training rows.
    from .first_five_calibration import load_first_five_calibration

    unavailable = _legacy_first_five_calibration()
    relative = _config_raw(
        live_config,
        ("first_five_calibration_artifact",),
        "first_five_calibration_artifact",
    )
    max_age_days = _config_int(
        live_config,
        ("calibration_artifact_max_age_days",),
        "calibration_artifact_max_age_days",
        minimum=0,
    )
    if type(relative) is not str:
        raise LiveInputError("first_five_calibration_artifact is invalid")
    path = PurePosixPath(relative)
    if (
        path.is_absolute()
        or path.as_posix() != relative
        or path.parts[:2] != ("data", "fitted")
        or path.name != "first-five-calibration-v1.json"
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise LiveInputError("first_five_calibration_artifact is invalid")
    try:
        snapshot = _read_first_five_calibration_bytes(
            bundle.repository_root,
            path,
        )
        calibration = load_first_five_calibration(
            snapshot,
            scheduled_first_pitch=scheduled_first_pitch,
            max_age_days=max_age_days,
        )
        shares = {
            "away": calibration.effective_share(
                park_id,
                _starter_entry_band(home_starter),
            ),
            "home": calibration.effective_share(
                park_id,
                _starter_entry_band(away_starter),
            ),
        }
    except (OSError, ValueError):
        return unavailable
    return {
        "schema_version": "first-five-calibration-runtime.v1",
        "status": "calibrated",
        "artifact_sha256": calibration.sha256,
        "effective_share": shares,
        "calibration_confidence": calibration.calibration_confidence,
        "bootstrap_standard_error": calibration.bootstrap_standard_error,
        "source_quality_reason": None,
    }


def _compile_run_conversion_gate(
    *,
    bundle: LiveSourceBundle,
    live_config: Any,
    scheduled_first_pitch: datetime,
    home_offense: CompiledComponent,
    away_offense: CompiledComponent,
) -> dict[str, Any]:
    relative = _config_raw(
        live_config,
        ("run_conversion_support_artifact",),
        "run_conversion_support_artifact",
    )
    max_age_days = _config_int(
        live_config,
        ("calibration_artifact_max_age_days",),
        "calibration_artifact_max_age_days",
        minimum=0,
    )
    if type(relative) is not str:
        raise LiveInputError("run_conversion_support_artifact is invalid")
    path = PurePosixPath(relative)
    if (
        path.is_absolute()
        or path.as_posix() != relative
        or path.parts[:2] != ("data", "fitted")
        or path.name != "run-conversion-support-v1.json"
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise LiveInputError("run_conversion_support_artifact is invalid")
    artifact = None
    try:
        snapshot = _read_first_five_calibration_bytes(
            bundle.repository_root,
            path,
        )
        artifact = load_run_conversion_support(
            snapshot,
            scheduled_first_pitch=scheduled_first_pitch,
            max_age_days=max_age_days,
        )
    except (OSError, ValueError):
        artifact = None
    return build_run_conversion_gate(
        home_offense.detail["run_conversion_evidence"],
        away_offense.detail["run_conversion_evidence"],
        artifact,
    )


def _validate_calibrated_offense_input(
    offense: Mapping[str, Any], side: str, team_id: str
) -> None:
    value = offense.get("full_lineup_expected_runs")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < 0.0
    ):
        raise LiveInputError(
            f"calibrated first-five {side} offense input is invalid"
        )
    try:
        validate_compiled_offense_lineage(offense, team_id, side=side)
    except ValueError as error:
        raise LiveInputError(str(error)) from error


def _scoped_offense_sources(
    *,
    game_id: str,
    side: str,
    team_id: str,
    final_source_id: str,
    evidence_source_id: str,
    visual_source_id: str | None,
    lineup: Mapping[str, Any],
    evidence: Mapping[str, Any],
) -> tuple[dict[str, str], ...]:
    """Bind offense lineage to source-derived, team-local input scopes."""

    scoped = [
        _scoped_offense_source(
            final_source_id,
            game_id,
            side,
            "lineup",
            {
                "team_id": team_id,
                "lineup": [
                    {"slot": row["slot"], "player_id": row["player_id"]}
                    for row in lineup["players"]
                ],
            },
        )
    ]
    evidence_material = {
        "team_id": team_id,
        "hitters": evidence.get("hitters"),
        "batting_cycle": evidence.get("batting_cycle"),
    }
    if visual_source_id is None:
        evidence_material["visual"] = evidence.get("visual")
    scoped.append(
        _scoped_offense_source(
            evidence_source_id,
            game_id,
            side,
            "offense",
            evidence_material,
        )
    )
    if visual_source_id is not None:
        scoped.append(
            _scoped_offense_source(
                visual_source_id,
                game_id,
                side,
                "visual",
                {"team_id": team_id, "visual": evidence.get("visual")},
            )
        )
    return tuple(scoped)


def _scoped_offense_source(
    source_id: str,
    game_id: str,
    side: str,
    lane: str,
    material: Mapping[str, Any],
) -> dict[str, str]:
    return {
        "source_id": f"{source_id}#{game_id}:{side}:{lane}",
        "sha256": canonical_json_hash(material),
    }


def _bind_offense_lineage(
    offense: Mapping[str, Any],
    side: str,
    team_id: str,
    sources: Sequence[Mapping[str, str]],
    fitted_artifact_hash: str,
) -> dict[str, Any]:
    result = dict(offense)
    if "full_lineup_expected_runs" not in result:
        raise LiveInputError(
            f"calibrated first-five {side} offense input is invalid"
        )
    result["full_lineup_expected_runs_lineage"] = (
        build_compiled_offense_lineage(
            result,
            team_id,
            list(sources),
            fitted_artifact_hash,
        )
    )
    return result


def _read_first_five_calibration_bytes(
    repository_root: Path,
    relative: PurePosixPath,
) -> bytes:
    from .training_store import (
        open_regular_at,
        open_root_handle,
        read_descriptor,
        verify_entry,
    )

    root = Path(repository_root).resolve(strict=True)
    target = root.joinpath(*relative.parts)
    parent = open_root_handle(target.parent)
    try:
        descriptor = open_regular_at(parent.root_fd, target.name)
        try:
            data = read_descriptor(
                descriptor,
                _MAX_FIRST_FIVE_CALIBRATION_BYTES,
            )
            verify_entry(parent.root_fd, target.name, descriptor)
            parent.verify()
            return data
        finally:
            os.close(descriptor)
    finally:
        parent.close()


def _starter_entry_band(starter: Mapping[str, Any]) -> str:
    outs = _finite_number(starter.get("expected_outs"), "starter expected_outs")
    if outs < 15.0:
        return "early"
    return str(min(9, math.floor(outs / 3.0) + 1))


def _config_int(
    config: Any,
    names: tuple[str, ...],
    label: str,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    value = _config_raw(config, names, label)
    if type(value) is not int or value < minimum or (
        maximum is not None and value > maximum
    ):
        raise LiveInputError(f"{label} is invalid")
    return value


def _config_number(
    config: Any,
    names: tuple[str, ...],
    label: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> float:
    value = _finite_number(_config_raw(config, names, label), label)
    if positive and value <= 0:
        raise LiveInputError(f"{label} must be positive")
    if nonnegative and value < 0:
        raise LiveInputError(f"{label} must be nonnegative")
    return value


def _config_raw(config: Any, names: tuple[str, ...], label: str) -> Any:
    for name in names:
        if isinstance(config, Mapping) and name in config:
            return config[name]
        if hasattr(config, name):
            return getattr(config, name)
    raise LiveInputError(f"live_config is missing {label}")


def _stable_reliability(opportunities: int, prior: float) -> float:
    scale = max(float(opportunities), prior)
    denominator = opportunities / scale + prior / scale
    return (opportunities / scale) / denominator


def _opportunities(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise LiveInputError(f"{name} must be a nonnegative integer")
    try:
        finite = math.isfinite(float(value))
    except OverflowError as error:
        raise LiveInputError(f"{name} must be finite") from error
    if not finite:
        raise LiveInputError(f"{name} must be finite")
    return value


def _positive_number(value: Any, name: str) -> float:
    number = _finite_number(value, name)
    if number <= 0:
        raise LiveInputError(f"{name} must be positive")
    return number


def _finite_number(value: Any, name: str) -> float:
    if type(value) not in (int, float):
        raise LiveInputError(f"{name} must be a finite number")
    try:
        number = float(value)
    except OverflowError as error:
        raise LiveInputError(f"{name} must be a finite number") from error
    if not math.isfinite(number):
        raise LiveInputError(f"{name} must be a finite number")
    return number


def _rate(value: Any, name: str) -> float:
    number = _finite_number(value, name)
    if not 0.0 <= number <= 1.0:
        raise LiveInputError(f"{name} must be between 0 and 1")
    return number


def _first(row: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in row:
            return row[name]
    return None


def _bounded(value: float) -> float:
    return _clamp(float(value), 0.0, 1.0)


def _clamp(value: float, low: float, high: float) -> float:
    if not math.isfinite(float(value)):
        raise LiveInputError("bounded value must be finite")
    return max(low, min(high, float(value)))
