#!/usr/bin/env python3
"""Estimate maximum drawdown percentiles from a completed return series."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.ensemble_curve import equity_curve_from_result
from lib.metrics import bootstrap_drawdowns


def read_returns(path, rank):
    with path.open(encoding="utf-8") as source:
        data = json.load(source)
    if not isinstance(data, (dict, list)):
        raise ValueError("expected a JSON array of returns or a saved backtest result")
    metadata = {"source": str(path)}
    if isinstance(data, dict) and data.get("type") == "sweep":
        metadata["rank"] = rank
    elif rank != 1:
        raise ValueError("--rank only applies to a sweep")
    if isinstance(data, list):
        return data, metadata

    curve, _ = equity_curve_from_result(data, path=str(path), rank=rank)
    if curve.values[0] <= 0:
        raise ValueError("starting portfolio value must be positive")
    return curve.period_returns(), metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="JSON array of simple returns or a saved single or sweep result")
    parser.add_argument("--rank", type=int, default=1, help="Detailed sweep rank (default 1)")
    parser.add_argument("--seed", type=int, required=True, help="Non-negative integer seed")
    parser.add_argument("--block-size", type=int, required=True, help="Consecutive return periods per block")
    parser.add_argument("--runs", type=int, default=1000, help="Number of resampled paths (default 1000)")
    parser.add_argument("--output", type=Path, help="Create a new report file (default stdout)")
    args = parser.parse_args()

    try:
        returns, source = read_returns(args.source, args.rank)
        report = bootstrap_drawdowns(returns, seed=args.seed, block_size=args.block_size, runs=args.runs)
        text = json.dumps({**source, **report}, indent=2, allow_nan=False)
        if args.output:
            with args.output.open("x", encoding="utf-8") as output:
                print(text, file=output)
        else:
            print(text)
    except (OSError, ValueError, LookupError, TypeError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
