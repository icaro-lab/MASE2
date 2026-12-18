"""Run the neutral counter through the application API."""

import argparse
import json
from pathlib import Path

from package import make_request

from mase import run_scripted


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--target", type=int, default=2)
    args = parser.parse_args()
    result = run_scripted(make_request(args.target), args.output.resolve())
    print(json.dumps(result.status.model_dump(mode="json"), indent=2))
    return int(result.failed)


if __name__ == "__main__":
    raise SystemExit(main())
