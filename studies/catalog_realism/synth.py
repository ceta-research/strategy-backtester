"""Synthetic bars and fundamentals for the study's tests: no API, no network.

Every calendar day is a trading day, so day i is EPOCH0 + i days. Each instrument drifts up with a
slow wave, which gives dip-buy and momentum entries; `crashes` plants permanent drops on given days,
and the day after a crash opens 1% under the crash close so a next-open fill is easy to tell apart.
"""
import io
import math

import polars as pl

from lib.cr_client import CetaResearch

EPOCH0 = 1546300800  # 2019-01-01
DAY = 86400
N_DAYS = 730
SYMBOLS = [f"S{i}" for i in range(7)]


def day(i):
    return EPOCH0 + i * DAY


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
    frame = fundamentals() if frame is None else frame
    buf = io.BytesIO()
    frame.write_parquet(buf)
    data = buf.getvalue()
    monkeypatch.setenv("CR_API_KEY", "test")
    monkeypatch.setattr(CetaResearch, "query", lambda self, sql, **kw: data)
