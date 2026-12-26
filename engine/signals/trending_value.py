"""Trending Value signal generator.

Quality-first stock selection with multi-year growth ranking and trailing stop.

Algorithm:
  1. Quality screen: positive earnings, reasonable debt, positive ROE
  2. Growth ranking: sort by trailing N-year revenue + earnings CAGR
  3. Buy top N stocks, hold minimum 1 year
  4. Exit via trailing stop (after min hold) or at rebalance when stock drops out
  5. Rebalance quarterly/yearly - only add new positions, keep existing winners

Based on O'Shaughnessy "What Works on Wall Street" (Trending Value).
"""

import time
from datetime import datetime, timezone

import polars as pl

from engine.config_loader import (
    get_entry_config_iterator,
    get_exit_config_iterator,
)
from engine.errors import reading
from engine.signals.base import (
    exit_fill_param, fill_at_with_close_flag, fill_opens, fundamentals_lag, register_strategy, run_scanner,
)
from engine.signals.factor_composite import (
    Coverage,
    _fmp_symbol_to_instrument,
    _epoch_to_ym,
    EXCHANGE_SUFFIX,
    US_EXCHANGES,
    SECONDS_PER_DAY,
    _empty_orders,
    _build_exchange_filter,
    published_by,
    query_fundamentals,
    with_fundamentals_client,
)
from lib.provenance import warn


# -----------------------------------------------------------------------
# Fundamental data: quality + growth
# -----------------------------------------------------------------------

@with_fundamentals_client
@reading("the fundamentals query")
def fetch_quality_growth_data(exchanges: list[str], client) -> pl.DataFrame:
    """Fetch FMP data for quality screening and growth ranking.

    Returns DataFrame with columns:
        instrument, period_epoch, fiscal_year, net_income, revenue,
        total_debt, total_assets, equity, roe
    """
    exchange_filter, needs_profile = _build_exchange_filter(exchanges)

    profile_join = "JOIN fmp.profile p ON i.symbol = p.symbol" if needs_profile else ""
    if not needs_profile:
        non_us = [e for e in exchanges if e not in US_EXCHANGES]
        suffix_clauses = []
        for e in non_us:
            s = EXCHANGE_SUFFIX.get(e, "")
            if s:
                suffix_clauses.append(f"i.symbol LIKE '%{s}'")
        exchange_filter = f"({' OR '.join(suffix_clauses)})" if suffix_clauses else "1=1"

    sql = f"""
        SELECT
            i.symbol,
            CAST(i.dateEpoch AS BIGINT) as period_epoch,
            CAST(i.fiscalYear AS INTEGER) as fiscal_year,
            i.netIncome as net_income,
            i.revenue,
            b.totalDebt as total_debt,
            b.totalAssets as total_assets,
            b.totalStockholdersEquity as equity
        FROM fmp.income_statement i
        JOIN fmp.balance_sheet b
            ON i.symbol = b.symbol AND i.period = b.period AND i.dateEpoch = b.dateEpoch
        {profile_join}
        WHERE i.period = 'FY'
          AND {exchange_filter}
        ORDER BY i.symbol, i.dateEpoch
    """

    print("  Fetching quality + growth data...")
    df = query_fundamentals(sql, client)

    instruments = [_fmp_symbol_to_instrument(s) for s in df["symbol"].to_list()]
    df = df.with_columns(pl.Series("instrument", instruments, dtype=pl.Utf8))

    for col in ["period_epoch", "net_income", "revenue", "total_debt",
                "total_assets", "equity"]:
        if col in df.columns:
            df = df.with_columns(pl.col(col).cast(pl.Float64).alias(col))
    if "fiscal_year" in df.columns:
        df = df.with_columns(pl.col("fiscal_year").cast(pl.Int64).alias("fiscal_year"))

    print(f"  Quality data: {df.height} rows, {df['instrument'].n_unique()} companies")
    return df


# -----------------------------------------------------------------------
# Quality screen (pass/fail)
# -----------------------------------------------------------------------

