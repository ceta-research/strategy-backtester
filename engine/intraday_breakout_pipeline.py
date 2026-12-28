"""Intraday breakout pipeline — day-trading version of eod_breakout.

Hybrid daily + minute architecture:
  Phase 1: Fetch daily OHLCV, compute universe + breakout signals + regime
  Phase 2: For eligible stocks on each day, fetch minute bars
  Phase 3: Simulate intraday entries/exits, accumulate equity

Data is processed month-by-month for memory management.
Minute data is only fetched for stocks passing the daily signal filter.

Usage:
    python -m engine.intraday_breakout_pipeline strategies/intraday_breakout/config_r0_baseline.yaml
"""

from __future__ import annotations

import gc
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from itertools import product

import polars as pl
import yaml

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from engine.calendar import try_get_calendar
from engine.charges import intraday_round_trip_charges
from engine.constants import INR_RISK_FREE_RATE
from engine.errors import DataFetchError, reading
from engine.internal_regime import compute_internal_regime_epochs_hysteresis, compute_internal_regime_epochs
from lib import provenance
from lib.backtest_result import BacktestResult, SweepResult
from lib.cr_client import CetaResearch
from lib.equity_curve import Frequency
from lib.trade_metrics import gross_trade_pnl

SECONDS_IN_ONE_DAY = 86400

_FMP_SUFFIX = {"NSE": ".NS", "BSE": ".BO", "LSE": ".L"}


def _to_fmp_symbol(instrument: str, exchange: str = "NSE") -> str:
    bare = instrument.split(":", 1)[1] if ":" in instrument else instrument
    suffix = _FMP_SUFFIX.get(exchange.upper(), "")
    return f"{bare}{suffix}" if suffix and not bare.endswith(suffix) else bare


def _intraday_charges_fn(exchange: str):
    return lambda order_value: intraday_round_trip_charges(exchange, order_value)


# ── Data fetching ────────────────────────────────────────────────────────

def fetch_daily_data(client: CetaResearch, start_date: str, end_date: str,
                     prefetch_days: int = 500) -> pl.DataFrame:
    """Fetch daily OHLCV for all NSE stocks."""
    # Compute prefetch start
    dt = datetime.strptime(start_date, "%Y-%m-%d")
    pf_dt = dt - timedelta(days=int(prefetch_days * 1.5))  # calendar days
    pf_date = pf_dt.strftime("%Y-%m-%d")

    # nse_charting_day has: date_epoch, symbol, open, high, low, close, volume
    pf_epoch = int(pf_dt.replace(tzinfo=timezone.utc).timestamp())
    end_epoch = int(datetime.strptime(end_date, "%Y-%m-%d")
                    .replace(tzinfo=timezone.utc).timestamp())

    sql = f"""
    SELECT
        symbol AS instrument,
        date_epoch,
        open, high, low, close, volume,
        close * volume AS turnover
    FROM nse.nse_charting_day
    WHERE date_epoch BETWEEN {pf_epoch} AND {end_epoch}
      AND close > 0
      AND volume > 0
    ORDER BY symbol, date_epoch
    """
    print(f"  Fetching daily OHLCV: {pf_date} to {end_date}")
    rows = client.query(sql, memory_mb=16384, threads=6, timeout=600,
                        format="parquet")
    if isinstance(rows, bytes):
        import io
        df = pl.read_parquet(io.BytesIO(rows))
    elif isinstance(rows, list):
        df = pl.DataFrame(rows)
    else:
        df = rows
    print(f"  Daily data: {df.height} rows, {df['instrument'].n_unique()} instruments")
    return df


