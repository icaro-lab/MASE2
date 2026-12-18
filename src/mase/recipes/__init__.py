"""Run a scripted example from the command line."""

import argparse
from collections.abc import Callable
from pathlib import Path

from mase.application import RunRequest, run_scripted


def run_example(factory: Callable[[], RunRequest], description: str | None) -> int:
    """Save a run and print its status."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run_scripted(factory(), args.output.resolve())
    print(result.status.model_dump_json(indent=2))
    return int(result.failed)
