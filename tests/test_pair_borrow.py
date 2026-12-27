"""Overnight stock loans in the multi-day pairs simulation."""

import json
import os
import subprocess
import sys
from copy import deepcopy
from datetime import date

import polars as pl
import pytest

from strategies.pair_trading import multiday_pair_prod as pairs


FRIDAY = "2025-01-03"
MONDAY = "2025-01-06"
TUESDAY = "2025-01-07"
START = (date.fromisoformat(FRIDAY) - date(1970, 1, 1)).days
PAIR = {"pair": "Y/X", "y": "Y", "x": "X", "beta": 2}
CONFIG = {
    **pairs.CONFIG, "start_date": FRIDAY, "end_date": TUESDAY,
    "initial_capital": 30_000, "max_pairs": 1, "slippage_bps": 0,
    "exit_target": 0, "exit_stop": 1000, "max_hold_days": 4,
}


def bars(*prices, flat=False):
    history = [100] * 20 if flat else [99, 101] * 10
    days = [*range(START - 20, START), START, START + 3, START + 4]
    return {dk: {"open": p, "close": p} for dk, p in zip(days, [*history, *prices])}


def market(y=125):
    return {"Y.NS": bars(y, round(y * 1.1, 2), 100), "X.NS": bars(100, 110, 100, flat=True)}


def quote(day=FRIDAY, rate=36.5, quantity=80, symbol="Y.NS"):
    return {"symbol": symbol, "date": day, "annual_rate_pct": rate, "available_quantity": quantity}


@pytest.mark.parametrize("y,symbol,shares,first_fee,total", [
    (125, "Y.NS", 80, 30, 52),
    (80, "X.NS", 200, 60, 104),
])
def test_rates_mark_only_the_short_and_reduce_equity_once(y, symbol, shares, first_fee, total):
    # Friday's 0.1% daily rate covers three nights. Monday's 0.2% uses a 10% higher mark.
    rows = [quote(TUESDAY, 999, 0, symbol), quote(FRIDAY, 36.5, shares, symbol),
            quote(MONDAY, 73, 0, symbol)]
    data = market(y)
    original = deepcopy((data, rows))
    (base,), base_curve = pairs.run_sim(data, [PAIR], CONFIG)
    (trade,), curve = pairs.run_sim(data, [PAIR], {**CONFIG, "borrow": rows})
    assert trade["pnl"] == pytest.approx(base["pnl"] - total)
    assert trade["exit_type"] == "time"
    assert trade["pnl_gross"] == base["pnl_gross"]
    assert trade["costs"] == base["costs"]
    assert trade["short_symbol"] == symbol
    assert trade["short_quantity"] == shares
    assert trade["borrow_cost"] == total
    assert trade["missing_borrow_rate_dates"] == []
    assert [b - a for (_, b), (_, a) in zip(base_curve, curve)] == pytest.approx(
        [0, 0, first_fee, total, total]
    )
    assert (data, rows) == original


def test_omitted_borrow_preserves_prior_economics_and_labels_the_assumption():
    result = pairs.run_backtest(market(), [PAIR], CONFIG)
    trade, = result["trades"]
    assert trade["pnl"] == 1968.2
    assert result["equity"][-1][1] == pytest.approx(31_968.2)
    assert result["borrow"] == {"status": "not_supplied", "total_cost": 0, "rejected_openings": []}


@pytest.mark.parametrize("rows,reason,status", [
    ([], "missing_availability", "missing_data"),
    ([quote(MONDAY)], "missing_availability", "missing_data"),
    ([quote(symbol="X.NS")], "missing_availability", "missing_data"),
    ([quote(quantity=None)], "missing_availability", "missing_data"),
    ([quote(quantity=0)], "insufficient_availability", "complete"),
    ([quote(quantity=79)], "insufficient_availability", "complete"),
])
def test_unavailable_short_rejects_both_legs_and_reports_why(rows, reason, status):
    config = {**CONFIG, "borrow": rows, "end_date": FRIDAY}
    trades, curve = pairs.run_sim(market(), [PAIR], config)
    assert trades == []
    assert all(value == 30_000 for _, value in curve)
    result = pairs.run_backtest(market(), [PAIR], config)
    rejection, = result["borrow"]["rejected_openings"]
    assert rejection["reason"] == reason
    assert rejection["symbol"] == "Y.NS"
    assert rejection["date"] == FRIDAY
    assert rejection["pair"] == "Y/X"
    assert rejection["requested_quantity"] == 80
    assert result["borrow"]["status"] == status
    assert result["borrow"]["total_cost"] == 0