def fetch_minute_bars(client: CetaResearch, symbols: list[str],
                      date_str: str, exchange: str = "NSE") -> pl.DataFrame:
    """Fetch minute bars for specific symbols on a specific date.

    FMP minute data: timestamps are LOCAL time labeled UTC.
    Session open/close hours come from the shared exchange calendar (`engine.calendar`).
    """
    if not symbols:
        return pl.DataFrame()

    cal = try_get_calendar(exchange)
    if cal is not None:
        session_mins = cal.session_minutes(date_str)
        if session_mins is None:
            return pl.DataFrame()
        open_hour = session_mins[0] // 60
        close_hour = (session_mins[1] + 59) // 60
    else:
        open_hour, close_hour = 9, 16

    # Build symbol list for SQL
    sym_list = ", ".join(f"'{s}'" for s in symbols)

    sql = f"""
    SELECT
        symbol,
        date AS bar_timestamp,
        CAST(epoch(date) AS BIGINT) AS bar_epoch,
        open, high, low, close, volume
    FROM fmp.stock_prices_minute
    WHERE symbol IN ({sym_list})
      AND CAST(date AS DATE) = '{date_str}'
      AND EXTRACT(HOUR FROM date) >= {open_hour}
      AND EXTRACT(HOUR FROM date) < {close_hour}
    ORDER BY symbol, date
    """
    with reading(f"the minute query for {date_str}"):
        rows = client.query(sql, memory_mb=4096, threads=4, timeout=120,
                            format="parquet")
        return pl.DataFrame(rows) if isinstance(rows, list) else rows


def fetch_minute_bars_batch(client: CetaResearch,
                            daily_signals: dict[int, list[str]],
                            month_start: str, month_end: str,
                            exchange: str = "NSE") -> dict:
    """Fetch minute bars for all eligible stocks in a month, one query.

    FMP minute data schema: dateEpoch, symbol, open, high, low, close, volume.
    Timestamps are LOCAL time labeled UTC; session minute bounds come from `engine.calendar`.

    Returns dict of {date_str: pl.DataFrame with columns: symbol, bar_minute, OHLCV}.
    """
    # Collect all unique symbols needed this month
    all_symbols = set()
    for epoch, symbols in daily_signals.items():
        for s in symbols:
            all_symbols.add(_to_fmp_symbol(s, exchange))

    if not all_symbols:
        return {}

    sym_list = ", ".join(f"'{s}'" for s in sorted(all_symbols))

    # Convert date range to epochs
    m_start_epoch = int(datetime.strptime(month_start, "%Y-%m-%d")
                        .replace(tzinfo=timezone.utc).timestamp())
    m_end_epoch = int(datetime.strptime(month_end, "%Y-%m-%d")
                      .replace(tzinfo=timezone.utc).timestamp()) + SECONDS_IN_ONE_DAY

    cal = try_get_calendar(exchange)
    if cal is not None:
        open_min, close_min = cal.minute_range_for_dates(month_start, month_end)
    else:
        open_min, close_min = 555, 930

    sql = f"""
    SELECT
        symbol,
        dateEpoch,
        CAST(CAST(to_timestamp(dateEpoch) AS DATE) AS VARCHAR) AS trade_date,
        CAST((dateEpoch % 86400) / 60 AS INTEGER) AS bar_minute,
        open, high, low, close, volume
    FROM fmp.stock_prices_minute
    WHERE symbol IN ({sym_list})
      AND dateEpoch BETWEEN {m_start_epoch} AND {m_end_epoch}
      AND CAST((dateEpoch % 86400) / 60 AS INTEGER) BETWEEN {open_min} AND {close_min}
    ORDER BY symbol, dateEpoch
    """
    print(f"    Fetching minute bars: {len(all_symbols)} symbols, {month_start} to {month_end}")
    with reading(f"the minute query for {month_start} to {month_end}"):
        rows = client.query(sql, memory_mb=8192, threads=6, timeout=300,
                            format="parquet")
        if isinstance(rows, bytes):
            import io
            df = pl.read_parquet(io.BytesIO(rows))
        elif isinstance(rows, list):
            df = pl.DataFrame(rows)
        else:
            df = rows
        print(f"    Minute data: {df.height} rows, {df['symbol'].n_unique() if df.height > 0 else 0} symbols")

        # Group by trade_date
        result = {}
        if df.height > 0:
            for date_val in df["trade_date"].unique().to_list():
                day_df = df.filter(pl.col("trade_date") == date_val)
                result[str(date_val)] = day_df

        return result


# ── Universe selection ───────────────────────────────────────────────────

