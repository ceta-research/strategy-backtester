"""Standalone runner behavior against the engine and small local parquet files."""

import json
import runpy
import subprocess
import sys
from pathlib import Path

import polars as pl
import pytest

from engine import charges, intraday_breakout_pipeline
from engine.internal_regime import compute_internal_regime_epochs_hysteresis
from prod_runner import intraday_breakout_prod as runner
from strategies.pair_trading.us_gap_fade_prod import load_us_minute


def test_intraday_charges_match_engine():
    assert runner.nse_intraday_charges is charges.nse_intraday_charges
    for name in (
        "NSE_BROKERAGE_RATE", "NSE_BROKERAGE_CAP", "NSE_STT_INTRADAY_SELL",
        "NSE_EXCHANGE_RATE", "NSE_SEBI_RATE", "NSE_GST_RATE", "NSE_STAMP_DUTY_INTRADAY",
    ):
        assert getattr(runner, name) == getattr(charges, name), name

    cap = charges.NSE_BROKERAGE_CAP / charges.NSE_BROKERAGE_RATE
    amounts = (0, 0.01, 12.34, 12345.67, cap - 1, cap, cap + 1, 5_000_000)
    assert [runner.nse_intraday_charges(v) for v in amounts] == [
        0.0, 0.0, 0.01, 13.09, 70.67, 70.67, 70.67, 1807.66,
    ]


def assert_regime_matches(daily, expected, **kwargs):
    scanned = daily.with_columns(
        pl.when(pl.col("scanner_pass")).then(pl.lit("1")).alias("scanner_config_ids")
    ).drop("scanner_pass")
    actual = runner.compute_regime_hysteresis(daily, **kwargs)
    assert actual == compute_internal_regime_epochs_hysteresis(scanned, **kwargs) == expected


def test_regime_entry_and_exit_boundaries():
    # With a two-bar SMA the fraction above average is the fraction that rose.
    # Touch entry, cross it, hold through the dead zone and exit at zero.
    prices = [100] * 4
    rows = []
    for day, rising in enumerate([0, 3, 4, 2, 1, 0, 4]):
        for i in range(4):
            prices[i] += 1 if i < rising else -1
            rows.append((str(i), day, prices[i], True))
        rows.append(("excluded", day, 1000 - day, False))
    daily = pl.DataFrame(rows, schema=["instrument", "date_epoch", "close", "scanner_pass"], orient="row")
    assert_regime_matches(daily.reverse(), {2, 3, 4, 6}, sma_period=2, entry_threshold=0.75, exit_threshold=0.25)


def test_regime_warmup_and_empty_universe():
    daily = pl.DataFrame({
        "instrument": ["A"] * 26, "date_epoch": range(26),
        "close": range(1, 27), "scanner_pass": [True] * 26,
    })
    assert_regime_matches(daily, {24, 25})
    assert_regime_matches(daily.with_columns(scanner_pass=pl.lit(False)), set())
    assert_regime_matches(daily.clear(), set())


def test_prior_month_universe_matches_engine():
    day = runner.SECONDS_IN_ONE_DAY
    daily = pl.DataFrame({
        "instrument": ["B", "A", "B", "C", "D", "E"],
        "date_epoch": [day, day, 2 * day, 3 * day, 0, 31 * day],
        "turnover": [9, 10, 11, 8, 100, 100],
    })
    # B and A tie on turnover. A gets the final slot.
    assert runner.select_universe is intraday_breakout_pipeline.select_universe
    for frame in (daily, daily.reverse()):
        assert runner.select_universe(frame, 31 * day, min_turnover=10) == ["A", "B"]
        assert runner.select_universe(frame, 31 * day, min_turnover=10, top_n=1) == ["A"]


@pytest.mark.parametrize("override", [False, True])
def test_local_parquet_root(tmp_path, monkeypatch, override):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ("market data" if override else "data")
    if override:
        monkeypatch.setenv("BACKTEST_DATA_DIR", str(root))
    else:
        monkeypatch.delenv("BACKTEST_DATA_DIR", raising=False)
    daily = root / "data_source=nse/charting/granularity=day"
    minute = root / "data_source=fmp/tick_data/stock/granularity=1min"
    daily.mkdir(parents=True)
    pl.DataFrame({"symbol": ["A"], "date_epoch": [1], "close": [5], "volume": [20]}).write_parquet(
        daily / "prices.parquet")
    for exchange, symbol in (("NSE", "A.NS"), ("NASDAQ", "QQQ")):
        folder = minute / f"exchange={exchange}"
        folder.mkdir(parents=True)
        pl.DataFrame({"symbol": [symbol], "dateEpoch": [600 * 60]}).write_parquet(folder / "bars.parquet")

    # The standalone script reads its environment at startup.
    local = runpy.run_path(runner.__file__)
    assert local["load_daily_data"](1, 1)["instrument"].to_list() == ["A"]
    assert local["load_minute_data"]()["symbol"].to_list() == ["A.NS"]
    assert load_us_minute(["QQQ"])["symbol"].to_list() == ["QQQ"]


