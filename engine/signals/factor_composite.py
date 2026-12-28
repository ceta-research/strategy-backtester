"""Factor Composite signal generator with monthly rebalancing.

Multi-factor stock selection combining:
- Factor 1: Price Momentum (12-1 month return, skip recent month)
- Factor 2: Gross Profitability (GP / Total Assets)
- Factor 3: Value Composite (EBITDA/EV + inverse P/B)

Portfolio construction:
- Monthly rebalance on first trading day of each month
- Cross-sectional z-score each factor, weighted combine
- Hold top N stocks by composite score
- Regime filter: equal-weight market > 200-SMA to enter new positions
- Volatility scaling: target annualized vol

Based on:
- Novy-Marx "The Other Side of Value" (gross profitability)
- Asness et al. "Value and Momentum Everywhere"
- Barroso & Santa-Clara "Momentum Has Its Moments" (vol scaling)
"""

import time
from functools import cache, partial
from datetime import datetime, timezone

import polars as pl

from engine.config_loader import (
    get_entry_config_iterator,
    get_exit_config_iterator,
)
from engine.data_provider import _frame
from engine.errors import DataFetchError, reading
from engine.signals.base import (
    generate_by_scanner,
    OrderBuffer, epoch_index, finalize_orders, instrument_bars,
    exit_fill_param, fill_opens, fundamentals_lag, hold_to_rebalance, rank_by_score, register_strategy, scanned_bars,
)
from lib.cr_client import CetaResearch
from lib.provenance import warn

SECONDS_PER_DAY = 86400

# FMP symbol suffix per exchange (mirrors CRDataProvider)
EXCHANGE_SUFFIX = {
    "NSE": ".NS", "BSE": ".BO", "LSE": ".L", "JPX": ".T", "HKSE": ".HK",
    "XETRA": ".DE", "KSC": ".KS", "TSX": ".TO", "SHH": ".SS",
    "SHZ": ".SZ", "TAI": ".TW", "ASX": ".AX", "SAO": ".SA",
    "SES": ".SI", "JNB": ".JO",
}
US_EXCHANGES = {"NASDAQ", "NYSE", "AMEX", "US"}


def _fmp_symbol_to_instrument(fmp_symbol: str) -> str:
    """Convert FMP symbol (e.g. 'RELIANCE.NS') to instrument ('NSE:RELIANCE')."""
    for exchange, suffix in EXCHANGE_SUFFIX.items():
        if suffix and fmp_symbol.endswith(suffix):
            bare = fmp_symbol[: -len(suffix)]
            return f"{exchange}:{bare}"
    return f"US:{fmp_symbol}"


def _epoch_to_ym(epoch: int) -> str:
    """Epoch -> 'YYYY-MM' string for grouping by month."""
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return f"{dt.year}-{dt.month:02d}"


# -----------------------------------------------------------------------
# Fundamental data fetching
# -----------------------------------------------------------------------

def _build_exchange_filter(exchanges: list[str]) -> tuple[str, bool]:
    """Build SQL WHERE clause for exchange filtering.

    Returns (where_clause, needs_profile_join).
    """
    us_exchanges = [e for e in exchanges if e in US_EXCHANGES]
    non_us = [e for e in exchanges if e not in US_EXCHANGES]

    clauses = []
    needs_profile = bool(us_exchanges)

    if us_exchanges:
        actual = set()
        for e in us_exchanges:
            if e == "US":
                actual.update(["NASDAQ", "NYSE", "AMEX"])
            else:
                actual.add(e)
        ex_list = ", ".join(f"'{e}'" for e in sorted(actual))
        clauses.append(f"p.exchange IN ({ex_list})")

    if non_us:
        suffix_clauses = []
        for e in non_us:
            s = EXCHANGE_SUFFIX.get(e, "")
            if s:
                suffix_clauses.append(f"i.symbol LIKE '%{s}'")
        if suffix_clauses:
            clauses.append(f"({' OR '.join(suffix_clauses)})")

    return " AND ".join(clauses) if clauses else "1=1", needs_profile


def published_by(df_fund: pl.DataFrame, instruments, rebalance_epoch: int, lag_days) -> pl.DataFrame:
    """The instruments' rows whose fiscal period ended at least lag_days before rebalance_epoch."""
    cutoff = rebalance_epoch - lag_days * SECONDS_PER_DAY
    return df_fund.filter(pl.col("instrument").is_in(list(instruments)) & (pl.col("period_epoch") <= cutoff))