def select_universe(df_daily: pl.DataFrame, month_epoch: int,
                    top_n: int = 100,
                    min_turnover: float = 500_000_000) -> list[str]:
    """Select top N stocks by avg daily turnover in the prior month."""
    # Prior month window: 30 trading days before month_epoch
    window_start = month_epoch - 30 * SECONDS_IN_ONE_DAY
    window_end = month_epoch

    df_window = df_daily.filter(
        (pl.col("date_epoch") >= window_start)
        & (pl.col("date_epoch") < window_end)
    )

    avg_turnover = (
        df_window.group_by("instrument", maintain_order=True)
        .agg(pl.col("turnover").mean().alias("avg_turnover"))
        .filter(pl.col("avg_turnover") >= min_turnover)
        .sort(["avg_turnover", "instrument"], descending=[True, False])
        .head(top_n)
    )

    return avg_turnover["instrument"].to_list()


# ── Daily signal computation ─────────────────────────────────────────────

def compute_daily_signals(
    df_daily: pl.DataFrame,
    universe: list[str],
    start_epoch: int,
    end_epoch: int,
    n_day_high: int = 3,
    n_day_ma: int = 10,
    regime_sma_period: int = 50,
    regime_entry_threshold: float = 0.4,
    regime_exit_threshold: float = 0.35,
    exchange: str = "NSE",
) -> dict[int, list[str]]:
    """Compute breakout + regime signals on daily data.

    Returns dict mapping date_epoch -> list of eligible instruments.
    Only dates within [start_epoch, end_epoch] are returned; closed calendar
    dates are dropped before indicator calculation.
    """
    df = df_daily.filter(pl.col("instrument").is_in(universe))
    cal = try_get_calendar(exchange)
    if cal is not None and not df.is_empty():
        open_epochs = [
            ep for ep in df["date_epoch"].unique().to_list()
            if cal.is_trading_day(datetime.fromtimestamp(cal.resolve_session_date_epoch(ep), tz=timezone.utc).date())
        ]
        df = df.filter(pl.col("date_epoch").is_in(open_epochs))
    df = df.sort(["instrument", "date_epoch"])

    # Compute indicators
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

    # Compute regime: internal breadth with hysteresis
    # Need scanner_config_ids for internal regime — mark all as passed
    df_for_regime = df.with_columns(
        pl.lit("1").alias("scanner_config_ids")
    )

    if regime_exit_threshold > 0:
        bull_epochs = compute_internal_regime_epochs_hysteresis(
            df_for_regime, sma_period=regime_sma_period,
            entry_threshold=regime_entry_threshold,
            exit_threshold=regime_exit_threshold,
        )
    else:
        bull_epochs = compute_internal_regime_epochs(
            df_for_regime, sma_period=regime_sma_period,
            threshold=regime_entry_threshold,
        )

    n_bull = len([e for e in bull_epochs if start_epoch <= e <= end_epoch])
    total_days = len(df.filter(
        (pl.col("date_epoch") >= start_epoch)
        & (pl.col("date_epoch") <= end_epoch)
    )["date_epoch"].unique())
    print(f"    Regime: {n_bull} bull days (universe breadth, hysteresis {regime_entry_threshold}/{regime_exit_threshold})")

    # Filter to sim range
    df = df.filter(
        (pl.col("date_epoch") >= start_epoch)
        & (pl.col("date_epoch") <= end_epoch)
    )

    # Entry filter: breakout + bullish candle + regime
    df_signals = df.filter(
        (pl.col("close") >= pl.col("n_day_high_val"))
        & (pl.col("close") > pl.col("n_day_ma"))
        & (pl.col("close") > pl.col("open"))
        & (pl.col("date_epoch").is_in(list(bull_epochs)))
    )

    # Group by date_epoch -> list of eligible instruments
    signals: dict[int, list[str]] = {}
    for row in df_signals.select(["date_epoch", "instrument", "close"]).to_dicts():
        epoch = row["date_epoch"]
        if epoch not in signals:
            signals[epoch] = []
        signals[epoch].append(row["instrument"])

    print(f"    Daily signals: {len(signals)} days with entries, "
          f"{sum(len(v) for v in signals.values())} total candidates")

    return signals


