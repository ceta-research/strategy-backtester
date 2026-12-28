"""Portfolio turnover and the six metrics shared by forward records and backtests."""

import json
import math

import pytest

from lib import metrics
from lib.backtest_result import BacktestResult, SweepResult
from lib.equity_curve import EquityCurve, Frequency

DAY = 86400
KEYS = {"total_return", "annualized_volatility", "sharpe_ratio", "max_drawdown", "win_rate", "turnover"}


def curve(*values):
    return EquityCurve.from_pairs([(i * DAY, v) for i, v in enumerate(values)], Frequency.DAILY_TRADING)


def fill(side, quantity, price, charges=0, symbol="A"):
    return dict(symbol=symbol, side=side, quantity=quantity, price=price, charges=charges)


def test_summary_counts_both_legs_at_execution_prices_for_the_matched_quantity(capsys):
    result = BacktestResult("example", {}, "PORTFOLIO", "NSE", 1000)
    for i, value in enumerate([1000, 1300, 1000]):
        result.add_equity_point(i * DAY, value)
    # One order to buy ten fills eight. Both sales refer to that same entry fill.
    entry = dict(requested_quantity=10, quantity=8, price=51)
    for i, quantity, price in [(1, 3, 60), (2, 5, 48)]:
        result.add_trade(0, i * DAY, 50, price + 1, quantity, charges=1, slippage=2 * quantity,
                         fills={"entry": entry, "exit": dict(quantity=quantity, price=price)})
    result.add_trade(DAY, 2 * DAY, 25, 20, 2, side="SHORT", charges=3)
    # Bought 408, sold 180 and 240, shorted 50 and covered 40. Mean equity is 1,100.
    assert result.to_dict()["summary"]["turnover"] == pytest.approx(918 / 1100)
    result.print_summary()
    assert "Turnover: 83.5%" in " ".join(capsys.readouterr().out.split())


def test_backtest_curve_and_fills_reproduce_all_six_metrics(tmp_path):
    result = BacktestResult("fixture", {}, "PORTFOLIO", "NSE", 2000, risk_free_rate=0.07,
                            equity_curve_frequency=Frequency.DAILY_TRADING)
    for i, value in enumerate([2000, 1990, 2030, 2017]):
        result.add_equity_point(i * DAY, value)
    result.add_trade(0, DAY, 100, 101, 4, charges=4, symbol="A")
    result.add_trade(0, 2 * DAY, 100, 104, 6, charges=6, symbol="A")
    result.add_trade(DAY, 3 * DAY, 60, 58, 2, charges=5, side="SHORT", symbol="B")
    sweep = SweepResult("fixture", "PORTFOLIO", "NSE", 2000)
    sweep.add_config({}, result)
    path = tmp_path / "sweep.json"
    sweep.save(path, catalog=False)
    saved = json.loads(path.read_text())
    row = saved["detailed"][0]
    summary = row["summary"]
    assert summary["win_rate"] == 0.3333
    expected = {key: summary[key] for key in KEYS}
    assert all(value is not None for value in expected.values())
    assert expected == {key: saved["all_configs"][0][key] for key in KEYS}
    equity = EquityCurve.from_pairs([(p["epoch"], p["value"]) for p in row["equity_curve"]],
                                    Frequency.DAILY_TRADING)
    executions = [fill("BUY", 10, 100, 10), fill("SELL", 4, 101), fill("SELL", 2, 60, 5, "B"),
                  fill("SELL", 6, 104), fill("BUY", 2, 58, symbol="B")]
    for fills in (row["trades"], executions):
        assert metrics.compute_forward_metrics(equity, fills, risk_free_rate=0.07) == expected


def test_no_fills_and_flat_equity_distinguish_zero_from_undefined():
    result = BacktestResult("cash", {}, "PORTFOLIO", "NSE", 100)
    equity = curve(100, 100, 100)
    for point in zip(equity.epochs, equity.values):
        result.add_equity_point(*point)
    expected = {
        "total_return": 0, "annualized_volatility": 0, "sharpe_ratio": None,
        "max_drawdown": 0, "win_rate": None, "turnover": 0,
    }
    summary = result.to_dict()["summary"]
    assert {key: summary[key] for key in KEYS} == expected
    assert metrics.compute_forward_metrics(equity, []) == expected


@pytest.mark.parametrize("equity", [curve(), curve(100)])
def test_no_equity_interval_leaves_only_closed_trade_results(equity):
    fills = [fill("BUY", 1, 10), fill("SELL", 1, 9)]
    assert metrics.compute_forward_metrics(equity, fills) == {**dict.fromkeys(KEYS), "win_rate": 0}
    result = BacktestResult("short", {}, "A", "NSE", 100)
    for epoch, value in zip(equity.epochs, equity.values):
        result.add_equity_point(epoch, value)
    assert result.to_dict()["summary"]["turnover"] is None


def test_two_points_and_an_open_position():
    got = metrics.compute_forward_metrics(curve(100, 90), [fill("BUY", 5, 10)])
    assert got["total_return"] == got["max_drawdown"] == pytest.approx(-0.1)
    assert got["annualized_volatility"] is got["sharpe_ratio"] is got["win_rate"] is None
    assert got["turnover"] == pytest.approx(50 / 95)