class Coverage:
    """Did any screen have a published period for any instrument it could pick?"""

    def __init__(self):
        self.screened = False
        self.covered = False

    def add(self, df_fund, instruments, epoch, lag_days):
        if instruments and not self.covered:
            self.screened = True
            self.covered = not published_by(df_fund, instruments, epoch, lag_days).is_empty()

    def warn(self):
        if self.screened and not self.covered:
            warn("fundamentals_uncovered")


def query_fundamentals(sql: str) -> pl.DataFrame:
    """Run a fundamentals query. No rows is a DataFetchError: a screen can't tell that from a bad read."""
    data = CetaResearch().query(
        sql, timeout=600, limit=5000000, format="parquet",
        verbose=True, memory_mb=16384, threads=6,
    )
    df = _frame(data)
    if df.is_empty():
        raise DataFetchError("the fundamentals query returned no rows")
    return df


@reading("the fundamentals query")
def fetch_fundamentals(exchanges: list[str]) -> pl.DataFrame:
    """Fetch FMP fundamental data for factor scoring.

    Returns DataFrame with columns:
        instrument, period_epoch, gross_profit, ebitda, total_assets,
        enterprise_value, book_value_per_share
    """
    exchange_filter, needs_profile = _build_exchange_filter(exchanges)

    profile_join = "LEFT JOIN fmp.profile p ON i.symbol = p.symbol" if needs_profile else ""
    if not needs_profile:
        exchange_filter = exchange_filter.replace("p.exchange", "1=1 -- no profile")
        # For non-US, filter is on i.symbol suffix directly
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
            i.grossProfit as gross_profit,
            i.ebitda,
            b.totalAssets as total_assets,
            k.enterpriseValue as enterprise_value,
            k.earningsYield as earnings_yield,
            f.priceToBookRatio as price_to_book
        FROM fmp.income_statement i
        JOIN fmp.balance_sheet b
            ON i.symbol = b.symbol AND i.period = b.period AND i.dateEpoch = b.dateEpoch
        LEFT JOIN fmp.key_metrics k
            ON i.symbol = k.symbol AND i.period = k.period AND i.dateEpoch = k.dateEpoch
        LEFT JOIN fmp.financial_ratios f
            ON i.symbol = f.symbol AND i.period = f.period AND i.dateEpoch = f.dateEpoch
        {profile_join}
        WHERE i.period = 'FY'
          AND i.grossProfit IS NOT NULL
          AND b.totalAssets > 0
          AND {exchange_filter}
        ORDER BY i.symbol, i.dateEpoch
    """

    print("  Fetching fundamental data...")
    df = query_fundamentals(sql)

    # Map FMP symbols to instrument format
    instruments = [_fmp_symbol_to_instrument(s) for s in df["symbol"].to_list()]
    df = df.with_columns(pl.Series("instrument", instruments, dtype=pl.Utf8))

    # Cast numeric columns
    for col in ["period_epoch", "gross_profit", "ebitda", "total_assets",
                "enterprise_value", "earnings_yield", "price_to_book"]:
        if col in df.columns:
            df = df.with_columns(pl.col(col).cast(pl.Float64).alias(col))

    print(f"  Fundamentals: {df.height} rows, {df['instrument'].n_unique()} companies")
    return df


# -----------------------------------------------------------------------
# Factor computation
# -----------------------------------------------------------------------

def compute_momentum_scores(
    df_tick: pl.DataFrame,
    rebalance_epoch: int,
    lookback_days: int,
    skip_days: int,
    eligible_instruments: set,
) -> dict[str, float]:
    """Compute 12-1 month price momentum for each instrument.

    Returns {instrument: momentum_return}.
    """
    # Window: [rebalance - lookback, rebalance - skip]
    end_epoch = rebalance_epoch - skip_days * SECONDS_PER_DAY
    start_epoch = rebalance_epoch - lookback_days * SECONDS_PER_DAY

    # Get close prices at window boundaries per instrument
    df = df_tick.filter(
        pl.col("instrument").is_in(list(eligible_instruments))
    )

    # Find closest trading day to start_epoch and end_epoch per instrument
    df_start = (
        df.filter(pl.col("date_epoch") <= start_epoch)
        .sort(["instrument", "date_epoch"])
        .group_by("instrument", maintain_order=True)
        .last()
        .select(["instrument", pl.col("close").alias("close_start")])
    )

    df_end = (
        df.filter(pl.col("date_epoch") <= end_epoch)
        .sort(["instrument", "date_epoch"])
        .group_by("instrument", maintain_order=True)
        .last()
        .select(["instrument", pl.col("close").alias("close_end")])
    )

    df_mom = df_start.join(df_end, on="instrument", how="inner")
    df_mom = df_mom.filter(
        (pl.col("close_start") > 0) & (pl.col("close_end") > 0)
    ).with_columns(
        ((pl.col("close_end") / pl.col("close_start")) - 1.0).alias("momentum")
    )

    return dict(zip(
        df_mom["instrument"].to_list(),
        df_mom["momentum"].to_list(),
    ))


def compute_fundamental_scores(
    df_fund: pl.DataFrame,
    rebalance_epoch: int,
    eligible_instruments: set,
    *,
    lag_days: int,
) -> dict[str, dict]:
    """Get GP/TA and EBITDA/EV for each instrument at point-in-time.

    Returns {instrument: {"gp_ta": float, "ebitda_ev": float, "inv_pb": float}}.
    """
    if df_fund.is_empty():
        return {}

    df = published_by(df_fund, eligible_instruments, rebalance_epoch, lag_days)

    if df.is_empty():
        return {}

    # Most recent filing per instrument
    df = (
        df.sort(["instrument", "period_epoch"])
        .group_by("instrument", maintain_order=True)
        .last()
    )

    scores = {}
    for row in df.to_dicts():
        inst = row["instrument"]
        ta = row.get("total_assets") or 0
        gp = row.get("gross_profit") or 0
        ptb = row.get("price_to_book") or 0

        ebitda = row.get("ebitda") or 0
        ev = row.get("enterprise_value") or 0

        s = {}
        s["gp_ta"] = gp / ta if ta > 0 else None
        s["ebitda_ev"] = ebitda / ev if ev > 0 and ebitda != 0 else None
        s["inv_pb"] = 1.0 / ptb if ptb > 0 else None  # inverse P/B = cheapness
        scores[inst] = s

    return scores


def zscore(values: dict[str, float]) -> dict[str, float]:
    """Cross-sectional z-score a dict of {key: value}. Skips None."""
    valid = {k: v for k, v in values.items() if v is not None}
    if len(valid) < 3:
        return {k: 0.0 for k in values}
    vals = list(valid.values())
    mean = sum(vals) / len(vals)
    std = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5
    if std < 1e-10:
        return {k: 0.0 for k in values}
    return {k: (v - mean) / std if v is not None else 0.0 for k, v in values.items()}


def compute_composite_scores(
    mom_scores: dict[str, float],
    fund_scores: dict[str, dict],
    weights: dict,
) -> dict[str, float]:
    """Combine factor z-scores into composite."""
    w_mom = weights.get("momentum", 0.4)
    w_gp = weights.get("gross_profitability", 0.3)
    w_val = weights.get("value", 0.3)

    # Sum every factor in the same order even when the momentum join returns rows out of order.
    mom_scores = dict(sorted(mom_scores.items()))

    # Extract per-factor dicts
    gp_raw = {}
    ebitda_ev_raw = {}
    inv_pb_raw = {}
    for inst in mom_scores:
        fs = fund_scores.get(inst, {})
        gp_raw[inst] = fs.get("gp_ta")
        ebitda_ev_raw[inst] = fs.get("ebitda_ev")
        inv_pb_raw[inst] = fs.get("inv_pb")

    # Z-score each factor independently (including value sub-factors)
    z_mom = zscore(mom_scores)
    z_gp = zscore(gp_raw)
    z_ebitda_ev = zscore(ebitda_ev_raw)
    z_inv_pb = zscore(inv_pb_raw)

    # Value composite = average of z-scored sub-factors (not raw values)
    z_val = {}
    for inst in mom_scores:
        ev_z = z_ebitda_ev.get(inst, 0.0) if ebitda_ev_raw.get(inst) is not None else None
        pb_z = z_inv_pb.get(inst, 0.0) if inv_pb_raw.get(inst) is not None else None
        if ev_z is not None and pb_z is not None:
            z_val[inst] = (ev_z + pb_z) / 2.0
        elif ev_z is not None:
            z_val[inst] = ev_z
        elif pb_z is not None:
            z_val[inst] = pb_z
        else:
            z_val[inst] = None

    # Weighted composite (use None to distinguish missing from zero)
    composite = {}
    for inst in mom_scores:
        score = w_mom * z_mom.get(inst, 0.0)
        if gp_raw.get(inst) is not None:
            score += w_gp * z_gp.get(inst, 0.0)
        else:
            # No GP data: upweight momentum
            score += w_gp * z_mom.get(inst, 0.0)
        if z_val.get(inst) is not None:
            score += w_val * z_val[inst]
        else:
            score += w_val * z_mom.get(inst, 0.0)
        composite[inst] = score

    return composite


# -----------------------------------------------------------------------
# Signal generator
# -----------------------------------------------------------------------

def generate_rebalance_orders(context, bars, fetch, generate):
    """Share each exchange's fundamentals query and coverage report across the sweep."""
    coverage = Coverage()
    run = partial(generate, fundamentals=cache(fetch), coverage=coverage)
    orders = generate_by_scanner(context, bars, run)
    coverage.warn()
    return orders