# ── Intraday simulation ──────────────────────────────────────────────────

def simulate_intraday_day(
    minute_df: pl.DataFrame,
    eligible_instruments: list[str],
    signal_day_highs: dict[str, float],
    config: dict,
    margin: float,
    *,
    trade_date: str | None = None,
    exchange: str = "NSE",
) -> tuple[list[dict], float]:
    """Simulate one trading day on minute bars.

    Session open, close, and default square-off times are read from the shared
    exchange calendar (`engine.calendar`), honoring half days and special sessions.
    Entry: price breaks above the signal day's high (prior day from execution perspective).
    Exit: target/stop/trailing/time-stop/EOD close.

    Returns (trade_list, day_pnl).
    """
    target_pct = config.get("target_pct", 1.5) / 100
    stop_pct = config.get("stop_pct", 0.75) / 100
    trailing_stop_pct = config.get("trailing_stop_pct", 0) / 100
    max_entry_bar = config.get("max_entry_bar", 120)  # bars from session start
    cal = try_get_calendar(exchange)
    if cal is not None:
        session_mins = cal.session_minutes(trade_date)
        if session_mins is None:
            return [], 0.0
        open_minute, close_minute = session_mins
        default_exit_minute = cal.square_off_minute(trade_date, buffer_minutes=5)
        if default_exit_minute is None:
            default_exit_minute = close_minute - 5
    else:
        open_minute, close_minute = 555, 930
        default_exit_minute = 925

    if config.get("eod_exit_minute") is not None:
        eod_exit_minute = min(config["eod_exit_minute"], close_minute - 1)
    else:
        eod_exit_minute = min(default_exit_minute, close_minute - 1)
    max_entry_minute = min(open_minute + max_entry_bar, eod_exit_minute - 1)
    max_positions = config.get("max_positions", 5)
    order_value = margin / max_positions if max_positions > 0 else 0
    charges_fn = _intraday_charges_fn(exchange)

    if order_value <= 0 or minute_df.is_empty() or max_entry_minute < open_minute:
        return [], 0.0

    trades = []
    day_pnl = 0.0
    positions_taken = 0

    for inst in eligible_instruments:
        if positions_taken >= max_positions:
            break

        # Get instrument's FMP symbol
        fmp_sym = _to_fmp_symbol(inst, exchange)
        prior_high = signal_day_highs.get(inst)
        if prior_high is None or prior_high <= 0:
            continue

        # Get this instrument's minute bars within the half-open calendar session [open, close)
        inst_bars = minute_df.filter(pl.col("symbol") == fmp_sym)
        if inst_bars.is_empty() and exchange.upper() == "NSE":
            inst_bars = minute_df.filter(pl.col("symbol") == fmp_sym.removesuffix(_FMP_SUFFIX["NSE"]))
        if trade_date is not None:
            inst_bars = inst_bars.filter(
                (pl.col("bar_minute") >= open_minute) & (pl.col("bar_minute") < close_minute)
            )
        inst_bars = inst_bars.sort("bar_minute")
        if inst_bars.is_empty():
            continue

        bars = inst_bars.to_dicts()

        # Find entry: first bar where high > prior_day_high within max_entry_bar
        entry_price = None
        entry_idx = None
        entry_minute = None

        for i, bar in enumerate(bars):
            if bar["bar_minute"] > max_entry_minute:
                break
            if bar["high"] and bar["high"] > prior_high:
                # Entry at breakout price (prior_high + small buffer)
                entry_price = prior_high
                entry_idx = i
                entry_minute = bar["bar_minute"]
                break

        if entry_price is None:
            continue

        # Simulate exit from entry bar onward
        max_price = entry_price
        exit_price = None
        exit_type = None

        for j in range(entry_idx, len(bars)):
            bar = bars[j]
            bar_high = bar["high"] or entry_price
            bar_low = bar["low"] or entry_price
            bar_close = bar["close"] or entry_price

            max_price = max(max_price, bar_high)

            # Target check
            if target_pct > 0 and bar_high >= entry_price * (1 + target_pct):
                exit_price = entry_price * (1 + target_pct)
                exit_type = "target"
                break

            # Stop check
            if stop_pct > 0 and bar_low <= entry_price * (1 - stop_pct):
                exit_price = entry_price * (1 - stop_pct)
                exit_type = "stop"
                break

            # Trailing stop check
            if trailing_stop_pct > 0 and max_price > entry_price:
                trail_stop = max_price * (1 - trailing_stop_pct)
                if bar_low <= trail_stop:
                    exit_price = trail_stop
                    exit_type = "trailing_stop"
                    break

            # EOD exit
            if bar["bar_minute"] >= eod_exit_minute:
                exit_price = bar_close
                exit_type = "eod_close"
                break

        # If no exit triggered, use last bar's close
        if exit_price is None and bars:
            exit_price = bars[-1]["close"] or entry_price
            exit_type = "eod_close"

        if exit_price is None or exit_price <= 0:
            continue

        # Compute P&L with intraday charges
        charges = charges_fn(order_value)
        pnl = gross_trade_pnl(entry_price, exit_price, order_value=order_value) - charges

        trades.append({
            "symbol": inst,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "entry_minute": entry_minute,
            "exit_type": exit_type,
            "pnl": round(pnl, 2),
            "pnl_pct": round((exit_price - entry_price) / entry_price * 100, 4),
            "charges": round(charges, 2),
            "order_value": order_value,
        })

        day_pnl += pnl
        positions_taken += 1

    return trades, day_pnl


