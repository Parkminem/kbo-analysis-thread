"""Pregame adapters for existing non-scoring V2 input predicates."""

from analysis_tools.model_v2.live_input import (
    _is_complete_hitter_profile as _v2_is_complete_hitter_profile,
)


def is_complete_hitter_profile(row):
    return _v2_is_complete_hitter_profile(row)
