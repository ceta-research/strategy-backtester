"""Intraday breakout pipeline — prod runner (local parquet, no API).

Reads daily and minute parquet under BACKTEST_DATA_DIR (default: ./data).
Loads the whole date range into memory. Keep the engine/ and lib/ folders
beside prod_runner/ when copying the runners to an offline machine.

Usage (from the runner directory):
    python3 intraday_breakout_prod.py config_r0.yaml --output results.json
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import glob
from pathlib import Path

import polars as pl

# Tuning scripts also import this file with only prod_runner/ on sys.path.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# These names are also imported by the other standalone runners.
from engine.charges import (
    NSE_BROKERAGE_CAP, NSE_BROKERAGE_RATE, NSE_EXCHANGE_RATE, NSE_GST_RATE,
    NSE_SEBI_RATE, NSE_STAMP_DUTY_INTRADAY, NSE_STT_INTRADAY_SELL, nse_intraday_charges,
)
from engine.constants import INR_RISK_FREE_RATE, SECONDS_IN_ONE_DAY
from engine.internal_regime import compute_internal_regime_epochs_hysteresis
from engine.intraday_breakout import (
    BreakoutBook, BreakoutSession, cartesian as _cartesian, daily_signals, date_epoch,
    month_boundaries as _month_boundaries, parquet_symbol, select_universe, simulate_day,
)

DATA_DIR = os.path.expanduser(os.environ.get("BACKTEST_DATA_DIR", "data"))
NSE_DAILY_PATH = os.path.join(DATA_DIR, "data_source=nse/charting/granularity=day")
FMP_MINUTE_PATH = os.path.join(DATA_DIR, "data_source=fmp/tick_data/stock/granularity=1min/exchange=NSE")


# ── Data loading ─────────────────────────────────────────────────────────

def load_daily_data(start_epoch: int, end_epoch: int) -> pl.DataFrame:
    """Load NSE daily OHLCV from local parquet files."""
    t0 = time.time()
    parquet_files = sorted(glob.glob(os.path.join(NSE_DAILY_PATH, "*.parquet")))
    if not parquet_files:
        raise FileNotFoundError(f"No parquet files in {NSE_DAILY_PATH}")

    dfs = []
    for f in parquet_files:
        df = pl.read_parquet(f)
        # Filter to relevant columns and date range
        if "date_epoch" in df.columns:
            df = df.filter(
                (pl.col("date_epoch") >= start_epoch)
                & (pl.col("date_epoch") <= end_epoch)
            )
        dfs.append(df)

    df = pl.concat(dfs, how="vertical_relaxed")

    # Normalize column names
    rename_map = {}
    if "symbol" in df.columns and "instrument" not in df.columns:
        rename_map["symbol"] = "instrument"
    if rename_map:
        df = df.rename(rename_map)

    # Add turnover if missing
    if "turnover" not in df.columns and "close" in df.columns and "volume" in df.columns:
        df = df.with_columns(
            (pl.col("close") * pl.col("volume")).alias("turnover")
        )

    # Filter valid rows
    df = df.filter(
        (pl.col("close") > 0)
        & (pl.col("volume") > 0)
    ).sort(["instrument", "date_epoch"])

    elapsed = round(time.time() - t0, 1)
    print(f"  Daily data: {df.height:,} rows, {df['instrument'].n_unique()} instruments ({elapsed}s)")
    return df


def load_minute_data(symbols: set[str] | None = None) -> pl.DataFrame:
    """Load NSE minute OHLCV from local parquet files.

    If symbols is provided, filter to those symbols only.
    FMP uses SYMBOL.NS format.
    """
    t0 = time.time()
    parquet_files = sorted(glob.glob(os.path.join(FMP_MINUTE_PATH, "*.parquet")))
    if not parquet_files:
        raise FileNotFoundError(f"No parquet files in {FMP_MINUTE_PATH}")

    print(f"  Loading minute data: {len(parquet_files)} files...")
    dfs = []
    for i, f in enumerate(parquet_files):
        df = pl.read_parquet(f)
        if symbols:
            df = df.filter(pl.col("symbol").is_in(list(symbols)))
        # Compute bar_minute from dateEpoch (timestamps are local time labeled UTC)
        # NSE session: 09:15 (555) to 15:30 (930)
        df = df.with_columns(
            ((pl.col("dateEpoch") % SECONDS_IN_ONE_DAY) // 60).cast(pl.Int32).alias("bar_minute"),
            (pl.col("dateEpoch") // SECONDS_IN_ONE_DAY).cast(pl.Int32).alias("date_key"),
        )
        # Filter to trading hours
        df = df.filter(
            (pl.col("bar_minute") >= 555)
            & (pl.col("bar_minute") <= 930)
        )
        dfs.append(df)
        if (i + 1) % 20 == 0:
            print(f"    Loaded {i + 1}/{len(parquet_files)} files...")

    df = pl.concat(dfs, how="vertical_relaxed")
    df = df.sort(["symbol", "dateEpoch"])

    elapsed = round(time.time() - t0, 1)
    print(f"  Minute data: {df.height:,} rows, {df['symbol'].n_unique()} symbols ({elapsed}s)")
    return df


# ── Internal regime (from engine/internal_regime.py) ─────────────────────

def compute_regime_hysteresis(
    df: pl.DataFrame,
    sma_period: int = 50,
    entry_threshold: float = 0.45,
    exit_threshold: float = 0.35,
) -> set:
    """Compute internal regime with hysteresis from daily data.

    Expects df with columns: instrument, date_epoch, close, scanner_pass (bool).
    """
    scanned = df.with_columns(
        pl.when(pl.col("scanner_pass")).then(pl.lit("1")).alias("scanner_config_ids")
    )
    return compute_internal_regime_epochs_hysteresis(
        scanned, sma_period, entry_threshold, exit_threshold,
    )


def compute_daily_signals(
    df_daily: pl.DataFrame,
    universe: list[str],
    start_epoch: int,
    end_epoch: int,
    n_day_high: int = 3,
    n_day_ma: int = 10,
    regime_bull_epochs: set = None,
) -> tuple[dict, dict]:
    """Compute breakout signals + signal-day highs.

    Returns:
        signals: {date_epoch: [instruments]}
        signal_day_highs: {date_epoch: {instrument: high}}
    """
    # In local sweeps an empty precomputed set disables the regime filter.
    df = df_daily.filter(pl.col("instrument").is_in(universe))
    return daily_signals(df, start_epoch, end_epoch, n_day_high, n_day_ma,
                         regime_bull_epochs or None, include_highs=True)


def simulate_intraday_day(
    minute_df: pl.DataFrame,
    eligible_instruments: list[str],
    signal_day_highs: dict[str, float],
    config: dict,
    margin: float,
) -> tuple[list[dict], float]:
    """Simulate one trading day on minute bars."""
    session = BreakoutSession(
        last_entry=555 + config.get("max_entry_bar", 120),
        square_off=config.get("eod_exit_minute", 925),
        local_parquet=True,
    )
    return simulate_day(minute_df, eligible_instruments, signal_day_highs, config, margin,
                        session=session)


# ── Pipeline ─────────────────────────────────────────────────────────────

def run_pipeline(config: dict) -> dict:
    """Run full intraday breakout backtest from config dict."""
    pipeline_start = time.time()

    start_date = config["start_date"]
    end_date = config["end_date"]
    initial_capital = config.get("initial_capital", 1_000_000)
    prefetch_days = config.get("prefetch_days", 500)

    start_epoch, end_epoch = date_epoch(start_date), date_epoch(end_date)
    prefetch_epoch = start_epoch - int(prefetch_days * 1.5 * SECONDS_IN_ONE_DAY)

    # Phase 1: Load all data
    print("\n--- Loading data ---")
    df_daily = load_daily_data(prefetch_epoch, end_epoch)

    # Get universe to filter minute data
    top_n = config.get("top_n", 100)
    min_turnover = config.get("min_avg_turnover", 500_000_000)

    # Build set of all possible universe symbols across all months
    months = _month_boundaries(start_date, end_date)
    all_universe_symbols = set()
    for _, _, month_epoch in months:
        universe = select_universe(df_daily, month_epoch, top_n, min_turnover)
        for inst in universe:
            fmp_sym = parquet_symbol(inst)
            all_universe_symbols.add(fmp_sym)
    print(f"  Universe symbols (all months): {len(all_universe_symbols)}")

    df_minute = load_minute_data(symbols=all_universe_symbols)

    # Pre-index minute data by date_key for fast lookup
    print("  Indexing minute data by date...")
    minute_by_date: dict[int, pl.DataFrame] = {}
    if df_minute.height > 0:
        for date_key in df_minute["date_key"].unique().to_list():
            minute_by_date[date_key] = df_minute.filter(pl.col("date_key") == date_key)
    print(f"  Indexed {len(minute_by_date)} trading days")

    # Pre-compute per-symbol per-day high FROM MINUTE DATA.
    # This avoids split-adjustment mismatch between daily (NSE charting)
    # and minute (FMP) data sources. The daily high for breakout level
    # must come from the same price basis as minute entries/exits.
    print("  Computing per-day highs from minute data...")
    minute_daily_highs: dict[int, dict[str, float]] = {}  # {date_key: {fmp_symbol: high}}
    if df_minute.height > 0:
        daily_high_df = (
            df_minute.group_by(["date_key", "symbol"])
            .agg(pl.col("high").max().alias("day_high"))
        )
        for row in daily_high_df.to_dicts():
            dk = row["date_key"]
            if dk not in minute_daily_highs:
                minute_daily_highs[dk] = {}
            minute_daily_highs[dk][row["symbol"]] = row["day_high"]
    print(f"  Computed daily highs for {len(minute_daily_highs)} days")

    # Phase 2: Compute regime
    print("\n--- Computing regime ---")
    regime_sma = config.get("internal_regime_sma_period", 50)
    regime_entry_thr = config.get("internal_regime_threshold", 0.4)
    regime_exit_thr = config.get("internal_regime_exit_threshold", 0.35)

    # Mark scanner-passed rows (liquidity filter for regime computation)
    df_for_regime = df_daily.with_columns(
        (pl.col("turnover") >= min_turnover).alias("scanner_pass")
    )
    bull_epochs = compute_regime_hysteresis(
        df_for_regime, sma_period=regime_sma,
        entry_threshold=regime_entry_thr,
        exit_threshold=regime_exit_thr,
    )
    n_bull = len([e for e in bull_epochs if start_epoch <= e <= end_epoch])
    print(f"  Regime: {n_bull} bull days (hysteresis {regime_entry_thr}/{regime_exit_thr})")

    # Phase 3: Build sweep configs
    sweep_keys = ["target_pct", "stop_pct", "trailing_stop_pct", "max_entry_bar",
                   "max_positions", "eod_exit_minute", "slippage_bps",
                   "entry_mode", "max_gap_bps", "base_position_slots",
                   "require_gap_up", "min_gap_bps", "min_first_bar_volume_ratio"]
    sweep_params = {}
    for k in sweep_keys:
        v = config.get(k)
        if v is not None:
            sweep_params[k] = v if isinstance(v, list) else [v]

    combos = _cartesian(sweep_params)
    n_day_high = config.get("n_day_high", 3)
    n_day_ma = config.get("n_day_ma", 10)

    print(f"\n--- Running {len(combos)} config(s) ---")
    results = []

    for cfg_idx, sim_params in enumerate(combos):
        cfg_start = time.time()
        book = BreakoutBook(start_epoch, initial_capital)

        for _, month_end, month_epoch in months:
            universe = select_universe(df_daily, month_epoch, top_n, min_turnover)
            if not universe:
                continue

            signals, _daily_highs = compute_daily_signals(
                df_daily, universe, month_epoch, date_epoch(month_end),
                n_day_high=n_day_high, n_day_ma=n_day_ma,
                regime_bull_epochs=bull_epochs,
            )
            # _daily_highs from daily data is NOT used for execution prices
            # (split-adjustment mismatch). We use minute-derived highs instead.

            if not signals:
                continue

            # Find next trading days
            all_daily_epochs = sorted(
                df_daily.filter(pl.col("instrument").is_in(universe))
                ["date_epoch"].unique().to_list()
            )
            next_day_map = {}
            for i, ep in enumerate(all_daily_epochs):
                if i + 1 < len(all_daily_epochs):
                    next_day_map[ep] = all_daily_epochs[i + 1]

            for epoch in sorted(signals.keys()):
                next_epoch = next_day_map.get(epoch)
                if next_epoch is None:
                    continue

                date_key = next_epoch // SECONDS_IN_ONE_DAY
                minute_df = minute_by_date.get(date_key, pl.DataFrame())
                if minute_df.is_empty():
                    continue

                # Build signal-day highs from MINUTE data (consistent price basis).
                # Signal day = epoch. Its date_key:
                signal_date_key = epoch // SECONDS_IN_ONE_DAY
                signal_minute_highs = minute_daily_highs.get(signal_date_key, {})

                # Convert instrument names to match minute data format
                # signals[epoch] has bare symbols like "RELIANCE"
                # minute_daily_highs has FMP format like "RELIANCE.NS"
                sig_highs_for_sim = {}
                for inst in signals[epoch]:
                    fmp_sym = parquet_symbol(inst)
                    if fmp_sym in signal_minute_highs:
                        sig_highs_for_sim[inst] = signal_minute_highs[fmp_sym]

                day_trades, day_pnl = simulate_intraday_day(
                    minute_df, signals[epoch],
                    sig_highs_for_sim,
                    sim_params, book.margin,
                )

                book.record_day(next_epoch, day_trades, day_pnl)

        # Compute metrics
        margin, all_trades, equity_points = book.margin, book.trades, book.equity_points
        cfg_elapsed = round(time.time() - cfg_start, 1)
        total_return = (margin / initial_capital - 1) * 100
        years = (end_epoch - start_epoch) / (365.25 * SECONDS_IN_ONE_DAY)
        cagr = ((margin / initial_capital) ** (1 / years) - 1) * 100 if years > 0 else 0

        # Max drawdown from equity curve
        peak = initial_capital
        max_dd = 0
        for _, val in equity_points:
            if val > peak:
                peak = val
            dd = (val - peak) / peak
            if dd < max_dd:
                max_dd = dd

        # Win/loss stats
        pnls = [t["pnl"] for t in all_trades]
        winners = [p for p in pnls if p > 0]
        losers = [p for p in pnls if p <= 0]
        win_rate = len(winners) / len(pnls) * 100 if pnls else 0
        avg_win = sum(winners) / len(winners) if winners else 0
        avg_loss = sum(losers) / len(losers) if losers else 0

        # Sharpe (daily returns)
        daily_returns = []
        for i in range(1, len(equity_points)):
            prev_val = equity_points[i - 1][1]
            cur_val = equity_points[i][1]
            if prev_val > 0:
                daily_returns.append(cur_val / prev_val - 1)
        if daily_returns and len(daily_returns) > 1:
            mean_r = sum(daily_returns) / len(daily_returns)
            var_r = sum((r - mean_r) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
            vol = math.sqrt(var_r) * math.sqrt(252)
            sharpe = (cagr / 100 - INR_RISK_FREE_RATE) / vol if vol > 0 else 0
        else:
            sharpe = 0
            vol = 0

        calmar = cagr / 100 / abs(max_dd) if max_dd != 0 else 0

        result = {
            "params": sim_params,
            "cagr": round(cagr, 2),
            "mdd": round(max_dd * 100, 2),
            "sharpe": round(sharpe, 3),
            "calmar": round(calmar, 3),
            "total_return": round(total_return, 2),
            "trades": len(all_trades),
            "win_rate": round(win_rate, 1),
            "avg_win": round(avg_win, 2),
            "avg_loss": round(avg_loss, 2),
            "final_margin": round(margin, 2),
            "elapsed": cfg_elapsed,
            "equity_points": equity_points,
            "trade_log": all_trades,
        }
        results.append(result)

        print(f"  [{cfg_idx+1}/{len(combos)}] CAGR={cagr:.2f}% MDD={max_dd*100:.2f}% "
              f"Sharpe={sharpe:.3f} Calmar={calmar:.3f} "
              f"Trades={len(all_trades)} WR={win_rate:.0f}% ({cfg_elapsed}s)")

    total_elapsed = round(time.time() - pipeline_start, 1)
    print(f"\n--- Pipeline Complete: {total_elapsed}s ---")

    return {
        "start_date": start_date,
        "end_date": end_date,
        "initial_capital": initial_capital,
        "n_configs": len(combos),
        "results": results,
    }


# ── CLI ──────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import yaml

    if len(sys.argv) < 2:
        print("Usage: python3 intraday_breakout_prod.py config_r0.yaml [--output results.json]")
        sys.exit(1)

    config_path = sys.argv[1]
    with open(config_path) as f:
        raw = yaml.safe_load(f)

    # Flatten config sections into single dict
    config = {}
    for section in ("static", "universe", "daily_signal", "intraday_entry",
                     "intraday_exit", "simulation"):
        if section in raw:
            config.update(raw[section])

    output = run_pipeline(config)

    # Save results
    output_path = None
    if "--output" in sys.argv:
        output_path = sys.argv[sys.argv.index("--output") + 1]
    if output_path:
        # Strip equity_points and trade_log for compact output
        save_data = {
            **{k: v for k, v in output.items() if k != "results"},
            "results": [
                {k: v for k, v in r.items() if k not in ("equity_points", "trade_log")}
                for r in output["results"]
            ],
        }
        with open(output_path, "w") as f:
            json.dump(save_data, f, indent=2)
        print(f"  Saved {output_path}")