# ── Pipeline orchestrator ────────────────────────────────────────────────

@provenance.finishes_run
def run_intraday_breakout_pipeline(config_path: str) -> SweepResult:
    """Run the full intraday breakout backtest."""
    pipeline_start = time.time()

    with open(config_path) as f:
        raw = yaml.safe_load(f)

    static = raw["static"]
    start_date = static["start_date"]
    end_date = static["end_date"]
    initial_capital = static.get("initial_capital", 1_000_000)
    exchange = static.get("exchange", "NSE")
    if exchange.upper() != "NSE":
        raise ValueError(
            f"intraday_breakout_pipeline only supports exchange='NSE' (daily data reads nse.nse_charting_day); got {exchange!r}"
        )
    chunk_months = static.get("chunk_months", 1)

    universe_cfg = raw.get("universe", {})
    daily_cfg = raw.get("daily_signal", {})
    entry_cfg = raw.get("intraday_entry", {})
    exit_cfg = raw.get("intraday_exit", {})
    sim_cfg = raw.get("simulation", {})

    print(f"Loading config: {config_path}")
    print(f"  Date range: {start_date} to {end_date}")
    print(f"  Initial capital: {initial_capital:,}")

    # Build param combos for sweep
    sweep_params = {}
    for section in (universe_cfg, daily_cfg, entry_cfg, exit_cfg, sim_cfg):
        for k, v in section.items():
            sweep_params[k] = v if isinstance(v, list) else [v]

    combos = list(_cartesian(sweep_params))
    print(f"  Config combinations: {len(combos)}")

    sweep = SweepResult("intraday_breakout", "PORTFOLIO", exchange,
                        initial_capital, description="Intraday breakout sweep")
    sweep.provenance = provenance.Run(raw, None)

    client = CetaResearch()

    # Fetch daily data once (covers full range + prefetch)
    df_daily = fetch_daily_data(client, start_date, end_date,
                                prefetch_days=static.get("prefetch_days", 500))

    start_epoch = int(datetime.strptime(start_date, "%Y-%m-%d")
                      .replace(tzinfo=timezone.utc).timestamp())
    end_epoch = int(datetime.strptime(end_date, "%Y-%m-%d")
                    .replace(tzinfo=timezone.utc).timestamp())

    for cfg_idx, params in enumerate(combos):
        print(f"\n--- Config {cfg_idx + 1}/{len(combos)}: {params} ---")

        top_n = params.get("top_n", 100)
        min_turnover = params.get("min_avg_turnover", 500_000_000)

        # Build month boundaries
        months = _month_boundaries(start_date, end_date)
        print(f"  Processing {len(months)} months")

        margin = float(initial_capital)
        all_trades = []
        equity_points = []  # (epoch, value)
        equity_points.append((start_epoch, margin))
        executed_dates: set[str] = set()

        for month_start, month_end, month_epoch in months:
            # Phase 1: Universe selection
            universe = select_universe(df_daily, month_epoch, top_n, min_turnover)
            if not universe:
                continue

            # Phase 2: Daily signals for this month
            m_start_epoch = int(datetime.strptime(month_start, "%Y-%m-%d")
                                .replace(tzinfo=timezone.utc).timestamp())
            m_end_epoch = int(datetime.strptime(month_end, "%Y-%m-%d")
                              .replace(tzinfo=timezone.utc).timestamp())

            signals = compute_daily_signals(
                df_daily, universe, m_start_epoch, m_end_epoch,
                n_day_high=params.get("n_day_high", 3),
                n_day_ma=params.get("n_day_ma", 10),
                regime_sma_period=params.get("internal_regime_sma_period", 50),
                regime_entry_threshold=params.get("internal_regime_threshold", 0.4),
                regime_exit_threshold=params.get("internal_regime_exit_threshold", 0.35),
                exchange=exchange,
            )

            if not signals:
                print(f"    {month_start}: 0 signal days, skipping minute fetch")
                continue

            # Get signal-day highs (breakout level for next-day intraday entry)
            signal_day_highs = _compute_signal_day_highs(df_daily, universe,
                                                          m_start_epoch, m_end_epoch)

            # Resolve T+1 execution dates before fetching minute data so month-end
            # signals rolling into the 1st of the next month (e.g. Feb 1 Budget) are fetched,
            # while never executing past the configured end_date.
            exec_plan = []
            for epoch in sorted(signals.keys()):
                next_date = _next_trading_day(df_daily, epoch, universe, exchange=exchange)
                if next_date is None or next_date > end_date or next_date in executed_dates:
                    continue
                executed_dates.add(next_date)
                exec_plan.append((epoch, next_date))

            if not exec_plan:
                continue

            fetch_end = max(month_end, max(d for _, d in exec_plan))

            # Phase 3: Fetch minute data for eligible stocks
            try:
                minute_data = fetch_minute_bars_batch(
                    client, signals, month_start, fetch_end, exchange=exchange
                )
            except DataFetchError as e:
                return sweep.stop(str(e), "DataFetchError")

            # Phase 4: Simulate each day
            month_trades = 0
            for epoch, next_date in exec_plan:
                minute_df = minute_data.get(next_date, pl.DataFrame())
                if minute_df.is_empty():
                    continue

                day_trades, day_pnl = simulate_intraday_day(
                    minute_df, signals[epoch],
                    signal_day_highs.get(epoch, {}),
                    params, margin,
                    trade_date=next_date,
                    exchange=exchange,
                )

                margin += day_pnl
                all_trades.extend([
                    {**t, "trade_date": next_date} for t in day_trades
                ])
                month_trades += len(day_trades)

                # Record equity point
                next_epoch = int(datetime.strptime(next_date, "%Y-%m-%d")
                                 .replace(tzinfo=timezone.utc).timestamp())
                equity_points.append((next_epoch, margin))

            print(f"    {month_start}: {month_trades} trades, "
                  f"margin={margin:,.0f}")

            gc.collect()

        # Build BacktestResult
        br = BacktestResult("intraday_breakout", params, "PORTFOLIO", exchange,
                            initial_capital, risk_free_rate=INR_RISK_FREE_RATE,
                            equity_curve_frequency=Frequency.DAILY_TRADING)

        for ep, val in equity_points:
            br.add_equity_point(ep, val)

        for t in all_trades:
            trade_epoch = int(datetime.strptime(t["trade_date"], "%Y-%m-%d")
                              .replace(tzinfo=timezone.utc).timestamp())
            br.add_trade(trade_epoch, trade_epoch, t["entry_price"], t["exit_price"],
                         order_value=t["order_value"], charges=t["charges"], symbol=t["symbol"])

        sweep.add_config(params, br)

        s = br.to_dict().get("summary", {})
        cagr = (s.get("cagr") or 0) * 100
        max_dd = (s.get("max_drawdown") or 0) * 100
        sharpe = s.get("sharpe_ratio") or 0
        calmar = s.get("calmar_ratio") or 0
        print(f"\n  Result: CAGR={cagr:.2f}% MDD={max_dd:.2f}% "
              f"Sharpe={sharpe:.3f} Calmar={calmar:.3f} "
              f"Trades={len(all_trades)}")

    elapsed = round(time.time() - pipeline_start, 1)
    print(f"\n--- Intraday Breakout Pipeline Complete: {elapsed}s ---")

    return sweep


