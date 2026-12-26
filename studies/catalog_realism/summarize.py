#!/usr/bin/env python3
"""Tables and checks for the catalog_realism runs.

Usage: summarize.py RUNS_DIR --cache DIR --md OUT.md --json OUT.json [--slippage-ref DIR] [--engine-ref SHA]

RUNS_DIR holds one folder per run (meta.json, result.json). For each case: one row per arm with the
card metrics, the delta against the arm's comparator and whether it is material (it must clear both the
threshold and the noise floor), the baseline sliced from the 2011-window start, the gates, the order
comparisons, the slippage identity, and the trades that span a split nse_charting_day still prints raw.
--slippage-ref DIR/<strategy>/{before,after}.json adds the engine's slippage-in-trades change as two rows.
--engine-ref names the engine by that commit when every run's engine/, lib/ and run.py trees match it.
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [ROOT, HERE]

import polars as pl  # noqa: E402

import arms  # noqa: E402
import cache  # noqa: E402
import fetch_splits  # noqa: E402
import harness  # noqa: E402
from engine.charges import calculate_charges  # noqa: E402
from engine.charting_repairs import detect_raw_events  # noqa: E402
from lib.backtest_result import BacktestResult  # noqa: E402

METRICS = ["cagr", "max_drawdown", "sharpe_ratio", "calmar_ratio", "total_trades", "win_rate", "profit_factor"]
THRESHOLDS = {"cagr": 0.005, "max_drawdown": 0.02, "sharpe_ratio": 0.1, "calmar_ratio": 0.1}
TRADES_THRESHOLD = 0.05  # relative
ARM = object()  # a row compared by its own arm's comparator (arms.comparator)
# Table rows in order: (what it is, the row its deltas are taken against, whether it gets a material verdict).
# W and P against B's slice measure the starting portfolio, so they set the noise floor instead of being judged.
ROWS = {
    "B": ("form default", None, False),
    "B-slice": ("B from W's start", None, False),
    "END": ("B to the catalog end date", ARM, False),
    "PL7": ("placebo: start +7 days", ARM, True),
    "PLM": ("placebo: margin +1%", ARM, True),
    "W": ("fetch from 2011, form prefetch", "B-slice", False),
    "WMIN": ("fetch from 2011, trimmed prefetch", None, False),
    "P": ("W's start, raw-era warm-up", "B-slice", False),
    "L60": ("lag 60", ARM, True),
    "L120": ("lag 120", ARM, True),
    "L180": ("lag 180", ARM, True),
    "X": ("exits first", ARM, True),
    "N": ("next-open fills", ARM, True),
    "NX": ("next-open + exits first", ARM, True),
    "A": ("all (lag 120)", ARM, True),
    "A60": ("all (lag 60)", ARM, True),
    "R": ("repaired provider", ARM, True),
    "R-slice": ("R from W's start", "W", True),
    "RX": ("repaired + tradeable exits", ARM, True),
    "AE": ("A's window on the engine with A's fills, order and lag as defaults", None, False),
    "NOW": ("the form's default now", ARM, False),
    "BC": ("B with close fills and entries first set", ARM, False),
    "S-before": ("engine without slippage in trades", None, False),
    "S-after": ("engine with slippage in trades", "S-before", False),
}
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
    """Σ trade net P&L against the equity curve, whose last point is the settled account. The study's saved runs
    logged that point before the end-of-run force-close, so for them those trades' sell charges and slippage are
    the expected gap. Anything else is a gap in both."""
    d = res["detailed"][0]
    trades = d["trades"]
    eos = [t for t in trades if t.get("exit_reason") == "end_of_sim"]
    settled = sum(t["net_pnl"] for t in trades) - (d["equity_curve"][-1]["value"] - res["meta"]["capital"])
    gap = min(settled, settled + sum(map(_sell_cost, eos)), key=abs)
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
    """Per metric, the largest move a change with no realism content makes: either placebo against B, and W
    against B-slice (the same data and dates, started fresh instead of carrying B's portfolio in)."""
    pairs = [(p, "B") for p in ("PL7", "PLM")] + [("W", "B-slice")]
    return {k: max((abs(rows[a][k] - rows[b][k]) for a, b in pairs
                    if a in rows and b in rows and rows[a].get(k) is not None and rows[b].get(k) is not None),
                   default=0.0)
            for k in list(THRESHOLDS) + ["total_trades"]}


def moved_split(base_orders, new_orders, max_hold_days):
    """Orders whose exit moved, split by whether the base exit was the max-hold exit."""
    key = ["instrument", "entry_epoch", "entry_config_ids", "exit_config_ids"]
    j = base_orders.join(new_orders.select(key + [pl.col("exit_epoch").alias("new_exit")]), on=key)
    moved = j.filter(pl.col("exit_epoch") != pl.col("new_exit"))
    held = moved.filter(pl.col("exit_epoch") - pl.col("entry_epoch") >= max_hold_days * arms.DAY).height
    return {"moved_max_hold": held, "moved_other": moved.height - held}


def _sym(t):
    """A trade's bare symbol, as the split calendar spells it ("NSE:TCS" -> "TCS")."""
    return (t.get("symbol") or "").split(":")[-1]


def _jumps_by_symbol(events):
    """{symbol: [jump epochs]} in the events' order."""
    out = {}
    for sym, jump in zip(events["symbol"].to_list(), events["jump_epoch"].to_list()):
        out.setdefault(sym, []).append(jump)
    return out


def jump_exits(trades, events):
    """Trades that exit on the bar a raw split jump lands on: a fake crash read as a real one."""
    jumps = _jumps_by_symbol(events)
    return [t for t in trades if t["exit_epoch"] in jumps.get(_sym(t), ())]


def entries_after_jump(trades, events, days=10):
    """Trades entered within `days` calendar days after a raw split jump: a fake dip or reset read as a signal."""
    jumps = _jumps_by_symbol(events)
    return [t for t in trades if any(0 < t["entry_epoch"] - j <= days * arms.DAY for j in jumps.get(_sym(t), ()))]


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
    jumps = _jumps_by_symbol(events)
    out = []
    for t in trades:
        hit = [j for j in jumps.get(_sym(t), ()) if t["entry_epoch"] < j <= t["exit_epoch"]]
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


def _rows_and_checks(strategy, arm_runs, slip_ref):
    rows, checks = {}, {}
    for arm, run in arm_runs.items():
        m = run["meta"]
        if run["result"] is None:
            checks[arm] = {"no_result": m.get("no_result_reason") or m.get("error")}
            continue
        if arm != "G1A":
            rows[arm] = metrics(run["result"])
        checks[arm] = {"identity": slippage_identity(run["result"]), "gate": m.get("gate"),
                       "orders_vs": orders_vs(m.get("orders_vs")),
                       "orders_vs_ref": m.get("orders_vs_ref"),
                       "order_counts": m.get("order_counts"), "keys_ok": m.get("keys_ok"),
                       "lag_in_effect": m.get("lag_in_effect"), "engine_defaults": m.get("engine_defaults"),
                       "generator_module": m.get("generator_module")}
    w = arm_runs.get("W")
    for arm in ("B", "R"):  # each from W's start: B for the window's noise, R for whether repairs agree with W
        if w and arm in arm_runs and arm_runs[arm]["result"]:
            rows[f"{arm}-slice"] = baseline_slice(arm_runs[arm]["result"], w["meta"]["window"]["start_epoch"])
    for label, name in (("S-before", "before"), ("S-after", "after")):
        path = os.path.join(slip_ref, strategy, f"{name}.json") if slip_ref else None
        if path and os.path.exists(path):
            rows[label] = metrics(json.load(open(path)))
    return rows, checks


def _caption(strategy, arm, what, judged, windows):
    """A row's caption and whether it is judged, where the case changes them. W reads the prefetch its run used."""
    champion = strategy in arms.CHAMPIONS
    if arm == "X" and strategy in arms.NEXT_OPEN:  # its exits fill at a close; exits first spends that at the open
        return what + " (not tradeable: close exits fund open entries)", False
    if arm == "B" and champion:
        return "the champion config", judged
    if arm == "W":
        w, b = (windows.get(a, {}).get("prefetch_days") for a in ("W", "B"))
        if w and b and w != b:
            return f"fetch from 2011, prefetch {w:,} days (its warm-up)", judged
        if champion:
            return "fetch from 2011, config prefetch", judged
    return what, judged


def _table(strategy, rows, floor, windows):
    table = []
    for arm, (what, vs, judged) in ROWS.items():
        if arm not in rows:
            continue
        comp = arms.comparator(strategy, arm) if vs is ARM else vs
        base = rows.get(comp) if comp else None
        what, judged = _caption(strategy, arm, what, judged, windows)
        delta = {k: (rows[arm][k] - base[k]) if base and rows[arm].get(k) is not None and base.get(k) is not None
                 else None for k in METRICS}
        table.append({"arm": arm, "what": what, "vs": comp, **rows[arm], "delta": delta,
                      "material": material(base, rows[arm], floor) if judged and base else None})
    return table


def _moved_splits(strategy, arm_runs, checks, runs_dir):
    exit_cfg = arms.base(strategy)["exit"]
    if "max_hold_days" not in exit_cfg or "B" not in arm_runs:
        return
    path = lambda arm: os.path.join(runs_dir, arm_runs[arm]["dir"], "orders.parquet")
    arms_with_orders = [a for a in ("N", "NX") if a in arm_runs and os.path.exists(path(a))]
    if not arms_with_orders or not os.path.exists(path("B")):
        return
    base_orders = pl.read_parquet(path("B"))
    for arm in arms_with_orders:
        checks[arm]["moved_split"] = moved_split(base_orders, pl.read_parquet(path(arm)), exit_cfg["max_hold_days"][0])


def _crossings(arm_runs, cache_dir, splits):
    b = arm_runs.get("B")
    # The pipeline fetches prices before the generator runs, so a run's first query is its price bars.
    bars = (cache.read_frame(cache_dir, b["meta"]["cache"]["keys"][0], ["symbol", "date_epoch", "close"])
            if splits is not None and b and b["result"] else None)
    if bars is None:
        return {}
    every = raw_events(bars, splits, since=arms.fetch_start(b["meta"]["window"]))
    events = every.filter(pl.col("jump_epoch") >= arms.Y2011)
    out = {arm: crossing_trades(arm_runs[arm]["result"]["detailed"][0]["trades"], events)
           for arm in ("B", "A", "R") if arm in arm_runs and arm_runs[arm]["result"]}
    b_trades = b["result"]["detailed"][0]["trades"]
    out["events_in_window"] = events.height
    out["B_whole_fetch"] = {"events": every.height, "trades_spanning": len(crossing_trades(b_trades, every)),
                            "exits_on_jump_bar": len(jump_exits(b_trades, every)),
                            "entries_after_jump": len(entries_after_jump(b_trades, every))}
    return out


def strategy_summary(strategy, arm_runs, cache_dir, splits, slip_ref, runs_dir=""):
    rows, checks = _rows_and_checks(strategy, arm_runs, slip_ref)
    floor = noise_floor(rows) if "B" in rows else {}
    _moved_splits(strategy, arm_runs, checks, runs_dir)
    b = arm_runs.get("B") or {}
    windows = {arm: run["meta"]["window"] for arm, run in arm_runs.items()}
    return {"strategy": strategy, "table": _table(strategy, rows, floor, windows), "floor": floor, "checks": checks,
            "crossings": _crossings(arm_runs, cache_dir, splits), "window": windows,
            "engine_head": b.get("meta", {}).get("engine_head"),
            "engine_trees": [run["meta"]["engine_trees"] for run in arm_runs.values() if run["meta"].get("engine_trees")]}


def _pct(v, signed=False):
    return "" if v is None else (f"{v * 100:+.2f}" if signed else f"{v * 100:.2f}%")


def _num(v, nd=2, signed=False):
    return "" if v is None else (f"{v:+.{nd}f}" if signed else f"{v:,.{nd}f}")


def _date(epoch):
    return "" if epoch is None else time.strftime("%Y-%m-%d", time.gmtime(epoch))


def _window(w):
    return f"{_date(w['start_epoch'])} to {_date(w['end_epoch'])}, fetch from {_date(arms.fetch_start(w))}"


def orders_vs(vs):
    """An --compare-orders comparison without its examples, or None."""
    return {k: v for k, v in (vs or {}).items() if k != "examples"} or None


def gate_line(g):
    """A result gate (--expect) in words."""
    return (f"trades {'equal' if g['trades_equal'] else 'DIFFER'}, equity {'equal' if g['equity_equal'] else 'DIFFERS'}, "
            f"{len(g['summary_diff'])} summary fields differ")


def moved_line(vs, ref, arm, split=None):
    """An --compare-orders comparison of exits that may move to the next open, in words."""
    return (f"{vs['identical']} identical, {vs['moved']} exits moved one bar to the next open"
            + (f" ({split['moved_max_hold']} max-hold exits, {split['moved_other']} stop exits)" if split else "")
            + f", {vs['other']} other, {vs['only_base']} only in {ref}, {vs['only_new']} only in {arm}")


def _checks(s):
    c, out = s["checks"], []
    for arm, label in (("B", "G1b, B against the earlier 2abbc12 run"), ("G1A", "G1a, plain engine replay of B")):
        g = (c.get(arm) or {}).get("gate")
        if g:
            out.append(f"{label}: {gate_line(g)}")
    b = c.get("B") or {}
    if b.get("orders_vs"):
        vs, ref = b["orders_vs"], b["orders_vs_ref"]
        out.append(f"B orders against {ref}: {vs['identical']} identical, exits {vs['earlier']} earlier, {vs['later']} "
                   f"later, {vs['ties']} the same day at another price, {vs['only_base']} only in {ref}, "
                   f"{vs['only_new']} only in B")
    for arm in ("N", "NX", "L60", "L120", "L180"):
        vs = (c.get(arm) or {}).get("orders_vs")
        if vs:
            out.append(f"{arm} orders against B: {moved_line(vs, 'B', arm, (c.get(arm) or {}).get('moved_split'))}")
    gaps = {arm: v["identity"] for arm, v in c.items() if v.get("identity")}
    bad = {arm: i["gap"] for arm, i in gaps.items() if not i["ok"]}
    out.append(f"Slippage identity: holds in {len(gaps) - len(bad)} of {len(gaps)} runs"
               + (f"; gaps {bad}" if bad else ""))
    eos = {arm: i["end_of_sim_trades"] for arm, i in gaps.items() if i["end_of_sim_trades"]}
    same = {arm: v["order_counts"]["same_day_orders"] for arm, v in c.items()
            if (v.get("order_counts") or {}).get("same_day_orders")}
    out.append(f"End-of-run force-closed trades: {eos or 'none'}. Same-day orders: {same or 'none'}.")
    for arm, hits in s["crossings"].items():
        if arm in ("B", "A", "R"):
            out.append(f"{arm} trades spanning a raw split event on or after 2011-01-01: {len(hits)}"
                       + (f" ({', '.join(sorted({h['symbol'] for h in hits}))})" if hits else ""))
    whole = s["crossings"].get("B_whole_fetch")
    if whole:
        out.append(f"Across B's whole fetch window: {whole['events']} raw split events; {whole['trades_spanning']} B "
                   f"trades span one, {whole['exits_on_jump_bar']} exit on the jump bar itself, and "
                   f"{whole['entries_after_jump']} enter within 10 days after one")
    floor = s["floor"]
    if floor:
        out.append("Noise floor (largest move either placebo makes against B, or W against B-slice): "
                   f"CAGR {_pct(floor['cagr'], True)} pp, max DD {_pct(floor['max_drawdown'], True)} pp, Sharpe "
                   f"{_num(floor['sharpe_ratio'], 2, True)}, Calmar {_num(floor['calmar_ratio'], 2, True)}, "
                   f"trades {floor['total_trades']:+.0f}")
    return out


def markdown(summaries, engine_note):
    lines = []
    for s in summaries:
        lines += [f"### {s['strategy']}", ""]
        bw, champion = s["window"].get("B", {}), arms.CHAMPIONS.get(s["strategy"])
        lines.append(f"{engine_note}, provider {bw.get('data_provider')}, NSE, every symbol the "
                     f"{'config' if champion else 'default'}'s scanner passes. "
                     + (f"Config {champion}. " if champion else "")
                     + f"B: {_window(bw)}." + (f" W: {_window(s['window']['W'])}." if "W" in s["window"] else ""))
        lines += ["", "| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for r in s["table"]:
            d = r["delta"]
            lines.append("| " + " | ".join([
                r["arm"], r["what"], r["vs"] or "", _pct(r["cagr"]), _pct(r["max_drawdown"]), _num(r["sharpe_ratio"]),
                _num(r["calmar_ratio"]), str(r["total_trades"] or ""), _pct(r["win_rate"]), _num(r["profit_factor"]),
                _num(r["total_cost"], 0), _pct(d["cagr"], True), _pct(d["max_drawdown"], True),
                _num(d["sharpe_ratio"], 2, True), _num(d["calmar_ratio"], 2, True),
                "" if d["total_trades"] is None else f"{d['total_trades']:+d}",
                "" if r["material"] is None else (", ".join(r["material"]) or "no")]) + " |")
        lines += [""] + [f"- {c}" for c in _checks(s)] + [""]
    return "\n".join(lines) + "\n"


def engine_note(summaries, ref):
    """Name the engine by a commit whose engine/, lib/ and run.py trees every run matched. A table's rows are
    compared with each other, so runs on different engines are refused (before_after.py compares two)."""
    trees = {json.dumps(t, sort_keys=True) for s in summaries for t in s.get("engine_trees", [])}
    if len(trees) > 1:
        raise ValueError(f"runs on {len(trees)} engines in one table: summarize one runs folder per engine")
    head = next((s["engine_head"] for s in summaries if s.get("engine_head")), None)
    if ref and len(trees) == 1:
        if json.dumps(harness.engine_trees(ref), sort_keys=True) in trees:
            return f"Engine {ref} (every run's engine/, lib/ and run.py trees match it)"
    return f"Engine at {str(head)[:7]}"


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("runs_dir")
    p.add_argument("--cache", required=True)
    p.add_argument("--md", required=True)
    p.add_argument("--json", required=True)
    p.add_argument("--slippage-ref")
    p.add_argument("--engine-ref", help="a commit to name the engine by, when every run's trees match it")
    a = p.parse_args(argv)
    runs = load_runs(a.runs_dir)
    splits = cache.read_frame(a.cache, fetch_splits.splits_key())
    summaries = [strategy_summary(s, runs[s], a.cache, splits, a.slippage_ref, a.runs_dir)
                 for s in arms.CASES if s in runs]
    with open(a.json, "w") as f:
        json.dump(summaries, f, indent=1, default=str)
    with open(a.md, "w") as f:
        f.write(markdown(summaries, engine_note(summaries, a.engine_ref)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
