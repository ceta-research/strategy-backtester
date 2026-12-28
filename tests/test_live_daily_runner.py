"""scripts/live_daily_runner.py end to end on synthetic bars: the day its orders are dated for."""
import json
import sys

import polars as pl
import pytest

from engine.calendar import get_calendar
from scripts import live_daily_runner as runner


@pytest.mark.parametrize("signal_date,trade_date", [
    ("2027-01-25", "2027-01-27"),  # Republic Day between
    ("2027-01-22", "2027-01-25"),  # a weekend between
])
def test_every_date_in_the_recommendations_is_the_next_session(tmp_path, monkeypatch, signal_date, trade_date):
    signal = runner.date_to_epoch_utc(signal_date)
    days = get_calendar("NSE").trading_day_epochs(signal - 420 * 86400, signal)
    rows = []
    for symbol in ("NIFTYBEES", "HELD", "UP1", "UP2", "UP3"):
        for i, epoch in enumerate(days):
            close = 200.0 + i
            if symbol == "HELD" and epoch == signal:
                close *= 0.85  # through the 8% trailing stop at the signal day's close
            rows.append({"date_epoch": epoch, "open": close - 1, "high": close, "low": close - 1, "close": close,
                         "average_price": close, "volume": 1_000_000.0, "symbol": symbol,
                         "instrument": f"NSE:{symbol}", "exchange": "NSE"})
    monkeypatch.setattr(runner, "fetch_nse_universe", lambda start, end: pl.DataFrame(rows))
    portfolio, output = tmp_path / "portfolio.json", tmp_path / "out.json"
    portfolio.write_text(json.dumps({"as_of_date": signal_date, "cash_available_inr": 1_000_000, "positions": [
        {"symbol": "HELD", "exchange": "NSE", "qty": 10, "avg_price": 400.0, "entry_date": runner.epoch_to_iso(days[-20])}]}))
    monkeypatch.setattr(sys, "argv", ["runner", "--portfolio", str(portfolio), "--signal-date", signal_date,
                                      "--output", str(output)])

    assert runner.main() == 0
    got = json.loads(output.read_text())
    sell, = got["sells"]
    assert (sell["symbol"], sell["status"]) == ("HELD", "fresh")
    assert got["buys"]
    assert got["trade_date"] == sell["strategy_exit_date"] == trade_date