def test_empty_regime_disables_only_the_local_filter():
    day = 1705276800  # 2024-01-15
    daily = pl.DataFrame({
        "instrument": ["A", "A"], "date_epoch": [day, day - 3 * runner.SECONDS_IN_ONE_DAY],
        "open": [99, 89], "close": [100, 90], "high": [101, 92],
    })
    args = (["A"], day, day)
    assert runner.compute_daily_signals(daily, *args, regime_bull_epochs=set()) == (
        {day: ["A"]}, {day: {"A": 101}},
    )
    assert runner.compute_daily_signals(daily, *args, regime_bull_epochs={day - 1}) == ({}, {})
    # The API computes breadth itself. There aren't enough bars to warm up.
    assert intraday_breakout_pipeline.compute_daily_signals(daily.drop("high"), *args) == {}


def test_local_limit_fills_and_api_execution_stay_distinct():
    bars = pl.DataFrame({
        "symbol": ["A.NS", "A.NS", "B.NS"], "bar_minute": [580, 581, 580],
        "open": [101, 102, 101], "high": [110, 103, 110], "low": [80, 101, 80],
        "close": [105, 102, 105], "volume": [2, 10, 2],
    })
    args = (bars, ["A", "B"], {"A": 100, "B": 100})
    config = dict(max_positions=2, base_position_slots=1, slippage_bps=5, require_gap_up=True,
                  entry_mode="limit", max_entry_bar=10)
    # A gap fills the standing limit even after the deadline for new entries.
    # Only the exit pays slippage. A uses all the margin, leaving no room for B.
    trades, pnl = runner.simulate_intraday_day(*args, config, 100000.111)
    assert trades == [{
        "symbol": "A", "entry_price": 101, "exit_price": 102.46, "entry_minute": 580,
        "exit_type": "target", "pnl": 1366.84, "pnl_pct": 1.4492, "charges": 82.41,
        "order_value": 100000.11,
    }]
    assert pnl == pytest.approx(1366.8416086674952, abs=1e-10)
    # The upper median of A's two volumes is 10. Its first bar fails the 25% cut.
    filtered = dict(config, min_first_bar_volume_ratio=0.25)
    assert runner.simulate_intraday_day(bars, ["A"], args[2], filtered, 100000.111) == ([], 0.0)
    no_gap = dict(config, entry_mode="limit_no_gap", max_entry_bar=120)
    assert runner.simulate_intraday_day(*args, no_gap, 100000.111) == ([], 0.0)

    # Local-only keys can't change API sizing, fills or same-bar exits.
    trades, pnl = intraday_breakout_pipeline.simulate_intraday_day(*args, no_gap, 100000.111)
    assert [(t["symbol"], t["entry_price"], t["order_value"], t["exit_type"]) for t in trades] == [
        ("A", 100, 50000.0555, "target"), ("B", 100, 50000.0555, "target"),
    ]
    assert pnl == pytest.approx(1394.0016649999857, abs=1e-10)


def test_local_month_end_sweep_from_parquet(tmp_path, monkeypatch):
    root = tmp_path / "market data"
    daily = root / "data_source=nse/charting/granularity=day"
    minute = root / "data_source=fmp/tick_data/stock/granularity=1min/exchange=NSE"
    daily.mkdir(parents=True)
    minute.mkdir(parents=True)
    # A's daily high is on another price scale. B has no signal-day minute bar.
    # The next date present after January 31 is February 2.
    signal, trade = 1706659200, 1706832000
    pl.DataFrame([
        dict(symbol=s, date_epoch=epoch, open=close-1, high=200 if s == "A" else 100,
             close=close, volume=10_000_000)
        for s in ("B", "A")
        for epoch, close in [(signal - runner.SECONDS_IN_ONE_DAY, 90), (signal, 100), (trade, 95)]
    ]).write_parquet(daily / "days.parquet")
    pl.DataFrame([
        ("A.NS", signal + 555*60, 96, 100, 95, 98),
        ("A.NS", trade + 555*60, 101, 110, 80, 105),
        ("A.NS", trade + 930*60, 102, 103, 101, 102),
        ("B.NS", trade + 555*60, 104, 111, 103, 106),
    ], schema=["symbol", "dateEpoch", "open", "high", "low", "close"], orient="row").write_parquet(
        minute / "minutes.parquet")

    monkeypatch.setattr(runner, "NSE_DAILY_PATH", daily)
    monkeypatch.setattr(runner, "FMP_MINUTE_PATH", minute)
    static = dict(start_date="2024-01-31", end_date="2024-02-02", initial_capital=100_000)
    simulation = dict(max_positions=2, slippage_bps=[0, 5])
    results = runner.run_pipeline({**static, **simulation})["results"]
    assert [r["final_margin"] for r in results] == [100697.0, 100671.62]
    assert results[1]["equity_points"] == [(signal, 100000.0), (trade, 100671.625)]
    assert results[1]["trade_log"] == [{
        "symbol": "A", "entry_price": 101.05, "exit_price": 102.51, "entry_minute": 555,
        "exit_type": "target", "pnl": 671.62, "pnl_pct": 1.4492, "charges": 53.0,
        "order_value": 50000.0, "trade_date": "2024-02-02",
    }]

    # A direct script invocation must find the shared engine outside the repo.
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(root))
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps(dict(static=static, simulation=simulation)))
    output = tmp_path / "result.json"
    subprocess.run([sys.executable, "-I", Path(runner.__file__).resolve(), config, "--output", output],
                   cwd=tmp_path, check=True)
    compact = json.loads(output.read_text())["results"]
    for row in [*compact, *results]:
        row.pop("elapsed")
    assert compact == [{k: v for k, v in r.items() if k not in ("equity_points", "trade_log")}
                       for r in results]
