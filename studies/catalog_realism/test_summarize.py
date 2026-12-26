"""The summary: metrics, the baseline slice, the placebo floor, the slippage identity, raw-split crossings."""
import json

import polars as pl
import pytest

import summarize
from tests import synth
from engine.charges import calculate_charges

D = synth.day


def result(trades, curve, capital=1_000_000):
    return {"meta": {"capital": capital}, "detailed": [{"summary": {}, "trades": trades, "costs": {"total_cost": 0},
                                                         "equity_curve": [{"epoch": e, "value": v} for e, v in curve]}]}


def trade(entry, exit_, qty, p_in, p_out, reason="natural", symbol="NSE:S0", slip=0.0005):
    gross = (p_out - p_in) * qty
    sell = calculate_charges("NSE", qty * p_out, segment="EQUITY", trade_type="DELIVERY", which_side="SELL_SIDE")
    buy = calculate_charges("NSE", qty * p_in, segment="EQUITY", trade_type="DELIVERY", which_side="BUY_SIDE")
    slippage = qty * (p_in + p_out) * slip
    return {"entry_epoch": entry, "exit_epoch": exit_, "entry_price": p_in, "exit_price": p_out, "quantity": qty,
            "net_pnl": round(gross - buy - sell - slippage, 2), "charges": round(buy + sell, 2),
            "slippage": round(slippage, 2), "exit_reason": reason, "symbol": symbol}


def identity(res, meta):
    return summarize._rows_and_checks("low_pe", {"B": {"meta": meta, "result": res}}, None)[1]["B"]["identity"]


@pytest.mark.parametrize("meta,costs_in_curve", [({"curve_settled": True}, True), ({}, False)], ids=["new", "saved"])
def test_identity_expects_the_end_of_sim_sell_costs_where_the_run_says(meta, costs_in_curve):
    t1 = trade(D(1), D(5), 100, 100.0, 110.0)
    t2 = trade(D(2), D(9), 50, 200.0, 190.0, reason="end_of_sim")
    eos_sell = (calculate_charges("NSE", 50 * 190.0, segment="EQUITY", trade_type="DELIVERY", which_side="SELL_SIDE")
                + 50 * 190.0 * 0.0005)
    settled = 1_000_000 + t1["net_pnl"] + t2["net_pnl"]
    right, wrong = (settled, settled + eos_sell) if costs_in_curve else (settled + eos_sell, settled)
    out = identity(result([t1, t2], [(D(0), 1_000_000), (D(9), right)]), meta)
    assert out["ok"] and abs(out["gap"]) < 0.02 and out["end_of_sim_trades"] == 1
    assert not identity(result([t1, t2], [(D(0), 1_000_000), (D(9), wrong)]), meta)["ok"]


def test_identity_flags_a_planted_one_rupee_gap():
    t1 = trade(D(1), D(5), 100, 100.0, 110.0)
    out = summarize.slippage_identity(result([t1], [(D(0), 1_000_000), (D(9), 1_000_000 + t1["net_pnl"] + 1.0)]), True)
    assert not out["ok"] and out["gap"] == pytest.approx(-1.0, abs=0.01)


def test_baseline_slice_starts_at_the_window_and_keeps_trades_entered_after_it():
    curve = [(D(i), 1_000_000 * (1 + 0.001 * i)) for i in range(400)]
    trades = [trade(D(10), D(20), 10, 100.0, 101.0), trade(D(300), D(320), 10, 100.0, 105.0)]
    s = summarize.baseline_slice(result(trades, curve), D(200))
    assert s["total_trades"] == 1
    assert s["cagr"] == pytest.approx((curve[-1][1] / curve[200][1]) ** (365.25 / 199) - 1, rel=0.02)


def test_noise_floor_is_the_largest_placebo_move():
    rows = {"B": {"cagr": 0.10, "max_drawdown": -0.2}, "PL7": {"cagr": 0.107, "max_drawdown": -0.21},
            "PLM": {"cagr": 0.098, "max_drawdown": -0.19}}
    floor = summarize.noise_floor(rows)
    assert floor["cagr"] == pytest.approx(0.007) and floor["max_drawdown"] == pytest.approx(0.01)


def test_material_needs_both_threshold_and_floor():
    floor = {"cagr": 0.007, "max_drawdown": 0.0, "sharpe_ratio": 0.0, "calmar_ratio": 0.0, "total_trades": 0}
    base = {"cagr": 0.10, "max_drawdown": -0.20, "sharpe_ratio": 1.0, "calmar_ratio": 0.5, "total_trades": 100}
    assert summarize.material(base, {**base, "cagr": 0.106}, floor) == []          # over 0.5 pp, under the floor
    assert summarize.material(base, {**base, "cagr": 0.108}, floor) == ["cagr"]
    assert summarize.material(base, {**base, "total_trades": 106}, floor) == ["total_trades"]


def test_trades_spanning_a_raw_split_are_listed():
    bars = pl.DataFrame({"symbol": ["S0"] * 4, "date_epoch": [D(0), D(1), D(2), D(3)],
                         "close": [100.0, 101.0, 50.5, 51.0]})
    splits = pl.DataFrame({"symbol": ["S0"], "ex_epoch": [D(2)], "ex_date": ["2019-01-03"], "num": [2.0], "den": [1.0]})
    events = summarize.raw_events(bars, splits, since=D(0))
    trades = [trade(D(1), D(3), 10, 101.0, 51.0), trade(D(3), D(3) + 86400, 10, 51.0, 52.0)]
    hits = summarize.crossing_trades(trades, events)
    assert len(hits) == 1 and hits[0]["entry_epoch"] == D(1)
    assert [t["entry_epoch"] for t in summarize.entries_after_jump(trades, events)] == [D(3)]
    assert summarize.jump_exits([trade(D(0), D(2), 10, 100.0, 50.5)] + trades, events)[0]["exit_epoch"] == D(2)


