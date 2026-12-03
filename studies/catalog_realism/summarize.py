#!/usr/bin/env python3
"""Tables and checks for the catalog_realism runs.

Usage: summarize.py RUNS_DIR --cache DIR --md OUT.md --json OUT.json [--slippage-ref DIR]

RUNS_DIR holds one folder per run (meta.json, result.json). For each strategy: one row per arm with the
card metrics, the delta against the arm's comparator and whether it is material (it must clear both the
threshold and the placebo spread), the baseline sliced from the 2011-window start, the gates, the order
comparisons, the slippage identity, and the trades that span a split nse_charting_day still prints raw.
--slippage-ref DIR/<strategy>/{before,after}.json adds the engine's slippage-in-trades change as two rows.
"""
import argparse
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]

import polars as pl  # noqa: E402

import arms  # noqa: E402
import fetch_splits  # noqa: E402
from engine.charges import calculate_charges  # noqa: E402
from engine.charting_repairs import detect_raw_events  # noqa: E402
from lib.backtest_result import BacktestResult  # noqa: E402

METRICS = ["cagr", "max_drawdown", "sharpe_ratio", "calmar_ratio", "total_trades", "win_rate", "profit_factor"]
THRESHOLDS = {"cagr": 0.005, "max_drawdown": 0.02, "sharpe_ratio": 0.1, "calmar_ratio": 0.1}
TRADES_THRESHOLD = 0.05  # relative
ROW_ORDER = ["B", "B-slice", "PL7", "PLM", "W", "WMIN", "P", "L60", "L120", "L180", "X", "N", "NX", "A", "A60", "R",
             "S-before", "S-after"]
WHAT = {"B": "form default", "B-slice": "B from W's start", "PL7": "placebo: start +7 days", "PLM": "placebo: margin +1%",
        "W": "fetch from 2011, form prefetch", "WMIN": "fetch from 2011, trimmed prefetch",
        "P": "W's start, raw-era warm-up", "L60": "lag 60", "L120": "lag 120", "L180": "lag 180",
        "X": "exits first", "N": "next-open fills", "NX": "next-open + exits first",
        "A": "all (lag 120)", "A60": "all (lag 60)", "R": "repaired provider", "G1A": "plain engine replay",
        "S-before": "engine without slippage in trades", "S-after": "engine with slippage in trades"}
SLIPPAGE_RATE = 0.0005  # the pipeline's default; the form sends none


def metrics(res):
    d = res["detailed"][0]
    return {**{k: d["summary"].get(k) for k in METRICS}, "total_cost": d["costs"].get("total_cost")}


def _sell_cost(t):
    value = t["quantity"] * t["exit_price"]
    exchange = (t.get("symbol") or "NSE:").split(":")[0] or "NSE"
    return calculate_charges(exchange, value, segment="EQUITY", trade_type="DELIVERY",
                             which_side="SELL_SIDE") + value * SLIPPAGE_RATE


def slippage_identity(res):
    """Σ trade net P&L against the equity curve. The curve's last point is logged before the end-of-run
    force-close, so those trades' sell charges and slippage are the expected gap; anything else is not."""
    d = res["detailed"][0]
    trades = d["trades"]
    eos = [t for t in trades if t.get("exit_reason") == "end_of_sim"]
    gap = sum(t["net_pnl"] for t in trades) - (d["equity_curve"][-1]["value"] - res["meta"]["capital"]
                                               - sum(map(_sell_cost, eos)))
    tol = 0.01 * (len(trades) + 1)
    return {"ok": abs(gap) <= tol, "gap": round(gap, 4), "tolerance": round(tol, 2), "end_of_sim_trades": len(eos)}


def baseline_slice(res, start_epoch):
    """The run's metrics from start_epoch on: its curve re-anchored there, and the trades entered then or later."""
    d = res["detailed"][0]
    pts = [(p["epoch"], p["value"]) for p in d["equity_curve"] if p["epoch"] >= start_epoch]
    br = BacktestResult("slice", {}, "PORTFOLIO", "NSE", pts[0][1])
    for e, v in pts:
        br.add_equity_point(e, v)
    for t in d["trades"]:
        if t["entry_epoch"] >= start_epoch:
            br.add_trade(t["entry_epoch"], t["exit_epoch"], t["entry_price"], t["exit_price"], t["quantity"],
                         charges=t["charges"], slippage=t["slippage"], symbol=t.get("symbol", ""),
                         exit_reason=t.get("exit_reason", ""))
    return metrics({"detailed": [br.compute().to_dict()]})


