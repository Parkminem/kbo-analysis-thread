#!/usr/bin/env python3
"""Repository-root bootstrap for the KBO model V2 CLI, including projection commands."""

from pathlib import Path
import sys


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from analysis_tools.model_v2.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
