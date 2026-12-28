"""End-to-end checks for the daily runner on synthetic NSE bars."""
import json
import sys

import polars as pl
import pytest

from engine.calendar import get_calendar
from scripts import live_daily_runner as runner


def _recommendations(tmp_path, monkeypatch, signal_date, holdings, max_positions=None):
    signal = runner.date_to_epoch_utc(signal_date)
    days = get_calendar("NSE").trading_day_epochs(signal - 420 * 86400, signal)
    rows = []
    for symbol in ("NIFTYBEES", *holdings, "UP1", "UP2", "UP3"):
        for i, epoch in enumerate(days):
            sessions_ago = len(days) - 1 - i
            if symbol == "STALE" and sessions_ago == 0:
                continue
            close = 500.0 - sessions_ago
            if (symbol == "FRESH" and sessions_ago == 0) or (symbol == "OVERDUE" and sessions_ago == 1):
                close *= 0.85  # through the 8% trailing stop
            rows.append({"date_epoch": epoch, "open": close - 1, "high": close, "low": close - 1, "close": close,
                         "average_price": close, "volume": 1_000_000.0, "symbol": symbol,
                         "instrument": f"NSE:{symbol}", "exchange": "NSE"})
    monkeypatch.setattr(runner, "fetch_nse_universe", lambda start, end: pl.DataFrame(rows))
    portfolio, output = tmp_path / "portfolio.json", tmp_path / "out.json"
    positions = [
        {"symbol": symbol, "exchange": "NSE", "qty": 10, "avg_price": 400.0, "entry_date": runner.epoch_to_iso(days[-20])}
        for symbol in holdings
    ]
    portfolio.write_text(json.dumps({"as_of_date": signal_date, "cash_available_inr": 1_000_000, "positions": positions}))
    argv = ["runner", "--portfolio", str(portfolio), "--signal-date", signal_date, "--output", str(output)]
    if max_positions is not None:
        argv.extend(["--max-positions", str(max_positions)])
    monkeypatch.setattr(sys, "argv", argv)

    assert runner.main() == 0
    return json.loads(output.read_text())


@pytest.mark.parametrize("signal_date,trade_date", [
    ("2027-01-25", "2027-01-27"),  # Republic Day between
    ("2027-01-22", "2027-01-25"),  # a weekend between
])
def test_every_date_in_the_recommendations_is_the_next_session(tmp_path, monkeypatch, signal_date, trade_date):
    got = _recommendations(tmp_path, monkeypatch, signal_date, ["FRESH"])
    sell, = got["sells"]
    assert (sell["symbol"], sell["status"], sell["exit_reason"]) == ("FRESH", "fresh", "trailing_stop")
    assert got["buys"]
    assert got["trade_date"] == sell["strategy_exit_date"] == trade_date


@pytest.mark.parametrize("symbol,valuation_price", [
    ("HELD", 500.0),  # signal-day close
    ("STALE", 400.0),  # no signal-day quote, so the runner uses the average cost
])
def test_held_position_keeps_its_slot_and_value(tmp_path, monkeypatch, symbol, valuation_price):
    got = _recommendations(tmp_path, monkeypatch, "2027-01-25", [symbol], max_positions=2)
    assert got["sells"] == []
    assert got["cash_available_post_exits_inr"] == 1_000_000
    assert got["slots_open"] == 1
    buy, = got["buys"]
    assert buy["symbol"] != symbol
    assert buy["per_position_target_inr"] == (1_000_000 + 10 * valuation_price) / 2


def test_only_triggered_exits_are_fresh_or_overdue(tmp_path, monkeypatch):
    got = _recommendations(tmp_path, monkeypatch, "2027-01-25", ["HELD", "FRESH", "OVERDUE"])
    assert {(s["symbol"], s["status"], s["exit_reason"], s["strategy_exit_date"]) for s in got["sells"]} == {
        ("FRESH", "fresh", "trailing_stop", "2027-01-27"),
        ("OVERDUE", "overdue", "trailing_stop", "2027-01-25"),
    }
    assert got["slots_open"] == got["max_positions"] - 1
    assert got["cash_available_post_exits_inr"] == 1_000_000 + 10 * (425.0 + 500.0)