def quality_screen(
    df_fund: pl.DataFrame,
    rebalance_epoch: int,
    eligible_instruments: set,
    max_debt_to_assets: float,
    min_roe: float,
    *,
    lag_days: int,
) -> set[str]:
    """Filter for strong fundamentals. Returns set of passing instruments."""
    if df_fund.is_empty():
        return set()

    df = published_by(df_fund, eligible_instruments, rebalance_epoch, lag_days)
    if df.is_empty():
        return set()

    # Most recent FY per instrument
    df = df.sort(["instrument", "period_epoch"]).group_by("instrument", maintain_order=True).last()

    # Apply quality filters
    df = df.filter(
        (pl.col("net_income") > 0)                                          # positive earnings
        & (pl.col("total_assets") > 0)                                      # valid
        & (pl.col("total_debt") / pl.col("total_assets") <= max_debt_to_assets)  # debt check
        & (pl.col("equity") > 0)                                            # positive equity
        & (pl.col("net_income") / pl.col("equity") >= min_roe)              # ROE check
    )

    return set(df["instrument"].to_list())


# -----------------------------------------------------------------------
# Growth ranking (CAGR over N years)
# -----------------------------------------------------------------------

def growth_rank(
    df_fund: pl.DataFrame,
    rebalance_epoch: int,
    qualified_instruments: set,
    lookback_years: int,
    growth_weights: dict,
    *,
    lag_days: int,
) -> list[str]:
    """Rank instruments by trailing revenue + earnings CAGR. Returns sorted list."""
    if df_fund.is_empty() or not qualified_instruments:
        return []

    df = published_by(df_fund, qualified_instruments, rebalance_epoch, lag_days)
    if df.is_empty():
        return []

    w_rev = growth_weights.get("revenue", 0.5)
    w_earn = growth_weights.get("earnings", 0.5)

    scores = {}
    for inst_tuple, group in df.group_by("instrument", maintain_order=True):
        inst = inst_tuple[0]
        g = group.sort("fiscal_year")
        years = g["fiscal_year"].to_list()
        revenues = g["revenue"].to_list()
        earnings = g["net_income"].to_list()

        if len(years) < 2:
            continue

        # Find the most recent year and N years ago
        latest_year = years[-1]
        target_year = latest_year - lookback_years

        # Find data for target year (or closest available)
        old_idx = None
        for j, y in enumerate(years):
            if y is not None and y <= target_year:
                old_idx = j
        if old_idx is None:
            old_idx = 0  # use oldest available

        actual_years = latest_year - years[old_idx]
        if actual_years < 1:
            continue

        # Revenue CAGR
        rev_cagr = 0.0
        rev_old = revenues[old_idx]
        rev_new = revenues[-1]
        if rev_old is not None and rev_new is not None and rev_old > 0 and rev_new > 0:
            rev_cagr = (rev_new / rev_old) ** (1.0 / actual_years) - 1.0

        # Earnings CAGR
        earn_cagr = 0.0
        earn_old = earnings[old_idx]
        earn_new = earnings[-1]
        if (earn_old is not None and earn_new is not None
                and earn_old > 0 and earn_new > 0):
            earn_cagr = (earn_new / earn_old) ** (1.0 / actual_years) - 1.0

        scores[inst] = w_rev * rev_cagr + w_earn * earn_cagr

    # Sort descending by growth score
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    return [inst for inst, _ in ranked]


# -----------------------------------------------------------------------
# Rebalance date computation
# -----------------------------------------------------------------------