# ── Helpers ──────────────────────────────────────────────────────────────

def _month_boundaries(start_date: str, end_date: str) -> list[tuple]:
    """Generate (month_start, month_end, month_start_epoch) tuples."""
    months = []
    dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")

    while dt <= end_dt:
        month_start = dt.strftime("%Y-%m-%d")
        # Month end: last day of this month
        if dt.month == 12:
            next_month = dt.replace(year=dt.year + 1, month=1, day=1)
        else:
            next_month = dt.replace(month=dt.month + 1, day=1)
        month_end_dt = next_month - timedelta(days=1)
        if month_end_dt > end_dt:
            month_end_dt = end_dt
        month_end = month_end_dt.strftime("%Y-%m-%d")

        month_epoch = int(dt.replace(tzinfo=timezone.utc).timestamp())
        months.append((month_start, month_end, month_epoch))

        dt = next_month

    return months


def _compute_signal_day_highs(df_daily: pl.DataFrame, universe: list[str],
                               start_epoch: int, end_epoch: int) -> dict:
    """Get the high of each instrument on each date (the signal day).

    For intraday execution on day E+1, the breakout level is day E's high.

    Returns: {date_epoch: {instrument: signal_day_high}}
    """
    df = (df_daily
          .filter(
              pl.col("instrument").is_in(universe)
              & (pl.col("date_epoch") >= start_epoch)
              & (pl.col("date_epoch") <= end_epoch)
          ))

    result: dict = {}
    for row in df.select(["date_epoch", "instrument", "high"]).to_dicts():
        epoch = row["date_epoch"]
        if epoch not in result:
            result[epoch] = {}
        result[epoch][row["instrument"]] = row["high"]

    return result


