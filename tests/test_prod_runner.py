"""Standalone runner behavior against the engine and small local parquet files."""

import runpy

import polars as pl
import pytest

from engine import charges, intraday_breakout_pipeline
from engine.internal_regime import compute_internal_regime_epochs_hysteresis
from prod_runner import intraday_breakout_prod as runner
from strategies.pair_trading.us_gap_fade_prod import load_us_minute


def test_intraday_charges_match_engine():
    for name in (
        "NSE_BROKERAGE_RATE", "NSE_BROKERAGE_CAP", "NSE_STT_INTRADAY_SELL",
        "NSE_EXCHANGE_RATE", "NSE_SEBI_RATE", "NSE_GST_RATE", "NSE_STAMP_DUTY_INTRADAY",
    ):
        assert getattr(runner, name) == getattr(charges, name), name

    cap = charges.NSE_BROKERAGE_CAP / charges.NSE_BROKERAGE_RATE
    for value in (0, 0.01, 12.34, 12345.67, cap - 1, cap, cap + 1, 5_000_000):
        assert runner.nse_intraday_charges(value) == charges.nse_intraday_charges(value), value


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
    # B and A tie on turnover. A gets the final slot in both implementations.
    for select in (runner.select_universe, intraday_breakout_pipeline.select_universe):
        for frame in (daily, daily.reverse()):
            assert select(frame, 31 * day, min_turnover=10) == ["A", "B"]
            assert select(frame, 31 * day, min_turnover=10, top_n=1) == ["A"]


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
