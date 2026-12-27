#!/usr/bin/env python3
"""Estimate fees and implementation shortfall for one recorded run. Print JSON to stdout."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.backtest_result import read_analysis_source, select_result_row
from lib.implementation_shortfall import estimate_shortfall


def read_trades(path, rank):
    data, source = read_analysis_source(path, rank, "trades")
    if isinstance(data, list):
        return data, source

    row = select_result_row(data, path=str(path), rank=rank)
    trades = row.get("trades")
    if not isinstance(trades, list):
        raise ValueError("selected run needs a trades array")
    summary = row.get("summary", {})
    if not isinstance(summary, dict):
        raise ValueError("expected a summary object")
    if row.get("compacted") or summary.get("total_trades", len(trades)) != len(trades):
        raise ValueError("incomplete or compacted trades, use a detailed result")
    return trades, source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="JSON trades array, single result or sweep")
    parser.add_argument("--rank", type=int, default=1, help="Detailed sweep rank (default 1)")
    parser.add_argument("--volumes", type=Path, help="JSON array of symbol, epoch and volume in shares")
    parser.add_argument("--participation-pct", type=float, required=True, help="Maximum percent of each bar's volume")
    parser.add_argument("--slippage-bps", type=float, required=True, help="Slippage per side in basis points")
    parser.add_argument("--fee-bps", type=float, help="Fee per side in basis points (default prorates recorded charges)")
    args = parser.parse_args()

    try:
        trades, source = read_trades(args.source, args.rank)
        volumes = []
        if args.volumes:
            volumes = json.loads(args.volumes.read_text(encoding="utf-8"))
            if not isinstance(volumes, list):
                raise ValueError("expected a JSON array of volumes")
            source["volumes"] = str(args.volumes)
        report = estimate_shortfall(trades, volumes=volumes, participation_pct=args.participation_pct,
                                    slippage_bps=args.slippage_bps, fee_bps=args.fee_bps)
        print(json.dumps({**source, **report}, indent=2, allow_nan=False))
    except (OSError, ValueError, IndexError, ArithmeticError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