def test_slipped_fractional_quantity_must_fit_even_for_a_same_day_cover():
    config = {**CONFIG, "end_date": FRIDAY, "slippage_bps": 10}
    rejected, _ = pairs.run_sim(market(), [PAIR], {**config, "borrow": [quote()]})
    assert rejected == []
    result = pairs.run_backtest(market(), [PAIR], {**config, "borrow": [quote(quantity=81)]})
    trade, = result["trades"]
    assert trade["short_quantity"] == pytest.approx(10_000 / (125 * 0.999))
    assert trade["exit_type"] == "sim_end"
    assert trade["borrow_cost"] == 0
    assert result["borrow"]["status"] == "complete"


@pytest.mark.parametrize("rows,missing,fee", [
    ([quote()], [MONDAY], 30),
    ([quote(rate=None), quote(MONDAY, 73, None)], [FRIDAY], 22),
    ([quote(rate=0), quote(MONDAY, 0, None)], [], 0),
])
def test_missing_rates_are_distinct_from_free_borrow_and_dont_block_a_cover(rows, missing, fee):
    result = pairs.run_backtest(market(), [PAIR], {**CONFIG, "borrow": rows, "max_hold_days": 30})
    trade, = result["trades"]
    assert trade["exit_type"] == "sim_end"
    assert trade["missing_borrow_rate_dates"] == missing
    assert trade["borrow_cost"] == result["borrow"]["total_cost"] == fee
    assert result["borrow"]["status"] == ("missing_data" if missing else "complete")
    assert result["equity"][-1][1] == pytest.approx(31_968.2 - fee)


def test_ranked_pairs_share_inventory_and_a_rejection_leaves_the_slot_open():
    data = {"X.NS": bars(100, flat=True), "A.NS": bars(70), "B.NS": bars(80), "C.NS": bars(110)}
    universe = [{**PAIR, "y": y, "pair": f"{y}/X"} for y in "ABC"]
    rows = [quote(symbol="X.NS", quantity=199), quote(symbol="C.NS", quantity=50)]
    config = {**CONFIG, "end_date": FRIDAY, "max_pairs": 2, "borrow": rows}
    result = pairs.run_backtest(data, universe, config)
    assert [t["pair"] for t in result["trades"]] == ["A/X", "C/X"]
    rejection, = result["borrow"]["rejected_openings"]
    assert rejection["pair"] == "B/X"
    assert rejection["reason"] == "insufficient_availability"
    assert rejection["available_quantity"] == 199
    assert rejection["on_loan"] == rejection["requested_quantity"] == 100


def test_inventory_stays_reserved_across_days_and_is_released_before_same_day_entries():
    data = {"X.NS": bars(100, 100, 100, flat=True),
            "A.NS": bars(70, 70, 100), "B.NS": bars(100, 80, 80)}
    universe = [{**PAIR, "y": y, "pair": f"{y}/X"} for y in "AB"]
    rows = [quote(day, 0, 150, "X.NS") for day in (FRIDAY, MONDAY, TUESDAY)]
    config = {**CONFIG, "max_pairs": 2, "borrow": rows, "exit_target": 0.5}
    result = pairs.run_backtest(data, universe, config)
    rejection, = result["borrow"]["rejected_openings"]
    assert (rejection["pair"], rejection["date"], rejection["on_loan"]) == ("B/X", MONDAY, 100)
    first, second = result["trades"]
    assert first["exit_dk"] == second["entry_dk"] == START + 4
    assert first["exit_type"] == "target"


def test_accrued_fees_reduce_capital_for_the_next_pair_and_reconcile_at_exit():
    data = {"X.NS": bars(100, 100, 100, flat=True),
            "A.NS": bars(125, 125, 100), "B.NS": bars(100, 125, 100)}
    universe = [{**PAIR, "y": y, "pair": f"{y}/X"} for y in "AB"]
    rows = [quote(symbol="A.NS"), quote(MONDAY, symbol="A.NS"), quote(MONDAY, symbol="B.NS")]
    result = pairs.run_backtest(data, universe, {**CONFIG, "max_pairs": 2, "borrow": rows})
    first, second = result["trades"]
    assert first["borrow_cost"] == 20
    # Monday's entry uses the balance after three nights at 5 per night.
    assert second["short_quantity"] == pytest.approx((30_000 - 15) / 2 / 3 / 125)
    assert second["borrow_cost"] == 5
    assert result["borrow"] == {"status": "complete", "total_cost": 25, "rejected_openings": []}
    assert result["equity"][-1][1] == pytest.approx(30_000 + first["pnl"] + second["pnl"], abs=0.01)


