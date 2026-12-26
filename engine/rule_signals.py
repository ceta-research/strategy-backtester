"""Trailing indicators for strategy rules, evaluated on each instrument's own bars."""

import math

import polars as pl

from engine.strategy_rule import amount, nodes, operands
from lib.equity_curve import Frequency


def signal_column(id):
    return f"signal:{id}"


def volatility_column(n):
    return f"volatility:{n}"


def needed(rule, params):
    used = {op["signal"] for op in operands(rule) if "signal" in op}
    columns = {}
    for kind, node in nodes(rule):
        if kind == "select":
            used.add(node["rank_by"])
        if "lookback" in node:
            n = amount(node["lookback"], params)
            columns[volatility_column(n)] = ("volatility", n)
    for name in sorted(used):
        spec = rule["signals"][name]
        n = amount(spec["lookback"], params) if "lookback" in spec else None
        columns[signal_column(name)] = (spec["indicator"], n)
    return columns


def history_days(needed):
    """Allow a quarter for scheduling and extra warm-up for exponentially weighted signals."""
    bars = 0
    for indicator, n in needed.values():
        if indicator == "ema":
            length = 4 * n
        elif indicator == "rsi":
            length = 8 * n + 1
        else:
            length = (n or 1) + (indicator in ("volatility", "total_return"))
        bars = max(bars, length)
    return max(120, math.ceil(bars * 365 / 240))


def _seeded_mean(values, n, alpha):
    # The first n observations contribute one SMA seed. Only later observations update it.
    seeded = pl.when(values.cum_count() <= n).then(values.rolling_mean(n)).otherwise(values)
    return seeded.ewm_mean(alpha=alpha, adjust=False, ignore_nulls=True)


def _indicator(indicator, n):
    close = pl.col("close")
    if indicator == "close":
        return close
    if indicator == "sma":
        return close.rolling_mean(n)
    if indicator == "ema":
        return _seeded_mean(close, n, 2 / (n + 1))
    if indicator == "total_return":
        return close / close.shift(n) - 1
    if indicator == "average_turnover":
        return (pl.col("average_price") * pl.col("volume")).rolling_mean(n)
    if indicator == "drawdown":
        return close / close.rolling_max(n) - 1
    if indicator == "rsi":
        change = close.diff()
        gain = _seeded_mean(change.clip(lower_bound=0), n, 1 / n)
        loss = _seeded_mean((-change).clip(lower_bound=0), n, 1 / n)
        return (pl.when(loss == 0).then(pl.when(gain == 0).then(50.0).otherwise(100.0))
                  .otherwise(100 - 100 / (1 + gain / loss)))
    if indicator == "volatility":
        if n == 1:
            return pl.lit(None, dtype=pl.Float64)
        returns = close / close.shift(1) - 1
        # A rolling variance can retain roundoff from a jump that left the window.
        flat = returns.rolling_min(n) == returns.rolling_max(n)
        annual = math.sqrt(Frequency.DAILY_TRADING.periods_per_year)
        return pl.when(flat).then(0.0).otherwise(returns.rolling_std(n, ddof=1) * annual)
    raise ValueError("unknown indicator")


def signal_rows(bars, needed, keep=None):
    """Compute one full-history column at a time, retaining only the requested rows."""
    bars = bars.sort("instrument", "date_epoch")
    mask = bars.select(keep).to_series() if keep is not None else None
    rows = bars.select("symbol", "instrument", "date_epoch")
    if mask is not None:
        rows = rows.filter(mask)
    computed = {}
    for name, spec in needed.items():
        if spec in computed:
            values = rows[computed[spec]].alias(name)
        else:
            values = bars.select(_indicator(*spec).over("instrument").alias(name)).to_series()
            if mask is not None:
                values = values.filter(mask)
            computed[spec] = name
        rows = rows.with_columns(values)
    return rows
