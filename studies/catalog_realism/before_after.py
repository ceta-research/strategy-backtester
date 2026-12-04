#!/usr/bin/env python3
"""The before and after table: each case on the engine before 2026-12 and on the engine that has the study's
fills, order and lag as its defaults, from two runs folders that replayed the same snapshot.

Usage: before_after.py BEFORE_RUNS AFTER_RUNS --md OUT.md --json OUT.json

Per case: the default as it was (the old B), the old engine fetching from 2011 (WMIN, else W), the new default
(NOW), and for a champion its own dates and its 2011 window on this engine (B, W). AE against the old A says
whether this engine reproduces the study's patched run, order for order and trade for trade.
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]

import arms  # noqa: E402
import summarize  # noqa: E402

COLUMNS = ("cagr", "max_drawdown", "calmar_ratio", "total_trades")


def _row(label, run):
    window, m = run["meta"]["window"], summarize.metrics(run["result"])
    return {"row": label, "arm": run["meta"]["arm"], "start_epoch": window["start_epoch"],
            "fetch_from": arms.fetch_start(window), **{k: m[k] for k in COLUMNS}}


def _ran(runs, arm):
    run = runs.get(arm)
    return run if run and run["result"] else None


def case_rows(case, before, after):
    old_2011 = next((r for r in (_ran(before, "WMIN"), _ran(before, "W")) if r), None)
    picks = [("before: the default", _ran(before, "B")), ("before: fetch from 2011", old_2011)]
    if case in arms.CHAMPIONS:
        picks += [("after: its own dates", _ran(after, "B")), ("after: fetch from 2011", _ran(after, "W"))]
    else:
        picks.append(("after: the default now", _ran(after, "NOW")))
    return [_row(label, run) for label, run in picks if run]


def oracle(after):
    """AE against the old A: its result gate (--expect) and its orders (--compare-orders)."""
    m = (after.get("AE") or {}).get("meta") or {}
    gate, vs = m.get("gate"), m.get("orders_vs")
    return {"gate": gate and {k: gate[k] for k in ("trades_equal", "equity_equal", "summary_diff")},
            "orders": vs and {k: v for k, v in vs.items() if k != "examples"}}


def table(before_dir, after_dir):
    before, after = summarize.load_runs(before_dir), summarize.load_runs(after_dir)
    return [{"case": c, "rows": case_rows(c, before.get(c, {}), after.get(c, {})), "oracle": oracle(after.get(c, {}))}
            for c in arms.CASES if c in before or c in after]


def _date(epoch):
    return time.strftime("%Y-%m-%d", time.gmtime(epoch))


def markdown(cases):
    lines = ["| Case | Run | Start (fetch from) | CAGR | Max DD | Calmar | Trades |", "|---|---|---|---|---|---|---|"]
    for c in cases:
        for r in c["rows"]:
            lines.append(f"| {c['case']} | {r['row']} ({r['arm']}) | {_date(r['start_epoch'])} ({_date(r['fetch_from'])}) "
                         f"| {summarize._pct(r['cagr'])} | {summarize._pct(r['max_drawdown'])} "
                         f"| {summarize._num(r['calmar_ratio'])} | {r['total_trades']} |")
    lines.append("")
    for c in cases:
        g, o = c["oracle"]["gate"], c["oracle"]["orders"]
        if g or o:
            lines.append(f"- {c['case']}, AE against the old A: "
                         + (f"trades {'equal' if g['trades_equal'] else 'DIFFER'}, equity "
                            f"{'equal' if g['equity_equal'] else 'DIFFERS'}, {len(g['summary_diff'])} summary fields "
                            f"differ" if g else "no result gate")
                         + (f"; orders {o['identical']} identical, {o['moved']} moved, {o['other']} other, "
                            f"{o['only_base']} only in A, {o['only_new']} only in AE" if o else ""))
    return "\n".join(lines) + "\n"


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("before_runs")
    p.add_argument("after_runs")
    p.add_argument("--md", required=True)
    p.add_argument("--json", required=True)
    a = p.parse_args(argv)
    cases = table(a.before_runs, a.after_runs)
    with open(a.json, "w") as f:
        json.dump(cases, f, indent=1)
    with open(a.md, "w") as f:
        f.write(markdown(cases))
    return 0


if __name__ == "__main__":
    sys.exit(main())