def test_no_pairs_still_returns_a_borrow_report():
    result = pairs.run_backtest({}, [], CONFIG)
    assert result["trades"] == []
    assert result["borrow"]["status"] == "not_supplied"
    assert result["equity"] == [(START * 86_400, 30_000)]


def test_impossible_borrow_cost_cant_turn_equity_into_infinity():
    with pytest.raises(ValueError, match="borrow cost overflow"):
        pairs.run_sim(market(80), [PAIR], {**CONFIG, "borrow": [quote(rate=1.7e308, quantity=200, symbol="X.NS")]})


@pytest.mark.parametrize("rows,field", [
    ({}, "borrow"), ([None], "borrow"), ([quote(), quote()], "duplicate"),
    ([quote(symbol=" ")], "symbol"), ([quote(day="2025-02-29")], "date"),
    ([quote(day=123)], "date"), ([quote(rate=-1)], "annual_rate_pct"),
    ([quote(rate=True)], "annual_rate_pct"), ([quote(rate="1")], "annual_rate_pct"),
    ([quote(rate=float("nan"))], "annual_rate_pct"), ([quote(rate=float("inf"))], "annual_rate_pct"),
    ([quote(quantity=-1)], "available_quantity"), ([quote(quantity=0.5)], "available_quantity"),
    ([quote(quantity=False)], "available_quantity"), ([quote(rate=10**400)], "annual_rate_pct"),
])
def test_invalid_borrow_series_fails_before_trading(rows, field):
    with pytest.raises(ValueError, match=field):
        pairs.run_sim(market(), [PAIR], {**CONFIG, "borrow": rows})


def cli(tmp_path):
    return subprocess.run(
        [sys.executable, pairs.__file__, "--borrow-json", "rates.json"], cwd=tmp_path,
        env={**os.environ, "BACKTEST_DATA_DIR": str(tmp_path)}, capture_output=True, text=True,
    )


@pytest.mark.parametrize("rows,reason", [(None, "list"), ([quote(), quote()], "duplicate")])
def test_bad_borrow_file_fails_before_loading_market_data(tmp_path, rows, reason):
    (tmp_path / "rates.json").write_text(json.dumps(rows))
    run = cli(tmp_path)
    assert run.returncode == 2
    assert "--borrow-json" in run.stderr and reason in run.stderr
    assert "Traceback" not in run.stderr
    assert not (tmp_path / "multiday_pair_v0.json").exists()


def test_cli_saves_borrow_results_for_each_slippage_run(tmp_path):
    folder = tmp_path / "data_source=fmp/tick_data/stock/granularity=1min/exchange=NSE"
    folder.mkdir(parents=True)
    data = {**market(), "Y.NS": bars(125, 120, 100)}
    pl.DataFrame([
        {"symbol": symbol, "dateEpoch": dk * 86400 + 36000, **bar}
        for symbol, history in data.items() for dk, bar in history.items()
    ]).write_parquet(folder / "bars.parquet")
    discovery = {**PAIR, "beta": 1, "p_adf": 0.01, "half_life_days": 5, "hurst": 0.3}
    (tmp_path / "pair_discovery_phase1.json").write_text(json.dumps({"qualifying": [discovery]}))
    (tmp_path / "rates.json").write_text(json.dumps([quote(quantity=800)]))
    run = cli(tmp_path)
    assert run.returncode == 0, run.stderr
    results = json.loads((tmp_path / "multiday_pair_v0.json").read_text())
    assert results["0"]["borrow"]["total_cost"] == 300
    assert results["0"]["borrow"]["status"] == "missing_data"
    trade, = results["0"]["trades"]
    assert trade["missing_borrow_rate_dates"] == [MONDAY]
    assert results["0"]["metrics"]["final"] == 1_000_000 + trade["pnl"]
    assert results["3"]["borrow"]["rejected_openings"]
    assert results["3"]["metrics"]["trades"] == 0