def test_b_and_r_are_both_sliced_from_ws_start():
    curve = [(D(i), 1_000_000 * (1 + 0.001 * i)) for i in range(400)]
    run = lambda start: {"meta": {"window": {"start_epoch": start}}, "result": result([], curve)}
    rows, _ = summarize._rows_and_checks("eod_breakout", {"B": run(D(0)), "R": run(D(0)), "W": run(D(200))}, None)
    assert rows["R-slice"] == rows["B-slice"] == summarize.baseline_slice(result([], curve), D(200))


def test_noise_floor_counts_a_fresh_start_against_the_carried_portfolio():
    rows = {"B": {"cagr": 0.10}, "PL7": {"cagr": 0.101}, "W": {"cagr": 0.15}, "B-slice": {"cagr": 0.18}}
    assert summarize.noise_floor(rows)["cagr"] == pytest.approx(0.03)


def test_moved_split_tells_max_hold_exits_from_stops():
    base = pl.DataFrame({"instrument": ["a", "b", "c"], "entry_epoch": [0, 0, 0], "entry_config_ids": ["1"] * 3,
                         "exit_config_ids": ["1"] * 3, "exit_epoch": [D(0) + 40 * 86400, 5 * 86400, 9 * 86400]})
    new = base.with_columns(pl.when(pl.col("instrument") != "c").then(pl.col("exit_epoch") + 86400)
                            .otherwise(pl.col("exit_epoch")).alias("exit_epoch"))
    assert summarize.moved_split(base, new, 30) == {"moved_max_hold": 1, "moved_other": 1}


# --- the champions' rows ---------------------------------------------------------------------------

ROW = {"cagr": 0.15, "max_drawdown": -0.25, "sharpe_ratio": 0.8, "calmar_ratio": 0.6, "total_trades": 400,
       "win_rate": 0.5, "profit_factor": 1.5, "total_cost": 1000.0}
FLOOR = {"cagr": 0.0, "max_drawdown": 0.0, "sharpe_ratio": 0.0, "calmar_ratio": 0.0, "total_trades": 0}


def table(case, arms_moved, prefetch=(500, 500)):
    rows = {"B": ROW, **{arm: {**ROW, "cagr": ROW["cagr"] + d} for arm, d in arms_moved.items()}}
    windows = {"B": {"prefetch_days": prefetch[0]}, "W": {"prefetch_days": prefetch[1]}}
    return {r["arm"]: r for r in summarize._table(case, rows, FLOOR, windows)}


def test_rx_is_judged_against_r_and_end_is_shown_against_b():
    t = table("enhanced_breakout", {"R": 0.02, "RX": -0.03, "END": 0.01})
    assert (t["RX"]["vs"], t["RX"]["material"], round(t["RX"]["delta"]["cagr"], 4)) == ("R", ["cagr"], -0.05)
    assert (t["END"]["vs"], t["END"]["material"]) == ("B", None)
    assert list(t) == ["B", "END", "R", "RX"]


def test_exits_first_alone_is_tradeable_only_where_stops_already_fill_at_the_next_open():
    en, ea = table("enhanced_breakout", {"X": -0.01}), table("eod_technical_atsl", {"X": -0.01})
    assert "not tradeable" in en["X"]["what"] and en["X"]["material"] is None
    assert "not tradeable" not in ea["X"]["what"] and ea["X"]["material"] == ["cagr"]


def test_a_champions_baseline_is_its_config_not_a_form_default():
    assert table("eod_technical_atsl", {})["B"]["what"] == "the champion config"
    assert table("eod_technical", {})["B"]["what"] == "form default"


def test_ws_caption_names_the_prefetch_its_run_used():
    assert (table("enhanced_breakout", {"W": 0.0}, prefetch=(800, 1143))["W"]["what"]
            == "fetch from 2011, prefetch 1,143 days (its warm-up)")
    assert table("eod_technical_atsl", {"W": 0.0})["W"]["what"] == "fetch from 2011, config prefetch"
    assert table("eod_breakout", {"W": 0.0})["W"]["what"] == "fetch from 2011, form prefetch"


def test_runs_written_before_strategy_type_was_recorded_still_load(tmp_path):
    for name, meta in (("et_B", {"strategy": "eod_technical", "arm": "B"}),
                       ("ea_B", {"strategy": "eod_technical_atsl", "arm": "B", "strategy_type": "eod_technical"})):
        (tmp_path / name).mkdir()
        (tmp_path / name / "meta.json").write_text(json.dumps(meta))
    assert {s: list(a) for s, a in summarize.load_runs(str(tmp_path)).items()} == {
        "eod_technical": ["B"], "eod_technical_atsl": ["B"]}


def test_a_table_refuses_runs_from_two_engines():
    one, two = {"engine": "aaa", "lib": "bbb"}, {"engine": "ccc", "lib": "bbb"}
    assert summarize.engine_note([{"engine_trees": [one, one], "engine_head": "1234567890"}], None) == \
        "Engine at 1234567"
    with pytest.raises(ValueError, match="2 engines"):
        summarize.engine_note([{"engine_trees": [one]}, {"engine_trees": [two]}], None)
