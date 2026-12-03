#!/usr/bin/env python3
"""Run one arm of the catalog_realism study for one catalog default.

Usage: run_arm.py STRATEGY ARM --out DIR --cache DIR [--replay-only] [--expect RESULT_JSON]
                  [--compare-orders ORDERS_PARQUET]

Writes into --out: meta.json (before the fetch, then again at the end), result.json, orders.parquet.
Every query goes through the snapshot cache in --cache; --replay-only makes a miss an error.
--expect compares this run's result.json with another (the trades, the equity curve and every summary
field). --compare-orders compares this run's orders with another run's (see oracle.py).
Exits 0 with a result, 1 without one.
"""
import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
import urllib.parse
from contextlib import ExitStack

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [ROOT, HERE]

import polars as pl  # noqa: E402

import arms  # noqa: E402
import cache  # noqa: E402
import harness  # noqa: E402
import oracle  # noqa: E402
import patches  # noqa: E402
from engine.signals import base  # noqa: E402


def _git(*args):
    return subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True).stdout.strip()


def _dump(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, default=str)


def compare_results(path_a, path_b):
    """Equality of two result.json files, field by field where they differ."""
    with open(path_a, "rb") as f:
        raw_a = f.read()
    with open(path_b, "rb") as f:
        raw_b = f.read()
    a, b = json.loads(raw_a), json.loads(raw_b)
    da, db = a["detailed"][0], b["detailed"][0]
    key = lambda t: (t.get("symbol"), t["entry_epoch"], t["exit_epoch"], t["entry_price"], t["exit_price"], t["quantity"])
    summary_diff = {k: [da["summary"].get(k), db["summary"].get(k)]
                    for k in set(da["summary"]) | set(db["summary"]) if da["summary"].get(k) != db["summary"].get(k)}
    return {"equal_bytes": raw_a == raw_b, "equal_json": a == b,
            "trades_equal": sorted(map(key, da["trades"])) == sorted(map(key, db["trades"])),
            "equity_equal": da["equity_curve"] == db["equity_curve"], "summary_diff": summary_diff,
            "costs": [da.get("costs"), db.get("costs")] if da.get("costs") != db.get("costs") else None}


def order_counts(df):
    return {"orders": df.height, "same_day_orders": df.filter(pl.col("entry_epoch") == pl.col("exit_epoch")).height}


def _initial_meta(a, spec):
    base_cfg = arms.load_base(a.strategy)
    meta = {
        "strategy": a.strategy, "arm": a.arm, "replay_only": a.replay_only,
        "config_sha256": hashlib.sha256(json.dumps(spec.cfg, sort_keys=True).encode()).hexdigest(),
        "changed_keys": sorted(arms.changed_keys(base_cfg, spec.cfg)), "expected_keys": sorted(spec.expected_keys),
        "lag": spec.lag, "next_open_patch": spec.next_open_patch, "plain": spec.plain,
        "window": {k: spec.cfg["static"][k] for k in ("start_epoch", "end_epoch", "prefetch_days", "data_provider")},
        "engine_head": _git("rev-parse", "HEAD"), "engine_dirty": _git("status", "--porcelain", "engine", "lib", "run.py"),
        "engine_trees": {d: _git("rev-parse", f"HEAD:{d}") for d in ("engine", "lib", "run.py")},
        "python": platform.python_version(), "polars": pl.__version__,
        "pythonhashseed": os.environ.get("PYTHONHASHSEED"),
        "api_host": urllib.parse.urlsplit(os.environ.get("CR_BASE_URL", "")).hostname,
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    meta["keys_ok"] = meta["changed_keys"] == meta["expected_keys"]
    return meta


def _finish(a, meta, sweep, box):
    """Save the orders, the comparisons and result.json; True when the run has a result."""
    if box.get("orders") is not None:
        box["orders"].write_parquet(os.path.join(a.out, "orders.parquet"))
        meta["order_counts"] = order_counts(box["orders"])
        if a.compare_orders:
            meta["orders_vs"] = oracle.compare(pl.read_parquet(a.compare_orders), box["orders"], box["bars"])
    result = os.path.join(a.out, "result.json")
    if sweep.configs:
        sweep.save(result, catalog=False)
        if a.expect:
            meta["gate"] = compare_results(result, a.expect)
    else:
        meta["no_result_reason"] = sweep.no_result_reason
    return bool(sweep.configs)


def main(argv=None, provider=None):
    p = argparse.ArgumentParser()
    p.add_argument("strategy")
    p.add_argument("arm")
    p.add_argument("--out", required=True)
    p.add_argument("--cache", required=True)
    p.add_argument("--replay-only", action="store_true")
    p.add_argument("--expect")
    p.add_argument("--compare-orders")
    a = p.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    spec = arms.build(a.strategy, a.arm)
    meta_path = os.path.join(a.out, "meta.json")
    meta = _initial_meta(a, spec)
    t0 = time.time()
    with ExitStack() as stack:
        stats = stack.enter_context(cache.installed(a.cache, replay_only=a.replay_only))
        patched = stack.enter_context(patches.next_open(a.strategy)) if spec.next_open_patch else None
        if spec.lag is not None:
            stack.enter_context(patches.lag(spec.lag, extra=[patched] if patched else []))
        meta["generator_module"] = base._STRATEGY_REGISTRY[a.strategy].__module__
        if a.strategy in patches.LAG_READERS:
            meta["lag_in_effect"] = patches.lag_in_effect(a.strategy)
        if spec.next_open_patch:
            meta["patches"] = [name for name, _, _ in patches.SNIPPETS[a.strategy]]
            meta["patched_source_sha256"] = patches.source_hashes()[a.strategy]
        meta["cache"] = stats
        _dump(meta_path, meta)
        try:
            sweep, box = harness.run_config(spec.cfg, provider, a.out, capture=not spec.plain)
        except Exception as e:
            meta.update(error=f"{type(e).__name__}: {str(e)[:300]}", seconds=round(time.time() - t0, 1))
            _dump(meta_path, meta)
            raise
    meta["seconds"] = round(time.time() - t0, 1)
    ok = _finish(a, meta, sweep, box)
    _dump(meta_path, meta)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
