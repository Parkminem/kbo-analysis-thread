"""Resource-constrained worker for untrusted training publication validation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import resource
import sys


MAX_ADDRESS_SPACE = 4 * 1024 * 1024 * 1024
MAX_OUTPUT_FILE = 16 * 1024 * 1024
MAX_CPU_SECONDS = 240


def _apply_limits() -> None:
    try:
        resource.setrlimit(resource.RLIMIT_AS, (MAX_ADDRESS_SPACE, MAX_ADDRESS_SPACE))
    except ValueError:
        # Darwin commonly starts Python with mappings above a practical RSS cap;
        # the parent enforces that cap with a resident-memory watchdog instead.
        pass
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT_FILE, MAX_OUTPUT_FILE))
    resource.setrlimit(resource.RLIMIT_CPU, (MAX_CPU_SECONDS, MAX_CPU_SECONDS))
    os.umask(0o077)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (2, 3) or args[0] != "validate":
        print("error: invalid constrained training worker invocation", file=sys.stderr)
        return 2
    _apply_limits()
    try:
        from analysis_tools.model_v2.training_data import read_training_dataset

        expected = args[2] if len(args) == 3 else None
        dataset = read_training_dataset(Path(args[1]), expected_builder_commit=expected)
        print(json.dumps({
            "builder_commit": dataset.builder_commit,
            "row_counts": dataset.row_counts,
            "training_hash": dataset.training_hash,
        }, sort_keys=True, separators=(",", ":")))
        return 0
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
