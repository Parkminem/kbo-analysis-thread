#!/usr/bin/env python3
"""Compatibility imports for the retired daily V2 replay bundle builder."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from analysis_tools.pregame_pipeline.bundle import (
    _bullpen_role_history,
    build_bullpen_profile,
    build_game_context_bundle,
    choose_statiz_row,
    excluded_visual_names,
    index_naver_pitcher_history,
    innings_to_outs,
    stabilize_rate,
)


def build_bundle(repo: Path, date_root: Path, output: Path, fitted: Path) -> dict:
    """Retain the callable legacy surface while directing work to finalize.

    Frozen inputs must be selected by the final-lineup pipeline before bundle
    creation. This compatibility entry point deliberately cannot recreate a
    dated source selection from arbitrary legacy paths.
    """

    del repo, date_root, output, fitted
    raise RuntimeError(
        "build_daily_v2_bundle is a compatibility wrapper; use "
        "tools/pregame_pipeline.py finalize"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--date-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fitted", type=Path, default=Path("data/fitted/v2-initial.json"))
    args = parser.parse_args()
    print(
        "Deprecated: use tools/pregame_pipeline.py finalize",
        file=sys.stderr,
    )
    result = build_bundle(
        args.repo.resolve(), args.date_root.resolve(), args.output.resolve(), args.fitted.resolve()
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