def test_null_fill_legs_fall_back_to_trade_prices_independently():
    trades = [
        dict(entry_price=10, exit_price=12, quantity=2, net_pnl=2,
             fills={"entry": None, "exit": {"price": 11}}),
        dict(entry_price=20, exit_price=None, quantity=3, net_pnl=None,
             fills={"entry": {"price": 21}, "exit": None}),
    ]
    got = metrics.compute_forward_metrics(curve(100, 100), trades)
    assert got["turnover"] == pytest.approx((2 * (10 + 11) + 3 * 21) / 100)
    assert got["win_rate"] == 1


def test_null_and_omitted_charges_default_to_zero():
    buy = fill("BUY", 1, 10, charges=None)
    sell = fill("SELL", 1, 11)
    del sell["charges"]
    got = metrics.compute_forward_metrics(curve(100, 101), [buy, sell])
    assert got["win_rate"] == 1
    assert got["turnover"] == pytest.approx(21 / 100.5)


@pytest.mark.parametrize("price, charges", [
    (None, 0), (True, 0), ("10", 0), (-1, 0), (math.inf, 0), (math.nan, 0),
    (10, False), (10, "1"), (10, math.inf), (10, math.nan),
])
def test_invalid_fill_price_or_charges_raise_value_error(price, charges):
    with pytest.raises(ValueError):
        metrics.compute_forward_metrics(curve(100, 101), [fill("BUY", 1, price, charges)])


def test_partial_sale_across_lots_allocates_both_fees_and_leaves_the_remainder_open():
    # Four shares from the first lot earn 4 after fees. The next two break even.
    fills = [fill("BUY", 4, 10, 4), fill("BUY", 6, 11, 6), fill("SELL", 6, 13, 6)]
    got = metrics.compute_forward_metrics(curve(200, 200, 200), iter(fills))
    assert got["win_rate"] == 0.5
    assert got["turnover"] == pytest.approx((40 + 66 + 78) / 200)


def test_zero_average_equity_has_no_turnover_or_return():
    got = metrics.compute_forward_metrics(curve(0, 0, 0), [fill("BUY", 1, 10)])
    assert got == dict.fromkeys(KEYS)


def test_reversal_splits_costs_and_rounds_the_short_profit_before_classifying_it():
    fills = [fill("BUY", 2, 10), fill("SELL", 5, 12, 5), fill("BUY", 3, 10.999)]
    got = metrics.compute_forward_metrics(curve(100, 101, 102), fills)
    # The long earns 2. The short earns 0.003 after its share of the sale fee.
    assert got["win_rate"] == 0.5
    assert got["turnover"] == pytest.approx((20 + 60 + 32.997) / 101)


def test_an_unrepresentable_annual_return_only_loses_sharpe():
    equity = EquityCurve([0, 60, 120], [100, 102, 101], Frequency.INTRADAY_1MIN)
    got = metrics.compute_forward_metrics(equity, [])
    assert got["sharpe_ratio"] is None
    assert got["annualized_volatility"] > 0
    assert got["total_return"] == pytest.approx(0.01)
    assert got["max_drawdown"] == pytest.approx(-1 / 102)


def test_finite_annual_return_can_overflow_sharpe():
    equity = EquityCurve([0, 60, 120], [100, 100.2, 100.27], Frequency.INTRADAY_1MIN)
    assert math.isfinite(metrics.compute_metrics_from_curve(equity)["portfolio"]["cagr"])
    got = metrics.compute_forward_metrics(equity, [])
    assert 0 < got["annualized_volatility"] < 1
    assert got["sharpe_ratio"] is None
    json.dumps(got, allow_nan=False)


def test_overflowing_sortino_and_calmar_leave_finite_sharpe_intact():
    equity = EquityCurve([0, 60, 120], [100, 100.28, 100.27], Frequency.INTRADAY_1MIN)
    got = metrics.compute_metrics_from_curve(equity)["portfolio"]
    assert math.isfinite(got["sharpe_ratio"])
    assert got["max_drawdown"] < 0
    assert got["sortino_ratio"] is got["calmar_ratio"] is None
    json.dumps(got, allow_nan=False)


@pytest.mark.parametrize("profile", ["delivery_v1", "stress_v1"])
def test_replay_the_actual_executions_of_a_profiled_backtest(profile):
    from engine.execution import execution_profile
    from tests.test_rule_portfolio import hold, run

    account = run([(0, hold(A=0.5)), (1, hold(A=0.2))], {"A": [100, 105, 98, 95]},
                  profile=execution_profile(profile))
    result = BacktestResult("rebalance", {}, "A", "NSE", 10_000, equity_curve_frequency=Frequency.DAILY_TRADING)
    for point in account.curve:
        result.add_equity_point(*point)
    for trade in account.trades:
        result.add_trade(**trade)
    saved = result.to_dict()
    first, last = saved["trades"]
    assert first["fills"]["entry"] == last["fills"]["entry"]
    fills = [
        dict(first["fills"]["entry"], symbol="A", side="BUY"),
        dict(first["fills"]["exit"], symbol="A", side="SELL"),
        dict(last["fills"]["exit"], symbol="A", side="SELL"),
    ]
    equity = EquityCurve.from_pairs(result.equity_curve, Frequency.DAILY_TRADING)
    assert metrics.compute_forward_metrics(equity, fills) == {key: saved["summary"][key] for key in KEYS}
