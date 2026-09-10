#!/usr/bin/env python3
"""Repository-root bootstrap for the KBO model V2 CLI and shadow commands."""

from pathlib import Path
import sys


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from analysis_tools.model_v2.cli import main


COMMANDS = (
    "build-manifest",
    "build-first-five-monitor",
    "cache-sources",
    "preflight-sources",
    "build-training-data",
    "calibration-preflight",
    "fit-first-five-calibration",
    "fit-handoff-residual",
    "fit-run-conversion-support",
    "replay-repeated-error-calibration",
    "evaluate-repeated-error-calibration",
    "build-reference-stats",
    "validate-reference-stats",
    "backfill",
    "validate-audit",
    "fit",
    "build-thresholds",
    "project",
    "project-slate",
    "start-shadow",
    "capture-v1",
    "enroll-shadow",
    "attach-postgame",
    "grade",
    "report-audit",
    "evaluate",
    "promotion",
)

__all__ = ["COMMANDS", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
