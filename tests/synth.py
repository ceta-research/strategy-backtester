"""Synthetic bars and fundamentals for tests (the engine's and studies/catalog_realism's): no API, no network.

Every calendar day is a trading day, so day i is EPOCH0 + i days. Each instrument drifts up with a
slow wave, which gives dip-buy and momentum entries; `crashes` plants permanent drops on given days,
and the day after a crash opens 1% under the crash close so a next-open fill is easy to tell apart.
"""
import io
import math
import os

import polars as pl

from engine.config_loader import build_config, read_config
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.pipeline import build_context
from engine.signals.base import get_signal_generator
from lib.cr_client import CetaResearch
from scripts.benchmark.cases import load_base

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EPOCH0 = 1546300800  # 2019-01-01
N_DAYS = 730
SYMBOLS = [f"S{i}" for i in range(7)]
# What lets each default trade inside two synthetic years: no regime filter, shorter look-backs and holds,
# and a seven-symbol universe.
TUNING = {
    "momentum_cascade": {"entry": {"regime_sma_period": [0], "breakout_window": [60], "min_momentum_pct": [2],
                                   "accel_threshold_pct": [0.5]}, "exit": {"max_hold_days": [60]}},
    "low_pe": {"entry": {"min_stocks": [1], "max_stocks": [7]}},
    "quality_dip_tiered": {"entry": {"regime_sma_period": [0]}, "exit": {"max_hold_days": [40]}},
    "trending_value": {"exit": {"min_hold_days": [30]}},
    "enhanced_breakout": {"entry": {"consecutive_positive_years": [1], "momentum_percentile": [1.0]},
                          "exit": {"max_hold_days": [60]}},
}


def day(i):
    return EPOCH0 + i * DAY


def at(df, symbol, i, column):
    """One value of a symbol's bar on day i."""
    return df.filter((pl.col("symbol") == symbol) & (pl.col("date_epoch") == day(i)))[column][0]


def tune(cfg, strategy, start, end, prefetch):
    """cfg windowed to synthetic days and tuned so its strategy trades on synthetic bars (in place)."""
    cfg["static"].update(start_epoch=day(start), end_epoch=day(end), prefetch_days=prefetch)
    for section, values in TUNING.get(strategy, {}).items():
        cfg[section].update(values)
    return cfg


def parquet_bytes(df):
    buf = io.BytesIO()
    df.write_parquet(buf)
    return buf.getvalue()


def bars(crashes=None, n_days=N_DAYS):
    """crashes: {(symbol, day index): factor}, a permanent level change from that day's close on."""
    crashes = crashes or {}
    rows = []
    for k, sym in enumerate(SYMBOLS):
        level, prev = 1.0, None
        for i in range(n_days):
            level *= crashes.get((sym, i), 1.0)
            close = (100 + 10 * k) * (1 + 0.0006 * (k + 1) * i + 0.03 * math.sin(i / (9 + k))) * level
            if prev is None:
                op = close
            elif (sym, i - 1) in crashes:
                op = prev * 0.99
            else:
                op = prev * 1.002
            rows.append({"date_epoch": day(i), "open": op, "high": max(op, close) * 1.01,
                         "low": min(op, close) * 0.99, "close": close,
                         "average_price": close, "volume": 3_000_000.0, "symbol": sym,
                         "instrument": f"NSE:{sym}", "exchange": "NSE"})
            prev = close
    return pl.DataFrame(rows).sort(["instrument", "date_epoch"])


class Provider:
    """A data provider that serves fixed bars, windowed as the real ones are."""

    def __init__(self, df):
        self.df = df

    def fetch_ohlcv(self, exchanges, symbols=None, start_epoch=None, end_epoch=None, prefetch_days=400):
        lo = start_epoch - prefetch_days * DAY
        return self.df.filter((pl.col("date_epoch") >= lo) & (pl.col("date_epoch") <= end_epoch))


def fundamentals(period_epochs=None):
    """One FY row per symbol and period end, with every column the three FY generators read.

    Values pass each default screen: P/E 5, ROE 20%, D/E 0.5, market cap 2e10, debt/assets 0.2,
    and earnings and revenue that grow each year by a symbol-specific rate.
    """
    period_epochs = period_epochs or [day(-275), day(90), day(455)]  # 31 Mar of 2018, 2019, 2020
    rows = []
    for k, sym in enumerate(SYMBOLS):
        for y, pe_epoch in enumerate(period_epochs):
            growth = (1.1 + 0.05 * k) ** y
            rows.append({"symbol": f"{sym}.NS", "period_epoch": pe_epoch, "fiscal_year": 2018 + y,
                         "roe": 0.2, "market_cap": 2e10, "pe_ratio": 5.0 + 0.1 * k, "de_ratio": 0.5,
                         "net_income": 1e9 * growth, "revenue": 1e10 * growth, "total_debt": 2e9,
                         "total_assets": 1e10, "equity": 5e9, "gross_profit": 3e9 * (1 + 0.1 * k),
                         "ebitda": 2e9, "enterprise_value": 2e10 * (1 + 0.05 * k),
                         "earnings_yield": 0.1, "price_to_book": 2.0 + 0.1 * k})
    return pl.DataFrame(rows)


def serve_fundamentals(monkeypatch, frame=None):
    """Answer every query the generators send with the fundamentals frame, as parquet."""
    data = parquet_bytes(fundamentals() if frame is None else frame)
    monkeypatch.setenv("CR_API_KEY", "test")
    monkeypatch.setattr(CetaResearch, "query", lambda self, sql, **kw: data)


def default_config(strategy):
    """The strategy's form default (enhanced_breakout, not in the catalog: its champion), tuned to these bars."""
    raw = (read_config(os.path.join(ROOT, "strategies", strategy, "config_champion.yaml"))
           if strategy == "enhanced_breakout" else load_base(strategy))
    start = 520 if strategy == "quality_dip_tiered" else 365  # it needs two years of bars before its first entry
    return tune(raw, strategy, start, N_DAYS - 1, start)


def generate(cfg, df):
    """The orders cfg's generator makes on df, given the bars and the context a pipeline run would give it."""
    config = build_config(cfg)
    s = config["static_config"]
    window = Provider(df).fetch_ohlcv(["NSE"], None, s["start_epoch"], s["end_epoch"], s["prefetch_days"])
    return get_signal_generator(s["strategy_type"]).generate_orders(build_context(config), window)