def noise_floor(rows):
    """Per metric, the largest move either placebo makes against B."""
    b = rows["B"]
    return {k: max((abs(rows[p][k] - b[k]) for p in ("PL7", "PLM")
                    if p in rows and rows[p].get(k) is not None and b.get(k) is not None), default=0.0)
            for k in list(THRESHOLDS) + ["total_trades"]}


def material(base, row, floor):
    out = []
    for k, threshold in THRESHOLDS.items():
        if base.get(k) is None or row.get(k) is None:
            continue
        delta = abs(row[k] - base[k])
        if delta >= threshold and delta > floor.get(k, 0):
            out.append(k)
    if base.get("total_trades") and row.get("total_trades") is not None:
        delta = abs(row["total_trades"] - base["total_trades"])
        if delta >= TRADES_THRESHOLD * base["total_trades"] and delta > floor.get("total_trades", 0):
            out.append("total_trades")
    return out


def raw_events(bars, splits, since):
    ev = detect_raw_events(bars, splits)
    return ev.filter(pl.col("jump_epoch") >= since)


def crossing_trades(trades, events):
    by_symbol = {}
    for sym, jump in zip(events["symbol"].to_list(), events["jump_epoch"].to_list()):
        by_symbol.setdefault(sym, []).append(jump)
    out = []
    for t in trades:
        sym = (t.get("symbol") or "").split(":")[-1]
        hit = [j for j in by_symbol.get(sym, []) if t["entry_epoch"] < j <= t["exit_epoch"]]
        if hit:
            out.append({k: t[k] for k in ("symbol", "entry_epoch", "exit_epoch", "net_pnl")} | {"jump_epoch": hit[0]})
    return out


def load_runs(runs_dir):
    """{strategy: {arm: {"meta", "result", "dir"}}}, the latest run of each pair."""
    runs = {}
    for name in sorted(os.listdir(runs_dir)):
        path = os.path.join(runs_dir, name)
        meta_path = os.path.join(path, "meta.json")
        if not os.path.exists(meta_path):
            continue
        with open(meta_path) as f:
            meta = json.load(f)
        res_path = os.path.join(path, "result.json")
        result = json.load(open(res_path)) if os.path.exists(res_path) else None
        slot = runs.setdefault(meta["strategy"], {})
        arm = meta.get("arm", "")
        if arm not in slot or meta.get("started_utc", "") >= slot[arm]["meta"].get("started_utc", ""):
            slot[arm] = {"meta": meta, "result": result, "dir": name}
    return runs


def _read_cached(cache_dir, key, columns=None):
    path = os.path.join(cache_dir, f"{key}.parquet")
    return pl.read_parquet(path, columns=columns) if os.path.exists(path) else None


