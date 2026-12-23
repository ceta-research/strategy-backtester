#!/usr/bin/env python3
"""Package, validate or run a trusted Python signal offline."""

import argparse
import json
import sys
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.strategy_artifact import package_strategy, run_signal, validate_package


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("pack", help="Validate one Python file and create a strategy artifact")
    pack.add_argument("source", type=Path)
    pack.add_argument("artifact", type=Path)
    pack.add_argument("--entry-point", default="signal", help="Function to call (default: signal)")
    check = commands.add_parser("validate", help="Check an artifact without executing its source")
    check.add_argument("artifact", type=Path)
    run = commands.add_parser("run", help="Execute trusted Python locally with your permissions")
    run.add_argument("artifact", type=Path)
    run.add_argument("inputs", type=Path)
    args = parser.parse_args()

    try:
        if args.command == "pack":
            artifact = package_strategy(args.source.read_text(encoding="utf-8"), args.entry_point)
            with args.artifact.open("x", encoding="utf-8") as output:
                json.dump(artifact, output, indent=2)
                output.write("\n")
            return

        artifact = json.loads(args.artifact.read_text(encoding="utf-8"))
        if args.command == "validate":
            validate_package(artifact)
            print(f"Valid entry point: {artifact['entry_point']}")
            return

        data = json.loads(args.inputs.read_text(encoding="utf-8"))
        with redirect_stdout(sys.stderr):
            targets = run_signal(artifact, data)
        result = {"as_of_epoch": data["as_of_epoch"], "target_weights": [asdict(t) for t in targets]}
        print(json.dumps(result))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
