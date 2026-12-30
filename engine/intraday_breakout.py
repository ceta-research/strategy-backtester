"""Intraday breakout calculations shared by the API and local parquet runners."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import product

import polars as pl

from engine.charges import intraday_round_trip_charges
from engine.constants import SECONDS_IN_ONE_DAY
from lib.trade_metrics import gross_trade_pnl


def date_epoch(date: str) -> int:
    return int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def month_boundaries(start_date: str, end_date: str) -> list[tuple]:
    months = []
    dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    while dt <= end_dt:
        month_start = dt.strftime("%Y-%m-%d")
        if dt.month == 12:
            next_month = dt.replace(year=dt.year + 1, month=1, day=1)
        else:
            next_month = dt.replace(month=dt.month + 1, day=1)
        month_end_dt = min(next_month - timedelta(days=1), end_dt)
        month_end = month_end_dt.strftime("%Y-%m-%d")
        month_epoch = int(dt.replace(tzinfo=timezone.utc).timestamp())
        months.append((month_start, month_end, month_epoch))
        dt = next_month
    return months


def cartesian(params: dict) -> list[dict]:
    """Cartesian product of param lists."""
    if not params:
        return [{}]
    return [dict(zip(params, combo)) for combo in product(*params.values())]


def select_universe(df_daily: pl.DataFrame, month_epoch: int,
                    top_n: int = 100,
                    min_turnover: float = 500_000_000) -> list[str]:
    """Select top N stocks by avg daily turnover in the preceding 30 calendar days."""
    window_start = month_epoch - 30 * SECONDS_IN_ONE_DAY

    avg_turnover = (
        df_daily.filter(
            (pl.col("date_epoch") >= window_start)
            & (pl.col("date_epoch") < month_epoch)
        )
        .group_by("instrument", maintain_order=True)
        .agg(pl.col("turnover").mean().alias("avg_turnover"))
        .filter(pl.col("avg_turnover") >= min_turnover)
        .sort(["avg_turnover", "instrument"], descending=[True, False])
        .head(top_n)
    )

    return avg_turnover["instrument"].to_list()


def daily_signals(df: pl.DataFrame, start_epoch: int, end_epoch: int,
                  n_day_high: int, n_day_ma: int, bull_epochs: set | None, *,
                  include_highs: bool = False) -> tuple[dict, dict]:
    """Use all available history for indicators. None disables the regime filter."""
    df = df.sort(["instrument", "date_epoch"])
    df = df.with_columns([
        pl.col("close")
        .rolling_mean(window_size=n_day_ma, min_samples=1)
        .over("instrument")
        .alias("n_day_ma"),
        pl.col("close")
        .rolling_max(window_size=n_day_high, min_samples=1)
        .over("instrument")
        .alias("n_day_high_val"),
    ])

    eligible = (
        pl.col("date_epoch").is_between(start_epoch, end_epoch)
        & (pl.col("close") >= pl.col("n_day_high_val"))
        & (pl.col("close") > pl.col("n_day_ma"))
        & (pl.col("close") > pl.col("open"))
    )
    if bull_epochs is not None:
        eligible &= pl.col("date_epoch").is_in(list(bull_epochs))

    signals, highs = {}, {}
    columns = ["date_epoch", "instrument"]
    if include_highs:
        columns.append("high")
    for row in df.filter(eligible).select(columns).iter_rows(named=True):
        epoch, instrument = row["date_epoch"], row["instrument"]
        signals.setdefault(epoch, []).append(instrument)
        if include_highs:
            highs.setdefault(epoch, {})[instrument] = row["high"]
    return signals, highs


_FMP_SUFFIX = {"NSE": ".NS", "BSE": ".BO", "LSE": ".L"}


def to_fmp_symbol(instrument: str, exchange: str = "NSE") -> str:
    bare = instrument.split(":", 1)[1] if ":" in instrument else instrument
    suffix = _FMP_SUFFIX.get(exchange.upper(), "")
    return f"{bare}{suffix}" if suffix and not bare.endswith(suffix) else bare


def intraday_charges_fn(exchange: str):
    return lambda order_value: intraday_round_trip_charges(exchange, order_value)


def parquet_symbol(instrument: str) -> str:
    return instrument.replace("NSE:", "") + ".NS"


@dataclass(frozen=True)
class BreakoutSession:
    last_entry: int
    square_off: int
    exchange: str = "NSE"
    bounds: tuple[int, int] | None = None
    local_parquet: bool = False


def _passes_open_filters(bars, prior_high, config):
    first_open = bars[0].get("open")
    if config.get("require_gap_up", False):
        if not first_open or first_open <= prior_high:
            return False
        min_gap = config.get("min_gap_bps", 0)
        if min_gap > 0 and (first_open - prior_high) / prior_high * 10000 < min_gap:
            return False

    # This optional local research filter uses the whole day's positive
    # volumes, including later bars. Keep the upper median for even counts.
    ratio = config.get("min_first_bar_volume_ratio", 0)
    if ratio > 0:
        volumes = sorted(v for b in bars if (v := b.get("volume") or 0) > 0)
        if volumes and (bars[0].get("volume") or 0) < ratio * volumes[len(volumes) // 2]:
            return False
    return True


def _entry(bars, prior_high, session, config, slippage):
    """Return the bar index and fill price, or None if entry is skipped."""
    limit = False
    if session.local_parquet:
        if not _passes_open_filters(bars, prior_high, config):
            return None
        mode = config.get("entry_mode", "market")
        limit = mode in ("limit", "limit_no_gap")
        if limit:
            first_open = bars[0].get("open")
            if not (first_open and first_open > 0):
                return None
            if first_open > prior_high:
                gap = (first_open - prior_high) / prior_high * 10000
                if mode == "limit_no_gap" or gap > config.get("max_gap_bps", 9999):
                    return None
                # A gap fills the standing limit at the first open, even on a late first bar.
                return 0, first_open

    for i, bar in enumerate(bars):
        if bar["bar_minute"] > session.last_entry:
            break
        if bar["high"] and bar["high"] > prior_high:
            if session.local_parquet and not limit:
                return i, max(prior_high, bar.get("open") or prior_high) * (1 + slippage)
            return i, prior_high
    return None


def _exit(bars, start, entry_price, target, stop, trailing, square_off):
    peak = entry_price
    for i in range(start, len(bars)):
        bar = bars[i]
        high = bar["high"] or entry_price
        low = bar["low"] or entry_price
        peak = max(peak, high)
        if target > 0 and high >= entry_price * (1 + target):
            return entry_price * (1 + target), "target"
        if stop > 0 and low <= entry_price * (1 - stop):
            return entry_price * (1 - stop), "stop"
        if trailing > 0 and peak > entry_price and low <= peak * (1 - trailing):
            return peak * (1 - trailing), "trailing_stop"
        if bar["bar_minute"] >= square_off:
            return bar["close"] or entry_price, "eod_close"
    return bars[-1]["close"] or entry_price, "eod_close"


def simulate_day(minute_df: pl.DataFrame, eligible_instruments: list[str],
                 signal_day_highs: dict[str, float], config: dict, margin: float, *,
                 session: BreakoutSession) -> tuple[list[dict], float]:
    """Resolve entries and exits in instrument order and accumulate unrounded P&L."""
    local = session.local_parquet
    max_positions = config.get("max_positions", 5)
    slots = config.get("base_position_slots", max_positions) if local else max_positions
    order_value = margin / slots if slots > 0 else 0
    if order_value <= 0 or minute_df.is_empty():
        return [], 0.0

    target = config.get("target_pct", 1.5) / 100
    stop = config.get("stop_pct", 0.75) / 100
    trailing = config.get("trailing_stop_pct", 0) / 100
    slippage = config.get("slippage_bps", 5) / 10000 if local else 0
    charges_fn = intraday_charges_fn(session.exchange)
    trades = []
    day_pnl = 0.0
    margin_used = 0.0

    for inst in eligible_instruments:
        if len(trades) >= max_positions or (local and margin_used + order_value > margin):
            break
        prior_high = signal_day_highs.get(inst)
        if prior_high is None or prior_high <= 0:
            continue
        symbol = parquet_symbol(inst) if local else to_fmp_symbol(inst, session.exchange)
        frame = minute_df.filter(pl.col("symbol") == symbol)
        if session.bounds is not None:
            frame = frame.filter(pl.col("bar_minute").is_between(*session.bounds, closed="left"))
        if frame.is_empty():
            continue

        bars = frame.sort("bar_minute").to_dicts()
        entry = _entry(bars, prior_high, session, config, slippage)
        if entry is None:
            continue

        idx, entry_price = entry
        # The local runner can't resolve an entry and an exit within the same bar.
        exit_price, exit_type = _exit(bars, idx + 1 if local else idx, entry_price,
                                      target, stop, trailing, session.square_off)
        if exit_price is None or exit_price <= 0:
            continue
        if local:
            exit_price *= 1 - slippage
        charges = charges_fn(order_value)
        pnl = gross_trade_pnl(entry_price, exit_price, order_value=order_value) - charges
        trades.append({
            "symbol": inst,
            "entry_price": round(entry_price, 2) if local else entry_price,
            "exit_price": round(exit_price, 2) if local else exit_price,
            "entry_minute": bars[idx]["bar_minute"],
            "exit_type": exit_type,
            "pnl": round(pnl, 2),
            "pnl_pct": round((exit_price - entry_price) / entry_price * 100, 4),
            "charges": round(charges, 2),
            "order_value": round(order_value, 2) if local else order_value,
        })
        day_pnl += pnl
        margin_used += order_value

    return trades, day_pnl


class BreakoutBook:
    """Track one sweep combination across months, including days with no fills."""

    def __init__(self, start_epoch: int, initial_capital: float):
        self.margin = float(initial_capital)
        self.trades = []
        self.equity_points = [(start_epoch, self.margin)]

    def record_day(self, epoch: int, trades: list[dict], pnl: float):
        self.margin += pnl
        date = datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")
        self.trades.extend({**t, "trade_date": date} for t in trades)
        self.equity_points.append((epoch, self.margin))