def _next_trading_day(df_daily: pl.DataFrame, epoch: int,
                       universe: list[str], exchange: str = "NSE") -> str | None:
    """Find the next trading day after epoch.

    Uses the shared exchange calendar when `exchange` is registered (so T+1 follows the
    exchange schedule even if a daily row is missing, such as a weekend special session).
    Falls back to the next daily row in `df_daily` for unregistered exchanges.
    """
    cal = try_get_calendar(exchange)
    if cal is not None:
        signal_date = datetime.fromtimestamp(cal.resolve_session_date_epoch(epoch), tz=timezone.utc).date()
        return cal.next_trading_day(signal_date).isoformat()

    next_days = (df_daily
                 .filter(
                     (pl.col("date_epoch") > epoch)
                     & pl.col("instrument").is_in(universe)
                 )
                 .select("date_epoch")
                 .unique()
                 .sort("date_epoch")
                 .head(1))

    if next_days.is_empty():
        return None

    next_epoch = next_days["date_epoch"][0]
    return datetime.fromtimestamp(next_epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def _cartesian(params: dict) -> list[dict]:
    """Cartesian product of param lists."""
    if not params:
        return [{}]
    keys = list(params.keys())
    vals = [params[k] for k in keys]
    return [dict(zip(keys, combo)) for combo in product(*vals)]


# ── CLI ──────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python -m engine.intraday_breakout_pipeline <config.yaml> [--output path]")
        sys.exit(1)

    config_path = sys.argv[1]
    output_path = None
    if "--output" in sys.argv:
        output_path = sys.argv[sys.argv.index("--output") + 1]

    sweep = run_intraday_breakout_pipeline(config_path)

    if output_path and sweep.configs:
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        sweep.save(output_path)
        print(f"  Saved {output_path}")