def compute_rebalance_epochs(all_dates: list[int], frequency: str) -> list[int]:
    """Compute rebalance dates from sorted trading day epochs."""
    rebalance = []

    if frequency == "quarterly":
        seen = set()
        for epoch in all_dates:
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
            q = (dt.year, (dt.month - 1) // 3)
            if q not in seen:
                seen.add(q)
                rebalance.append(epoch)
    elif frequency == "yearly":
        seen = set()
        for epoch in all_dates:
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
            if dt.year not in seen:
                seen.add(dt.year)
                rebalance.append(epoch)
    elif frequency == "2yearly":
        seen = set()
        for epoch in all_dates:
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
            bucket = dt.year // 2
            if bucket not in seen:
                seen.add(bucket)
                rebalance.append(epoch)
    else:
        # Default: monthly
        seen = set()
        for epoch in all_dates:
            ym = _epoch_to_ym(epoch)
            if ym not in seen:
                seen.add(ym)
                rebalance.append(epoch)

    return rebalance


# -----------------------------------------------------------------------
# Signal generator
# -----------------------------------------------------------------------

class TrendingValueSignalGenerator:
    """Trending Value: quality screen -> growth ranking -> hold with trailing stop."""

    def generate_orders(self, context: dict, df_tick_data: pl.DataFrame) -> pl.DataFrame:
        print("\n--- Trending Value Signal Generation ---")
        t0 = time.time()

        start_epoch = context.get("start_epoch", context["static_config"]["start_epoch"])
        end_epoch = context.get("end_epoch", context["static_config"]["end_epoch"])
        lag_days = fundamentals_lag(context)

        # Phase 1: Scanner (liquidity filter)
        _, df_trimmed = run_scanner(context, df_tick_data)
        uid_to_signals = dict(zip(df_trimmed["uid"].to_list(), df_trimmed["scanner_config_ids"].to_list()))

        # Phase 2: Fetch fundamental data
        t1 = time.time()
        exchanges = list({inst.split(":")[0] for inst in df_trimmed["instrument"].unique().to_list()})
        df_fund = fetch_quality_growth_data(exchanges)
        print(f"  Fundamentals: {round(time.time() - t1, 2)}s")

        # Phase 3: Build per-instrument daily price series
        inst_daily = {}
        for inst_tuple, group in df_tick_data.group_by("instrument", maintain_order=True):
            inst_name = inst_tuple[0]
            g = group.sort("date_epoch")
            inst_daily[inst_name] = {
                "epochs": g["date_epoch"].to_list(),
                "opens": g["open"].to_list(),
                "closes": g["close"].to_list(),
            }

        # Build next_trading_day map
        all_dates = sorted(df_trimmed["date_epoch"].unique().to_list())
        next_trading_day = {}
        for idx, d in enumerate(all_dates):
            if idx + 1 < len(all_dates):
                next_trading_day[d] = all_dates[idx + 1]

        # Phase 4: Generate orders per config
        t2 = time.time()
        all_order_rows = []
        coverage = Coverage()

        for entry_config in get_entry_config_iterator(context):
            max_dta = entry_config["max_debt_to_assets"]
            min_roe = entry_config["min_roe"]
            lookback_yrs = entry_config["growth_lookback_years"]
            g_weights = entry_config["growth_weights"]
            top_n = entry_config["top_n_stocks"]
            reb_freq = entry_config["rebalance_frequency"]

            rebalance_epochs = compute_rebalance_epochs(all_dates, reb_freq)
            print(f"  Rebalance dates ({reb_freq}): {len(rebalance_epochs)}")

            if len(rebalance_epochs) < 2:
                continue

            # Pre-compute: eligible instruments per rebalance date
            reb_eligible = {}
            for reb in rebalance_epochs:
                eligible = set()
                for inst in df_trimmed.filter(
                    pl.col("date_epoch") == reb
                )["instrument"].unique().to_list():
                    if uid_to_signals.get(f"{inst}:{reb}") is not None:
                        eligible.add(inst)
                reb_eligible[reb] = eligible

            for exit_config in get_exit_config_iterator(context):
                min_hold_days = exit_config["min_hold_days"]
                trailing_stop_pct = exit_config["trailing_stop_pct"] / 100.0

                # Position tracking across rebalance periods
                held = {}  # {instrument: {entry_epoch, entry_price, highest_close}}
                orders_this_config = []

                for ri, reb_epoch in enumerate(rebalance_epochs):
                    eligible = reb_eligible.get(reb_epoch, set())
                    if len(eligible) < 3:
                        continue

                    entry_date = next_trading_day.get(reb_epoch)
                    if entry_date is None:
                        continue

                    # --- Quality screen ---
                    coverage.add(df_fund, eligible, reb_epoch, lag_days)
                    qualified = quality_screen(
                        df_fund, reb_epoch, eligible, max_dta, min_roe, lag_days=lag_days
                    )

                    # --- Growth ranking ---
                    ranked = growth_rank(
                        df_fund, reb_epoch, qualified, lookback_yrs, g_weights, lag_days=lag_days
                    )
                    top_n_set = set(ranked[:top_n])

                    # --- Check trailing stop between prev rebalance and now ---
                    prev_reb = rebalance_epochs[ri - 1] if ri > 0 else start_epoch
                    stopped_out = []

                    for inst, pos in list(held.items()):
                        daily = inst_daily.get(inst)
                        if not daily:
                            continue

                        for j, ep in enumerate(daily["epochs"]):
                            if ep <= prev_reb or ep > reb_epoch:
                                continue
                            c = daily["closes"][j]
                            if c is None:
                                continue

                            # Track peak
                            if c > pos["highest_close"]:
                                pos["highest_close"] = c

                            # Trailing stop: only after min hold
                            hold_days = (ep - pos["entry_epoch"]) / SECONDS_PER_DAY
                            if hold_days >= min_hold_days:
                                stop = pos["highest_close"] * (1 - trailing_stop_pct)
                                if c <= stop:
                                    stopped_out.append((inst, *fill_at_with_close_flag(
                                        daily["epochs"], daily["closes"], fill_opens(exit_config, daily["opens"]), j,
                                        keep_close_on=reb_epoch)))
                                    break

                    for inst, exit_ep, exit_px, exit_at_close in stopped_out:
                        pos = held.pop(inst)
                        scanner_ids = uid_to_signals.get(f"{inst}:{pos['reb_epoch']}") or "0"
                        orders_this_config.append({
                            "instrument": inst,
                            "entry_epoch": pos["entry_epoch"],
                            "exit_epoch": exit_ep,
                            "entry_price": pos["entry_price"],
                            "exit_price": exit_px,
                            "entry_volume": 0.0,
                            "exit_volume": 0.0,
                            "scanner_config_ids": scanner_ids,
                            "entry_config_ids": str(entry_config["id"]),
                            "exit_config_ids": str(exit_config["id"]),
                            "exit_at_close": exit_at_close,
                        })

                    # --- Rebalance exit: stocks out of top-N and past min hold ---
                    rebalance_exits = []
                    for inst, pos in list(held.items()):
                        if inst in top_n_set:
                            continue  # still in top-N, keep
                        hold_days = (reb_epoch - pos["entry_epoch"]) / SECONDS_PER_DAY
                        if hold_days >= min_hold_days:
                            rebalance_exits.append(inst)

                    for inst in rebalance_exits:
                        pos = held.pop(inst)
                        # Exit at close on rebalance day
                        exit_px = _get_close(inst_daily, inst, reb_epoch)
                        if exit_px is None:
                            warn("position_dropped")
                            continue
                        scanner_ids = uid_to_signals.get(f"{inst}:{pos['reb_epoch']}") or "0"
                        orders_this_config.append({
                            "instrument": inst,
                            "entry_epoch": pos["entry_epoch"],
                            "exit_epoch": reb_epoch,
                            "entry_price": pos["entry_price"],
                            "exit_price": exit_px,
                            "entry_volume": 0.0,
                            "exit_volume": 0.0,
                            "scanner_config_ids": scanner_ids,
                            "entry_config_ids": str(entry_config["id"]),
                            "exit_config_ids": str(exit_config["id"]),
                            "exit_at_close": True,
                        })

                    # --- Entry: new positions only ---
                    for inst in ranked[:top_n]:
                        if inst in held:
                            continue  # already holding
                        if len(held) >= top_n:
                            break  # portfolio full

                        entry_px = _get_open(inst_daily, inst, entry_date)
                        if entry_px is None or entry_px <= 0:
                            entry_px = _get_close(inst_daily, inst, entry_date)
                        if entry_px is None or entry_px <= 0:
                            continue

                        held[inst] = {
                            "entry_epoch": entry_date,
                            "entry_price": entry_px,
                            "highest_close": entry_px,
                            "reb_epoch": reb_epoch,
                        }

                # --- Final: close remaining positions via trailing stop walk to end ---
                for inst, pos in list(held.items()):
                    daily = inst_daily.get(inst)
                    if not daily:
                        continue

                    last_reb = rebalance_epochs[-1] if rebalance_epochs else start_epoch
                    exit_ep = None
                    exit_px = None
                    exit_at_close = True

                    for j, ep in enumerate(daily["epochs"]):
                        if ep <= last_reb:
                            continue
                        if ep > end_epoch:
                            break
                        c = daily["closes"][j]
                        if c is None:
                            continue

                        if c > pos["highest_close"]:
                            pos["highest_close"] = c

                        hold_days = (ep - pos["entry_epoch"]) / SECONDS_PER_DAY
                        if hold_days >= min_hold_days:
                            stop = pos["highest_close"] * (1 - trailing_stop_pct)
                            if c <= stop:
                                exit_ep, exit_px, exit_at_close = fill_at_with_close_flag(
                                    daily["epochs"], daily["closes"],
                                    fill_opens(exit_config, daily["opens"]), j)
                                break

                        exit_ep = ep
                        exit_px = c  # update to latest
                        exit_at_close = True

                    if exit_ep is None or exit_px is None:
                        # Use last available price
                        for j in range(len(daily["epochs"]) - 1, -1, -1):
                            if daily["closes"][j] is not None:
                                exit_ep = daily["epochs"][j]
                                exit_px = daily["closes"][j]
                                exit_at_close = True
                                break

                    if exit_ep and exit_px:
                        scanner_ids = uid_to_signals.get(f"{inst}:{pos['reb_epoch']}") or "0"
                        orders_this_config.append({
                            "instrument": inst,
                            "entry_epoch": pos["entry_epoch"],
                            "exit_epoch": exit_ep,
                            "entry_price": pos["entry_price"],
                            "exit_price": exit_px,
                            "entry_volume": 0.0,
                            "exit_volume": 0.0,
                            "scanner_config_ids": scanner_ids,
                            "entry_config_ids": str(entry_config["id"]),
                            "exit_config_ids": str(exit_config["id"]),
                            "exit_at_close": exit_at_close,
                        })

                all_order_rows.extend(orders_this_config)
                n_orders = len(orders_this_config)
                print(f"    Config {entry_config['id']}_{exit_config['id']}: {n_orders} orders")

        coverage.warn()
        elapsed = round(time.time() - t2, 2)

        if not all_order_rows:
            print(f"  Signal gen: {elapsed}s, 0 orders")
            return _empty_orders()

        df_orders = pl.DataFrame(all_order_rows)
        df_orders = df_orders.select([
            "instrument", "entry_epoch", "exit_epoch",
            "entry_price", "exit_price", "entry_volume", "exit_volume",
            "scanner_config_ids", "entry_config_ids", "exit_config_ids",
            "exit_at_close",
        ]).sort(["instrument", "entry_epoch", "exit_epoch"])

        print(f"  Signal gen: {elapsed}s, {df_orders.height} orders total")
        print(f"  Total: {round(time.time() - t0, 2)}s")
        return df_orders

    @staticmethod
    def build_entry_config(entry_cfg: dict) -> dict:
        return {
            "max_debt_to_assets": entry_cfg.get("max_debt_to_assets", [0.6]),
            "min_roe": entry_cfg.get("min_roe", [0.0]),
            "growth_lookback_years": entry_cfg.get("growth_lookback_years", [3]),
            "growth_weights": entry_cfg.get("growth_weights", [
                {"revenue": 0.5, "earnings": 0.5}
            ]),
            "top_n_stocks": entry_cfg.get("top_n_stocks", [20]),
            "rebalance_frequency": entry_cfg.get("rebalance_frequency", ["quarterly"]),
        }

    @staticmethod
    def build_exit_config(exit_cfg: dict) -> dict:
        return {
            "min_hold_days": exit_cfg.get("min_hold_days", [365]),
            "trailing_stop_pct": exit_cfg.get("trailing_stop_pct", [20]),
            **exit_fill_param(exit_cfg),
        }


def _get_open(inst_daily: dict, inst: str, epoch: int) -> float | None:
    """Look up open price for an instrument at a specific epoch."""
    daily = inst_daily.get(inst)
    if not daily or "opens" not in daily:
        return None
    try:
        idx = daily["epochs"].index(epoch)
        return daily["opens"][idx]
    except ValueError:
        return None


def _get_close(inst_daily: dict, inst: str, epoch: int) -> float | None:
    """Look up close price for an instrument at a specific epoch."""
    daily = inst_daily.get(inst)
    if not daily:
        return None
    try:
        idx = daily["epochs"].index(epoch)
        return daily["closes"][idx]
    except ValueError:
        # Find closest earlier date
        for j in range(len(daily["epochs"]) - 1, -1, -1):
            if daily["epochs"][j] <= epoch and daily["closes"][j] is not None:
                return daily["closes"][j]
        return None


register_strategy("trending_value", TrendingValueSignalGenerator)
