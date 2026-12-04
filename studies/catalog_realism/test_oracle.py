"""The order comparison the N runs are gated on: same orders, close-triggered exits one bar later at the open."""
import polars as pl

import harness
import oracle
from tests import synth
from scripts.benchmark.cases import load_base

D = synth.day
BARS = synth.bars()


def bar(sym, i, col):
    return synth.at(BARS, sym, i, col)


def orders(rows):
    return pl.DataFrame([{"instrument": f"NSE:{s}", "entry_epoch": D(e), "exit_epoch": D(x), "entry_price": 100.0,
                          "exit_price": p, "scanner_config_ids": "1", "entry_config_ids": "1",
                          "exit_config_ids": "1"} for s, e, x, p in rows])


def test_identical_and_moved_rows_are_counted():
    base = orders([("S0", 10, 20, bar("S0", 20, "close")), ("S1", 10, 30, bar("S1", 30, "close"))])
    new = orders([("S0", 10, 21, bar("S0", 21, "open")), ("S1", 10, 30, bar("S1", 30, "close"))])
    assert oracle.compare(base, new, BARS) | {"examples": []} == {
        "identical": 1, "moved": 1, "other": 0, "only_base": 0, "only_new": 0, "earlier": 0, "later": 1, "ties": 0,
        "examples": []}


def test_earlier_later_and_ties_count_every_matched_order_moved_ones_included():
    base = orders([("S0", 10, 20, bar("S0", 20, "close")), ("S1", 10, 30, 5.0), ("S2", 10, 25, 5.0),
                   ("S3", 10, 15, 5.0)])
    new = orders([("S0", 10, 21, bar("S0", 21, "open")), ("S1", 10, 28, 5.0), ("S2", 10, 25, 6.0),
                   ("S3", 10, 15, 5.0)])
    out = oracle.compare(base, new, BARS)
    assert {k: out[k] for k in ("identical", "moved", "other", "earlier", "later", "ties")} == {
        "identical": 1, "moved": 1, "other": 2, "earlier": 1, "later": 1, "ties": 1}


def test_a_move_by_two_bars_or_to_a_close_is_other():
    base = orders([("S0", 10, 20, bar("S0", 20, "close")), ("S1", 10, 20, bar("S1", 20, "close"))])
    new = orders([("S0", 10, 22, bar("S0", 22, "open")), ("S1", 10, 21, bar("S1", 21, "close"))])
    out = oracle.compare(base, new, BARS)
    assert out["other"] == 2 and out["moved"] == 0 and len(out["examples"]) == 2


def test_a_moved_exit_must_start_from_a_close_fill():
    base = orders([("S0", 10, 20, 1.0)])
    new = orders([("S0", 10, 21, bar("S0", 21, "open"))])
    assert oracle.compare(base, new, BARS)["other"] == 1


def test_orders_on_one_side_only_are_counted():
    base = orders([("S0", 10, 20, bar("S0", 20, "close")), ("S2", 5, 9, bar("S2", 9, "close"))])
    new = orders([("S0", 10, 20, bar("S0", 20, "close")), ("S3", 5, 9, bar("S3", 9, "close"))])
    out = oracle.compare(base, new, BARS)
    assert (out["identical"], out["only_base"], out["only_new"]) == (1, 1, 1)


def test_momentum_cascade_native_next_open_matches_the_oracle(tmp_path):
    """momentum_cascade's own exit_fill knob is the reference the oracle must agree with."""
    df = synth.bars({("S0", 600): 0.8, ("S3", 640): 0.8, ("S5", 660): 0.8})
    cfg = synth.tune(load_base("momentum_cascade"), "momentum_cascade", 400, 729, 400)
    cfg["exit"]["exit_fill"] = ["close"]
    close = harness.run_config(cfg, synth.Provider(df), tmp_path / "close")[1]["orders"]
    cfg["exit"]["exit_fill"] = ["next_open"]
    nxt = harness.run_config(cfg, synth.Provider(df), tmp_path / "next")[1]["orders"]
    out = oracle.compare(close, nxt, df)
    assert out["moved"] > 0 and out["other"] == out["only_base"] == out["only_new"] == 0, out