def rebalance_scanner_ids(scanned, epochs):
    """Only keep scanner tags for dates that can start a position."""
    by_epoch = {epoch: {} for epoch in epochs}
    passed = scanned.select("date_epoch", "instrument", "scanner_config_ids").filter(
        pl.col("date_epoch").is_in(epochs) & pl.col("scanner_config_ids").is_not_null()
    )
    for epoch, inst, ids in passed.iter_rows():
        by_epoch[epoch][inst] = ids
    return by_epoch


def _ranked_entry(inst, inst_daily, entry_date):
    """Keep a missing entry's rank until each exit has sized its portfolio."""
    daily = inst_daily.get(inst)
    if daily is None:
        return None
    try:
        index = epoch_index(daily["epochs"], entry_date)
    except ValueError:
        return None

    price = daily["opens"][index]
    if price is None or price <= 0:
        price = daily["closes"][index]
    if price is None or price <= 0:
        return None
    return inst, index, price


def _market_index(scanned):
    """Compound the equal-weight return of scanner-passed stocks at each close."""
    returns = (
        scanned.filter(pl.col("scanner_config_ids").is_not_null())
        .sort(["instrument", "date_epoch"])
        .with_columns((pl.col("close") / pl.col("close").shift(1).over("instrument") - 1.0).alias("daily_ret"))
        .drop_nulls("daily_ret")
        .group_by("date_epoch", maintain_order=True)
        .agg(pl.col("daily_ret").mean().alias("mkt_ret"))
        .sort("date_epoch")
    )
    index = {}
    level = 100.0
    for epoch, change in returns.iter_rows():
        level *= 1 + change
        index[epoch] = level
    return index