def strategy_summary(strategy, arm_runs, cache_dir, splits, slip_ref):
    rows, checks = {}, {}
    for arm, run in arm_runs.items():
        if run["result"] is None:
            checks[arm] = {"no_result": run["meta"].get("no_result_reason") or run["meta"].get("error")}
            continue
        if arm != "G1A":
            rows[arm] = metrics(run["result"])
        m = run["meta"]
        checks[arm] = {"identity": slippage_identity(run["result"]), "gate": m.get("gate"),
                       "orders_vs": {k: v for k, v in (m.get("orders_vs") or {}).items() if k != "examples"} or None,
                       "order_counts": m.get("order_counts"), "keys_ok": m.get("keys_ok"),
                       "lag_in_effect": m.get("lag_in_effect"), "generator_module": m.get("generator_module")}
    w = arm_runs.get("W")
    if "B" in arm_runs and arm_runs["B"]["result"] and w:
        rows["B-slice"] = baseline_slice(arm_runs["B"]["result"], w["meta"]["window"]["start_epoch"])
    for label, name in (("S-before", "before"), ("S-after", "after")):
        path = os.path.join(slip_ref, strategy, f"{name}.json") if slip_ref else None
        if path and os.path.exists(path):
            rows[label] = metrics(json.load(open(path)))
    floor = noise_floor(rows) if "B" in rows else {}
    table = []
    for arm in ROW_ORDER:
        if arm not in rows:
            continue
        comp = {"W": "B-slice", "P": "B-slice", "S-after": "S-before"}.get(arm) or (
            arms.comparator(strategy, arm) if arm in arms.ARMS else None)
        comp = None if arm in ("B", "B-slice", "S-before") else comp
        base = rows.get(comp) if comp else None
        delta = {k: (rows[arm][k] - base[k]) if base and rows[arm].get(k) is not None and base.get(k) is not None
                 else None for k in METRICS}
        table.append({"arm": arm, "what": WHAT[arm], "vs": comp, **rows[arm],
                      "delta": delta, "material": material(base, rows[arm], floor) if base else None})
    crossings = {}
    b = arm_runs.get("B")
    if splits is not None and b and b["result"]:
        bars = _read_cached(cache_dir, b["meta"]["cache"]["keys"][0], ["symbol", "date_epoch", "close"])
        if bars is not None:
            events = raw_events(bars, splits, since=arms.Y2011)
            for arm in ("B", "A"):
                if arm in arm_runs and arm_runs[arm]["result"]:
                    crossings[arm] = crossing_trades(arm_runs[arm]["result"]["detailed"][0]["trades"], events)
            crossings["events_in_window"] = events.height
    window = {arm: run["meta"]["window"] for arm, run in arm_runs.items()}
    return {"strategy": strategy, "table": table, "floor": floor, "checks": checks, "crossings": crossings,
            "window": window, "engine_head": (b or {}).get("meta", {}).get("engine_head")}


def _pct(v):
    return "" if v is None else f"{v * 100:.2f}%"


def _num(v, nd=2):
    return "" if v is None else f"{v:.{nd}f}"


def markdown(summaries):
    lines = []
    for s in summaries:
        lines += [f"### {s['strategy']}", ""]
        bw = s["window"].get("B", {})
        lines.append(f"Engine {str(s['engine_head'])[:7]}, provider {bw.get('data_provider')}, B window start "
                     f"{bw.get('start_epoch')} (prefetch {bw.get('prefetch_days')} days) to {bw.get('end_epoch')}.")
        lines += ["", "| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs | ΔCAGR | ΔMax DD | ΔSharpe | ΔCalmar | ΔTrades | Material |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for r in s["table"]:
            d = r["delta"]
            lines.append("| " + " | ".join([
                r["arm"], r["what"], r["vs"] or "", _pct(r["cagr"]), _pct(r["max_drawdown"]), _num(r["sharpe_ratio"]),
                _num(r["calmar_ratio"]), str(r["total_trades"] or ""), _pct(r["win_rate"]), _num(r["profit_factor"]),
                _num(r["total_cost"], 0), _pct(d["cagr"]), _pct(d["max_drawdown"]), _num(d["sharpe_ratio"]),
                _num(d["calmar_ratio"]), "" if d["total_trades"] is None else f"{d['total_trades']:+d}",
                "" if r["material"] is None else (", ".join(r["material"]) or "no")]) + " |")
        lines += ["", f"Placebo floor: {json.dumps({k: round(v, 4) for k, v in s['floor'].items()})}", ""]
    return "\n".join(lines) + "\n"


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("runs_dir")
    p.add_argument("--cache", required=True)
    p.add_argument("--md", required=True)
    p.add_argument("--json", required=True)
    p.add_argument("--slippage-ref")
    a = p.parse_args(argv)
    runs = load_runs(a.runs_dir)
    splits = _read_cached(a.cache, fetch_splits.splits_key())
    summaries = [strategy_summary(s, runs[s], a.cache, splits, a.slippage_ref)
                 for s in arms.STRATEGIES if s in runs]
    with open(a.json, "w") as f:
        json.dump(summaries, f, indent=1, default=str)
    with open(a.md, "w") as f:
        f.write(markdown(summaries))
    return 0


if __name__ == "__main__":
    sys.exit(main())