class FactorCompositeSignalGenerator:
    """Multi-factor composite with monthly rebalancing."""

    def generate_orders(self, context: dict, df_tick_data: pl.DataFrame) -> pl.DataFrame:
        return generate_rebalance_orders(context, df_tick_data, fetch_fundamentals, self._generate_orders)

    def _generate_orders(self, context, df_tick_data, fundamentals, coverage):
        print("\n--- Factor Composite Signal Generation ---")
        t0 = time.time()

        start_epoch = context.get("start_epoch", context["static_config"]["start_epoch"])
        end_epoch = context.get("end_epoch", context["static_config"]["end_epoch"])

        # Warm up the market index with the same scanner rules, without moving any rebalance.
        periods = {p for p in context["entry_config_input"]["regime_filter_sma"] if p > 0}
        scan_start = df_tick_data["date_epoch"].min() if periods else start_epoch
        scanned = scanned_bars({**context, "start_epoch": scan_start}, df_tick_data)
        df_trimmed = scanned.filter(pl.col("date_epoch") >= start_epoch) if periods else scanned

        # Phase 2: Identify rebalance dates (first trading day of each month)
        # Use two dates per month: exit_date (1st trading day) and entry_date (2nd trading day)
        # This ensures old positions exit BEFORE new ones enter (simulator processes chronologically)
        all_dates = sorted(df_trimmed["date_epoch"].unique().to_list())
        rebalance_epochs = []
        seen_months = set()
        for epoch in all_dates:
            ym = _epoch_to_ym(epoch)
            if ym not in seen_months:
                seen_months.add(ym)
                rebalance_epochs.append(epoch)

        # Map each rebalance date to the next trading day (for staggered entry)
        next_trading_day = {}
        for i, d in enumerate(all_dates):
            if i + 1 < len(all_dates):
                next_trading_day[d] = all_dates[i + 1]

        print(f"  Rebalance dates: {len(rebalance_epochs)} months")
        if len(rebalance_epochs) < 2:
            print("  Not enough rebalance dates. Aborting.")
            return _empty_orders()

        # Phase 3: Fetch fundamental data
        t1 = time.time()
        exchanges = list({inst.split(":")[0] for inst in df_trimmed["instrument"].unique().to_list()})
        df_fund = fundamentals(tuple(sorted(exchanges)))
        fund_elapsed = round(time.time() - t1, 2)
        print(f"  Fundamentals: {fund_elapsed}s")

        # Keep volatility sizing on its original simulation-only history, even in a mixed sweep.
        mkt_lookup = _market_index(df_trimmed)
        mkt_epochs = list(mkt_lookup)
        regime_days = {}
        if periods:
            index = _market_index(scanned)
            market = pl.DataFrame({"date_epoch": list(index), "level": list(index.values())},
                                  schema={"date_epoch": pl.Int64, "level": pl.Float64})
            for period in periods:
                above = pl.col("level") >= pl.col("level").rolling_mean(period)
                regime_days[period] = set(market.filter(above)["date_epoch"])

        # Phase 5: Generate orders per entry x exit config
        t2 = time.time()
        all_order_rows = OrderBuffer()
        lag_days = fundamentals_lag(context)

        # Precompute per-instrument daily price series for stop-loss walk
        inst_daily = instrument_bars(df_tick_data)

        scanner_ids_by_epoch = rebalance_scanner_ids(df_trimmed, rebalance_epochs)

        first_epoch = df_tick_data["date_epoch"].min()
        max_vol_scale = context.get("max_vol_scale", 1.5)

        for entry_config in get_entry_config_iterator(context):
            lookback_days = entry_config["momentum_lookback_days"]
            skip_days = entry_config["momentum_skip_days"]
            weights = entry_config["factor_weights"]
            sma_period = entry_config["regime_filter_sma"]
            top_n = entry_config["top_n_stocks"]

            # Keep the original month index for volatility scaling even when a screen skips a month.
            entries_by_month = {}
            for i, reb_epoch in enumerate(rebalance_epochs[:-1]):
                entry_date = next_trading_day.get(reb_epoch)
                if entry_date is None or reb_epoch - lookback_days * SECONDS_PER_DAY < first_epoch:
                    continue

                if sma_period > 0 and reb_epoch not in regime_days[sma_period]:
                    continue

                scanner_ids = scanner_ids_by_epoch[reb_epoch]
                eligible = set(scanner_ids)
                if len(eligible) < 5:
                    continue

                # Compute momentum scores
                mom = compute_momentum_scores(
                    df_tick_data, reb_epoch, lookback_days, skip_days, eligible
                )
                if len(mom) < 5:
                    continue

                # Compute fundamental scores
                coverage.add(df_fund, mom, reb_epoch, lag_days)
                fund = compute_fundamental_scores(df_fund, reb_epoch, eligible, lag_days=lag_days)

                # Combine into composite
                composite = compute_composite_scores(mom, fund, weights)

                # Select top N
                ranked = rank_by_score(composite)
                entries_by_month[i] = [
                    _ranked_entry(inst, inst_daily, entry_date) for inst in ranked[:top_n]
                ]

            # Reuse the monthly rankings across exit configs.
            for exit_config in get_exit_config_iterator(context):
                vol_target = exit_config["vol_target_annual"]
                vol_lookback = exit_config["vol_lookback_days"]
                stop_loss_pct = exit_config.get("stop_loss_pct", 0.15)

                for i, entries in entries_by_month.items():
                    reb_epoch = rebalance_epochs[i]
                    entry_date = next_trading_day[reb_epoch]
                    exit_date = rebalance_epochs[i + 1]

                    # Volatility scaling (optional): compute trailing portfolio vol
                    vol_scale = 1.0
                    if vol_target > 0 and i > 3:
                        # Use trailing daily returns of equal-weight market
                        vol_epochs = [e for e in mkt_epochs if e <= reb_epoch][-vol_lookback:]
                        if len(vol_epochs) >= 20:
                            vol_rets = [mkt_lookup.get(vol_epochs[j], 0) / max(mkt_lookup.get(vol_epochs[j - 1], 1), 0.01) - 1
                                        for j in range(1, len(vol_epochs))]
                            if vol_rets:
                                daily_vol = (sum(r ** 2 for r in vol_rets) / len(vol_rets)) ** 0.5
                                annual_vol = daily_vol * (252 ** 0.5)
                                if annual_vol > 0:
                                    vol_scale = min(vol_target / annual_vol, max_vol_scale)

                    n_positions = max(1, int(len(entries) * vol_scale))
                    for entry in entries[:n_positions]:
                        if entry is None:
                            continue
                        inst, entry_idx, entry_price = entry
                        daily = inst_daily[inst]

                        # The stop is checked from the entry bar's close on.
                        actual_exit_epoch, actual_exit_price, exit_at_close = hold_to_rebalance(
                            daily["epochs"], daily["closes"], fill_opens(exit_config, daily["opens"]),
                            entry_idx, exit_date, entry_price, stop_loss_pct, return_at_close=True)
                        if actual_exit_price is None:
                            continue

                        all_order_rows.append({
                            "instrument": inst,
                            "entry_epoch": entry_date,
                            "exit_epoch": actual_exit_epoch,
                            "entry_price": float(entry_price),
                            "exit_price": float(actual_exit_price),
                            "entry_volume": 0.0,
                            "exit_volume": 0.0,
                            "scanner_config_ids": scanner_ids_by_epoch[reb_epoch][inst] or "0",
                            "entry_config_ids": str(entry_config["id"]),
                            "exit_config_ids": str(exit_config["id"]),
                            "exit_at_close": exit_at_close,
                        })

        elapsed = round(time.time() - t2, 2)

        if not all_order_rows:
            print(f"  Signal gen: {elapsed}s, 0 orders")
            return _empty_orders()

        df_orders = finalize_orders(all_order_rows, elapsed)
        total = round(time.time() - t0, 2)
        print(f"  Total signal gen: {total}s")
        return df_orders

    @staticmethod
    def build_entry_config(entry_cfg: dict) -> dict:
        return {
            "momentum_lookback_days": entry_cfg.get("momentum_lookback_days", [252]),
            "momentum_skip_days": entry_cfg.get("momentum_skip_days", [21]),
            "factor_weights": entry_cfg.get("factor_weights", [
                {"momentum": 0.4, "gross_profitability": 0.3, "value": 0.3}
            ]),
            "regime_filter_sma": entry_cfg.get("regime_filter_sma", [200]),
            "top_n_stocks": entry_cfg.get("top_n_stocks", [30]),
        }

    @staticmethod
    def build_exit_config(exit_cfg: dict) -> dict:
        return {
            "vol_target_annual": exit_cfg.get("vol_target_annual", [0.15]),
            "vol_lookback_days": exit_cfg.get("vol_lookback_days", [126]),
            "stop_loss_pct": exit_cfg.get("stop_loss_pct", [0.15]),
            **exit_fill_param(exit_cfg),
        }


def _empty_orders() -> pl.DataFrame:
    column_order = [
        "instrument", "entry_epoch", "exit_epoch",
        "entry_price", "exit_price", "entry_volume", "exit_volume",
        "scanner_config_ids", "entry_config_ids", "exit_config_ids",
        "exit_at_close",
    ]
    return pl.DataFrame(schema={
        c: (pl.Boolean if c == "exit_at_close"
            else pl.Utf8 if c in ("instrument", "scanner_config_ids", "entry_config_ids", "exit_config_ids")
            else pl.Float64)
        for c in column_order
    })


register_strategy("factor_composite", FactorCompositeSignalGenerator)
