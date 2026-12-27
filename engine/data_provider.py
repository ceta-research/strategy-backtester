"""Data providers: fetch OHLCV data from the CR API.

CRDataProvider fetches from Ceta Research API.
BhavcopyDataProvider reads nse.nse_bhavcopy_historical (UNADJUSTED prices,
  survivorship-bias-free, 5072 symbols).
NseChartingDataProvider reads nse.nse_charting_day (~2447 symbols; matches the
  standalone champion strategies).

Corporate-action handling (audit P4.3, 2026-04-21):
  - CRDataProvider SELECTs `close` from `fmp.stock_eod`.
    FMP's `close` is SPLIT-ADJUSTED but NOT dividend-adjusted. The separate
    `adjClose` column (split + dividend adjusted) is NOT fetched. The
    simulator, scanner, and ranking all consume `close` — so long-hold
    strategies understate total return by roughly the dividend yield over
    the holding period (typically 1-3%/year on the Indian / US universes).
  - BhavcopyDataProvider is EXPLICITLY UNADJUSTED (see its docstring).
    Oscillation filter not applied because legitimate split-day jumps are
    expected. Consumers must apply corporate actions externally.
  - NseChartingDataProvider reads nse.nse_charting_day, which prints most
    splits before 2011 raw, and some later ones.
    NseChartingRepairedProvider adjusts those it can match to
    fmp.splits_calendar.

Missing-data handling (audit P4.4, 2026-04-21):
  All providers return whatever the source yields: missing trading days
  appear as ABSENT ROWS, not null rows. The scanner (`engine.scanner.
  fill_missing_dates`) is the single canonical place that inserts rows
  for gap days, then backward-fills `close` across null rows. Signal
  generators downstream should never assume every calendar-day row exists
  unless they have gone through the scanner.

Cache invalidation (audit P3):
  Every provider here fetches fresh from the CR API, so caching is irrelevant.

Bhavcopy vs nse_charting epoch convention (audit P2, 2026-04-22):
  nse_charting_day and nse_bhavcopy_historical contain IDENTICAL OHLCV
  data (verified 0.00% difference across 10 liquid stocks, Jan-Mar 2024)
  but use a 1-TRADING-day offset in ``date_epoch``:
    - charting row N has the same OHLCV as bhavcopy row N-1
  Bhavcopy stores its raw epoch at 18:30 UTC (midnight IST). For
  Friday trades this is Sunday 18:30 UTC → floors to Sunday, so
  bhavcopy has SUNDAY epochs for Friday data. Charting uses weekday-
  only epochs (no weekends) but is shifted forward by one trading day
  relative to bhavcopy.
  The repair at the 3 Jan 2000 scale break matches the two feeds by
  their session date in India. Never join them on raw ``date_epoch``.
"""

import io
import logging
import os
import sys
from datetime import datetime, timezone

import polars as pl

# Add parent dir to path so lib/ is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import provenance
from lib.cr_client import CetaResearch

from engine.calendar import session_date_str
from engine.constants import SECONDS_IN_ONE_DAY
from engine.errors import DataFetchError, reading

_logger = logging.getLogger(__name__)


def _epoch_to_date_str(epoch, exchange=None):
    """Convert epoch to YYYY-MM-DD in exchange's local time zone (UTC when exchange is omitted)."""
    return session_date_str(epoch, exchange)


def remove_price_oscillations(df: pl.DataFrame, price_col: str = "close",
                              date_col: str = "date_epoch",
                              symbol_col: str = "instrument",
                              spike_threshold: float = 2.0,
                              mild_threshold: float = 1.3,
                              min_mild_count: int = 5,
                              verbose: bool = True) -> pl.DataFrame:
    """Remove rows with oscillating price data from a Polars DataFrame.

    FMP EOD data contains bad rows where ALL price fields spike for 1-2 days
    then revert (phantom holiday rows, broken split adjustments). ~2,500 symbols
    affected across 19 exchanges, ~137,000 bad days.

    Two-tier detection (single pass — iterating creates false positives by
    changing neighbors after each removal):
      Tier 1 (spike_threshold, default 2.0x): Any spike+revert is flagged.
        A 100%+ move that fully reverts in 1-2 days is always bad data.
      Tier 2 (mild_threshold, default 1.3x): Only flagged if the symbol has
        >= min_mild_count such oscillations. Catches persistent oscillation
        (e.g. BSAC 30-40% flips, 70+ times) without flagging legitimate
        earnings-day volatility.

    Detection uses ±1 and ±2 neighbor windows:
      ±1: price[N]/price[N-1] spikes AND price[N-1] ≈ price[N+1] (revert)
      ±2: price[N] far from both price[N-2] and price[N+2], which agree

    Args:
        df: Polars DataFrame with price and date columns
        price_col: column to check for oscillations (default "close")
        date_col: date/epoch column for ordering (default "date_epoch")
        symbol_col: symbol grouping column (default "instrument")
        spike_threshold: tier 1 threshold (default 2.0 = 100% move)
        mild_threshold: tier 2 threshold (default 1.3 = 30% move)
        min_mild_count: minimum mild oscillations per symbol to flag (default 5)
        verbose: print summary

    Returns:
        pl.DataFrame with bad rows removed
    """
    if df.is_empty() or price_col not in df.columns:
        return df

    rows_before = df.height
    st = spike_threshold
    inv_st = 1.0 / st

    # Compute neighbor prices (single pass)
    df_nb = df.sort([symbol_col, date_col]).with_columns([
        pl.col(price_col).shift(1).over(symbol_col).alias("_p1"),
        pl.col(price_col).shift(-1).over(symbol_col).alias("_n1"),
        pl.col(price_col).shift(2).over(symbol_col).alias("_p2"),
        pl.col(price_col).shift(-2).over(symbol_col).alias("_n2"),
    ])

    # ±1 window: spike vs prev, but prev ≈ next (revert)
    w1_spike = (
        pl.col("_p1").is_not_null() & pl.col("_n1").is_not_null()
        & (pl.col("_p1") > 0) & (pl.col("_n1") > 0)
        & ((pl.col(price_col) / pl.col("_p1") > st) | (pl.col(price_col) / pl.col("_p1") < inv_st))
        & (pl.col("_n1") / pl.col("_p1") >= 0.5)
        & (pl.col("_n1") / pl.col("_p1") <= 2.0)
    )

    # ±2 window: spike vs 2-day neighbors, which agree
    w2_spike = (
        pl.col("_p2").is_not_null() & pl.col("_n2").is_not_null()
        & (pl.col("_p2") > 0) & (pl.col("_n2") > 0)
        & ((pl.col(price_col) / pl.col("_p2") > st) | (pl.col(price_col) / pl.col("_p2") < inv_st))
        & ((pl.col(price_col) / pl.col("_n2") > st) | (pl.col(price_col) / pl.col("_n2") < inv_st))
        & (pl.col("_n2") / pl.col("_p2") >= 0.5)
        & (pl.col("_n2") / pl.col("_p2") <= 2.0)
    )

    # Tier 1: definite spikes
    tier1_mask = w1_spike | w2_spike
    tier1_rows = df_nb.filter(tier1_mask).select([symbol_col, date_col])

    # Tier 2: mild oscillations (only if symbol has enough)
    tier2_rows = pl.DataFrame()
    if mild_threshold < spike_threshold:
        mt = mild_threshold
        inv_mt = 1.0 / mt

        w1_mild = (
            pl.col("_p1").is_not_null() & pl.col("_n1").is_not_null()
            & (pl.col("_p1") > 0) & (pl.col("_n1") > 0)
            & ((pl.col(price_col) / pl.col("_p1") > mt) | (pl.col(price_col) / pl.col("_p1") < inv_mt))
            & (pl.col("_n1") / pl.col("_p1") >= 0.5)
            & (pl.col("_n1") / pl.col("_p1") <= 2.0)
        )
        w2_mild = (
            pl.col("_p2").is_not_null() & pl.col("_n2").is_not_null()
            & (pl.col("_p2") > 0) & (pl.col("_n2") > 0)
            & ((pl.col(price_col) / pl.col("_p2") > mt) | (pl.col(price_col) / pl.col("_p2") < inv_mt))
            & ((pl.col(price_col) / pl.col("_n2") > mt) | (pl.col(price_col) / pl.col("_n2") < inv_mt))
            & (pl.col("_n2") / pl.col("_p2") >= 0.5)
            & (pl.col("_n2") / pl.col("_p2") <= 2.0)
        )

        mild_mask = (w1_mild | w2_mild) & ~tier1_mask
        mild_rows = df_nb.filter(mild_mask).select([symbol_col, date_col])

        if mild_rows.height > 0:
            sym_counts = mild_rows.group_by(symbol_col, maintain_order=True).agg(pl.len().alias("cnt"))
            frequent_syms = sym_counts.filter(pl.col("cnt") >= min_mild_count).select(symbol_col)
            tier2_rows = mild_rows.join(frequent_syms, on=symbol_col, how="inner")

    # Combine bad rows and remove
    all_bad = pl.concat([tier1_rows, tier2_rows]) if tier2_rows.height > 0 else tier1_rows
    total_removed = all_bad.height

    if total_removed > 0:
        df = df_nb.join(all_bad, on=[symbol_col, date_col], how="anti")
        bad_symbols = all_bad[symbol_col].n_unique()
    else:
        df = df_nb
        bad_symbols = 0

    # Drop helper columns
    df = df.drop(["_p1", "_n1", "_p2", "_n2"], strict=False)

    if total_removed > 0:
        # Structured logging (audit P4.2): emit summary at INFO and the
        # actual affected-symbol list at DEBUG so users can investigate
        # data-quality issues without parsing stdout.
        _logger.info(
            "remove_price_oscillations: removed %d bad rows from %d symbols "
            "(%d -> %d rows)",
            total_removed, bad_symbols, rows_before, df.height,
        )
        try:
            affected = sorted(set(all_bad[symbol_col].to_list()))
            _logger.debug(
                "remove_price_oscillations: affected symbols (%d): %s",
                len(affected), affected,
            )
        except Exception:
            # Best-effort; never let logging break the pipeline.
            pass

        if verbose:
            print(f"  Price oscillation filter: removed {total_removed} bad rows "
                  f"from {bad_symbols} symbols ({rows_before} → {df.height} rows)")

    return df


OHLCV_NUMERIC_COLS = ["date_epoch", "open", "high", "low", "close", "average_price", "volume"]


def midnight(epoch: pl.Expr) -> pl.Expr:
    """epoch moved to the nearest 00:00 UTC. fmp stamps some days a few minutes before their own midnight."""
    return (epoch + SECONDS_IN_ONE_DAY // 2) // SECONDS_IN_ONE_DAY * SECONDS_IN_ONE_DAY


def one_bar_a_day(df: pl.DataFrame) -> pl.DataFrame:
    """fmp bars at their day's midnight, one per instrument and day: a day stamped early and again at its
    midnight keeps the later row."""
    return (df.sort(["instrument", "date_epoch"])
              .with_columns(midnight(pl.col("date_epoch")).alias("date_epoch"))
              .unique(subset=["instrument", "date_epoch"], keep="last", maintain_order=True))


def cast_ohlcv_dtypes(df: pl.DataFrame, numeric_cols: list[str] = None) -> pl.DataFrame:
    """Cast OHLCV columns to correct numeric types (Int64 for epochs, Float64 for prices). Raises when one is
    missing."""
    cols = numeric_cols or OHLCV_NUMERIC_COLS
    return df.with_columns(pl.col(col).cast(pl.Int64 if "epoch" in col else pl.Float64) for col in cols)


def _frame(data, format="parquet"):
    if not data:
        return pl.DataFrame()
    return pl.read_parquet(io.BytesIO(data)) if format == "parquet" else pl.DataFrame(data)


def _parse_fmp_symbols_polars(df: pl.DataFrame, exchange_suffix: dict) -> pl.DataFrame:
    """Derive exchange, bare symbol, and instrument from FMP symbol column.

    Vectorized Polars implementation replacing pandas .apply() + list comprehension.
    """
    # Build expression chain for suffix-based exchanges (NSE, BSE)
    # US exchanges have no suffix - symbols without dots default to "US"
    exchange_expr = pl.lit("US")
    bare_symbol_expr = pl.col("symbol")
    for exchange, suffix in exchange_suffix.items():
        if not suffix:
            continue  # skip US exchanges (no suffix to match on)
        exchange_expr = (
            pl.when(pl.col("symbol").str.ends_with(suffix))
            .then(pl.lit(exchange))
            .otherwise(exchange_expr)
        )
        bare_symbol_expr = (
            pl.when(pl.col("symbol").str.ends_with(suffix))
            .then(pl.col("symbol").str.slice(0, pl.col("symbol").str.len_chars() - len(suffix)))
            .otherwise(bare_symbol_expr)
        )

    df = df.with_columns([
        exchange_expr.alias("exchange"),
        bare_symbol_expr.alias("symbol"),
    ])
    df = df.with_columns(
        (pl.col("exchange") + pl.lit(":") + pl.col("symbol")).alias("instrument")
    )
    return df


def sql_literals(values):
    """Return comma-separated SQL string literals with embedded single quotes doubled."""
    return ", ".join("'" + str(value).replace("'", "''") + "'" for value in values)


class CRDataProvider:
    """Fetch OHLCV data from Ceta Research API via SQL."""

    def __init__(self, api_key=None, format="json", timeout=600, memory_mb=16384,
                 threads=6, disk_mb=40960,
                 spike_threshold=2.0, mild_threshold=1.3, min_mild_count=5):
        """
        Args:
            api_key: CR API key (falls back to CR_API_KEY env var).
            format: Response format - "json" (default, backward compat) or
                    "parquet" (much faster for bulk data: no JSON conversion,
                    smaller transfer, faster parsing).
            timeout: CR API query timeout in seconds.
            memory_mb: CR API memory request in MB. The client clamps all
                resource requests to the caller's tier limits before
                submission, so values above the tier cap degrade to the cap
                instead of failing validation. Full NSE-universe daily
                queries spanning 10+ years measure well under 1 GiB peak,
                so every tier's cap is sufficient.
            threads: CR API parallel threads.
            disk_mb: CR API disk allocation in MB.
            spike_threshold: Price oscillation tier 1 threshold (x multiplier).
            mild_threshold: Price oscillation tier 2 threshold (x multiplier).
            min_mild_count: Min tier 2 oscillations to flag a symbol.
        """
        self.client = CetaResearch(api_key=api_key)
        self._format = format
        self._timeout = timeout
        self._memory_mb = memory_mb
        self._threads = threads
        self._disk_mb = disk_mb
        self._spike_threshold = spike_threshold
        self._mild_threshold = mild_threshold
        self._min_mild_count = min_mild_count

    # FMP symbol suffix per exchange (empty string = no suffix, uses profile join)
    EXCHANGE_SUFFIX = {
        "NSE": ".NS",
        "BSE": ".BO",
        "NASDAQ": "",
        "NYSE": "",
        "AMEX": "",
        "LSE": ".L",
        "JPX": ".T",
        "HKSE": ".HK",
        "XETRA": ".DE",
        "KSC": ".KS",
        "ASX": ".AX",
        "TSX": ".TO",
        "SHH": ".SS",
        "SHZ": ".SZ",
        "TAI": ".TW",
        "TWO": ".TWO",
        "PAR": ".PA",
        "STO": ".ST",
        "SIX": ".SW",
        "JKT": ".JK",
        "SAO": ".SA",
        "SET": ".BK",
        "JNB": ".JO",
        "SES": ".SI",
    }

    # US exchanges need profile join (no suffix to distinguish from crypto/OTC)
    # "US" is a macro exchange that expands to NASDAQ+NYSE+AMEX
    US_EXCHANGES = {"NASDAQ", "NYSE", "AMEX", "US"}

    @reading("the price query")
    def fetch_ohlcv(self, exchanges, symbols=None, start_epoch=None, end_epoch=None, prefetch_days=400,
                    drop_bad_bars=True):
        """Fetch OHLCV data from fmp.stock_eod.

        CRITICAL: Fetches from (start_epoch - prefetch_days * 86400) through end_epoch.
        Without the prefetch buffer, scanner rolling windows and order_gen rolling windows
        produce NaN for the first ~400 days.

        fmp.stock_eod schema: date (varchar), dateEpoch (int), open, high, low, close,
        adjClose, volume, symbol (e.g. 'RELIANCE.NS'). No 'exchange' column.

        Args:
            exchanges: list of exchange codes (e.g. ["NSE", "BSE"])
            symbols: optional list of bare symbols to filter (e.g. ["RELIANCE", "TCS"]).
                     If None, fetches all for the given exchanges.
            start_epoch: simulation start epoch
            end_epoch: simulation end epoch
            prefetch_days: number of days to prefetch before start_epoch
            drop_bad_bars: False keeps the bars remove_price_oscillations drops. It reads later
                closes, so a caller that must not look ahead turns it off.

        Returns:
            pl.DataFrame with columns: date_epoch, open, high, low, close, average_price,
                                     volume, symbol, instrument, exchange
        """
        fetch_start = start_epoch - (prefetch_days * SECONDS_IN_ONE_DAY)

        # Build FMP symbol list: bare symbols + exchange suffix
        fmp_symbols = []
        symbol_exchange_map = {}  # fmp_symbol -> (exchange, bare_symbol)
        for exchange in exchanges:
            suffix = self.EXCHANGE_SUFFIX.get(exchange, "")
            if symbols:
                for s in symbols:
                    fmp_sym = f"{s}{suffix}"
                    fmp_symbols.append(fmp_sym)
                    symbol_exchange_map[fmp_sym] = (exchange, s)
            else:
                # Without explicit symbols, filter by suffix pattern
                symbol_exchange_map[suffix] = (exchange, None)

        where_clauses = [
            f"CAST(dateEpoch AS BIGINT) >= {fetch_start}",
            f"CAST(dateEpoch AS BIGINT) <= {end_epoch}",
        ]

        # Determine if we need a profile join for US exchanges
        us_exchanges = [e for e in exchanges if e in self.US_EXCHANGES]
        non_us_exchanges = [e for e in exchanges if e not in self.US_EXCHANGES]

        if fmp_symbols:
            symbol_list = sql_literals(fmp_symbols)
            where_clauses.append(f"symbol IN ({symbol_list})")
        elif non_us_exchanges:
            # Non-US: filter by suffix patterns
            suffix_clauses = []
            for exchange in non_us_exchanges:
                suffix = self.EXCHANGE_SUFFIX.get(exchange, "")
                if suffix:
                    suffix_clauses.append(f"symbol LIKE '%{suffix}'")
            if suffix_clauses:
                where_clauses.append(f"({' OR '.join(suffix_clauses)})")

        where = " AND ".join(where_clauses)

        if us_exchanges and not fmp_symbols:
            # US exchanges: join with profile to filter by exchange (excludes crypto/OTC)
            # Expand "US" macro to actual exchange names for the profile join
            actual_us_exchanges = set()
            for e in us_exchanges:
                if e == "US":
                    actual_us_exchanges.update(["NASDAQ", "NYSE", "AMEX"])
                else:
                    actual_us_exchanges.add(e)
            us_exchange_list = ", ".join(f"'{e}'" for e in sorted(actual_us_exchanges))
            us_where = where
            if non_us_exchanges:
                # Mixed US + non-US: need UNION
                non_us_sql = f"""
                    SELECT
                        CAST(dateEpoch AS BIGINT) AS date_epoch,
                        open, high, low, close,
                        (high + low + close) / 3.0 AS average_price,
                        volume, symbol
                    FROM fmp.stock_eod
                    WHERE {where}
                """
                sql = f"""
                    SELECT
                        CAST(e.dateEpoch AS BIGINT) AS date_epoch,
                        e.open, e.high, e.low, e.close,
                        (e.high + e.low + e.close) / 3.0 AS average_price,
                        e.volume, e.symbol
                    FROM fmp.stock_eod e
                    JOIN fmp.profile p ON e.symbol = p.symbol
                    WHERE CAST(e.dateEpoch AS BIGINT) >= {fetch_start}
                      AND CAST(e.dateEpoch AS BIGINT) <= {end_epoch}
                      AND p.exchange IN ({us_exchange_list})
                    UNION ALL
                    {non_us_sql}
                    ORDER BY symbol, date_epoch
                """
            else:
                sql = f"""
                    SELECT
                        CAST(e.dateEpoch AS BIGINT) AS date_epoch,
                        e.open, e.high, e.low, e.close,
                        (e.high + e.low + e.close) / 3.0 AS average_price,
                        e.volume, e.symbol
                    FROM fmp.stock_eod e
                    JOIN fmp.profile p ON e.symbol = p.symbol
                    WHERE CAST(e.dateEpoch AS BIGINT) >= {fetch_start}
                      AND CAST(e.dateEpoch AS BIGINT) <= {end_epoch}
                      AND p.exchange IN ({us_exchange_list})
                    ORDER BY e.symbol, date_epoch
                """
        else:
            sql = f"""
                SELECT
                    CAST(dateEpoch AS BIGINT) AS date_epoch,
                    open, high, low, close,
                    (high + low + close) / 3.0 AS average_price,
                    volume, symbol
                FROM fmp.stock_eod
                WHERE {where}
                ORDER BY symbol, date_epoch
            """

        print(f"  Fetching data: {len(exchanges)} exchanges, "
              f"prefetch={prefetch_days}d, "
              f"range={_epoch_to_date_str(fetch_start)} to "
              f"{_epoch_to_date_str(end_epoch)}")

        results = self.client.query(
            sql,
            timeout=self._timeout,
            limit=10000000,
            verbose=True,
            memory_mb=self._memory_mb,
            threads=self._threads,
            disk_mb=self._disk_mb,
            format=self._format,
        )

        df = _frame(results, self._format)
        if df.is_empty():
            return df

        # Derive exchange and bare symbol from FMP symbol
        df = _parse_fmp_symbols_polars(df, self.EXCHANGE_SUFFIX)

        df = one_bar_a_day(cast_ohlcv_dtypes(df))
        if drop_bad_bars:
            df = self.filter_oscillations(df)

        print(f"  Fetched {df.height} rows, {df['instrument'].n_unique()} instruments")
        return df

    def filter_oscillations(self, df):
        return remove_price_oscillations(df, spike_threshold=self._spike_threshold,
                                         mild_threshold=self._mild_threshold, min_mild_count=self._min_mild_count)


class BhavcopyDataProvider:
    """Fetch NSE OHLCV data from nse.nse_bhavcopy_historical via CR API.

    Bhavcopy includes delisted/halted stocks (5,072 symbols vs 2,447 in charting),
    making it the gold standard for survivorship-bias-free NSE backtesting.

    WARNING: Bhavcopy prices are UNADJUSTED for stock splits and bonuses.
    Consumers using this for historical backtesting must apply corporate actions
    from a separate source. The oscillation filter is NOT applied here because
    legitimate price jumps from splits are expected in unadjusted data.
    """

    def __init__(self, api_key=None, turnover_threshold=0, price_threshold=0):
        """
        Args:
            api_key: CR API key (falls back to CR_API_KEY env var).
            turnover_threshold: min avg daily turnover in INR (e.g. 70_000_000).
                If > 0, runs a pre-filter query to select only qualifying symbols.
                Uses full-period average (AVG(close * volume)), matching the
                standalone fetch_universe() methodology.
            price_threshold: min avg close price (e.g. 50).
        """
        self.client = CetaResearch(api_key=api_key)
        self.turnover_threshold = turnover_threshold
        self.price_threshold = price_threshold

    def _fetch_qualifying_symbols(self, start_epoch, end_epoch):
        """Pre-filter: find symbols meeting turnover/price thresholds over full period.

        Uses AVG(TURNOVER) — bhavcopy's pre-computed daily turnover column (actual
        traded value in INR). This matches standalone fetch_universe(source="bhavcopy")
        which also uses AVG(TURNOVER), NOT AVG(CLOSE * VOLUME).

        Includes warmup window (1500 days before start_epoch) in the averaging period
        to match standalone methodology.

        WARNING: `AVG(CLOSE) > price_threshold` runs on UNADJUSTED prices,
        so splits skew the average (a pre-split ₹5000 stock passes a ₹50
        threshold even after a 100:1 split drops it to ₹50). For
        split-aware selection use `NseChartingRepairedProvider`.
        """
        having_clauses = []
        if self.turnover_threshold > 0:
            having_clauses.append(f"AVG(TURNOVER) > {self.turnover_threshold}")
        if self.price_threshold > 0:
            having_clauses.append(f"AVG(CLOSE) > {self.price_threshold}")

        if not having_clauses:
            return None  # no filtering needed

        having = " AND ".join(having_clauses)

        # Include warmup window for averaging (matches standalone's warmup_days=1500)
        warmup_start = start_epoch - 1500 * SECONDS_IN_ONE_DAY

        sql = f"""
        SELECT SYMBOL
        FROM nse.nse_bhavcopy_historical
        WHERE SERIES = 'EQ'
          AND (date_epoch - date_epoch % 86400) >= {warmup_start}
          AND (date_epoch - date_epoch % 86400) <= {end_epoch}
        GROUP BY SYMBOL
        HAVING {having}
        ORDER BY SYMBOL
        """

        print(f"  Pre-filtering bhavcopy: AVG(TURNOVER)>{self.turnover_threshold/1e6:.0f}M, "
              f"AVG(CLOSE)>{self.price_threshold}")

        results = self.client.query(
            sql, timeout=120, limit=100000, verbose=True,
            memory_mb=4096, threads=4, format="parquet",
        )

        df = _frame(results)
        if df.is_empty():
            return []
        symbols = df["SYMBOL"].to_list()
        print(f"  Found {len(symbols)} qualifying symbols")
        return symbols

    @reading("the price query")
    def fetch_ohlcv(self, exchanges, symbols=None, start_epoch=None, end_epoch=None, prefetch_days=400):
        """Fetch OHLCV from nse.nse_bhavcopy_historical.

        If turnover_threshold or price_threshold are set, runs a pre-filter query
        to select only qualifying symbols (matching standalone fetch_universe behavior).

        Returns pl.DataFrame matching CRDataProvider output format:
            date_epoch, open, high, low, close, average_price, volume, symbol, instrument, exchange
        """
        # Pre-filter by quality if thresholds are set and no explicit symbols given
        if not symbols and (self.turnover_threshold > 0 or self.price_threshold > 0):
            symbols = self._fetch_qualifying_symbols(start_epoch, end_epoch)
            if symbols is not None and len(symbols) == 0:
                print("  No symbols pass quality filter.")
                return pl.DataFrame()

        fetch_start = start_epoch - (prefetch_days * SECONDS_IN_ONE_DAY)

        where_parts = [
            "SERIES = 'EQ'",
            f"(date_epoch - date_epoch % 86400) >= {fetch_start}",
            f"(date_epoch - date_epoch % 86400) <= {end_epoch}",
        ]
        if symbols:
            sym_list = sql_literals(symbols)
            where_parts.append(f"SYMBOL IN ({sym_list})")

        where = " AND ".join(where_parts)

        sql = f"""
        SELECT
            (date_epoch - date_epoch % 86400) AS date_epoch,
            OPEN AS open, HIGH AS high, LOW AS low, CLOSE AS close,
            (HIGH + LOW + CLOSE) / 3.0 AS average_price,
            VOLUME AS volume,
            SYMBOL AS symbol
        FROM nse.nse_bhavcopy_historical
        WHERE {where}
        ORDER BY symbol, date_epoch
        """

        print(f"  Fetching bhavcopy data: prefetch={prefetch_days}d, "
              f"range={_epoch_to_date_str(fetch_start)} to "
              f"{_epoch_to_date_str(end_epoch)}")

        results = self.client.query(
            sql, timeout=600, limit=10000000, verbose=True,
            memory_mb=16384, threads=6, format="parquet",
        )

        df = _frame(results)
        if df.is_empty():
            return df

        # Cast numeric types
        df = cast_ohlcv_dtypes(df)

        # Add exchange and instrument columns (all NSE)
        df = df.with_columns([
            pl.lit("NSE").alias("exchange"),
            (pl.lit("NSE:") + pl.col("symbol")).alias("instrument"),
        ])

        df = df.sort(["instrument", "date_epoch"])

        print(f"  Fetched {df.height} rows, {df['instrument'].n_unique()} instruments (bhavcopy)")
        return df


class NseChartingDataProvider:
    """Fetch NSE OHLCV from nse.nse_charting_day via CR API.

    This is the same data source the standalone champion strategies use.
    ~2,447 symbols. Some splits are raw: see the module docstring.
    """

    def __init__(self, api_key=None):
        self.client = CetaResearch(api_key=api_key)

    @reading("the price query")
    def fetch_ohlcv(self, exchanges, symbols=None, start_epoch=None, end_epoch=None, prefetch_days=400,
                    drop_bad_bars=True):
        """Fetch OHLCV from nse.nse_charting_day.

        Two-pass: first find qualifying symbols, then fetch OHLCV.
        Returns pl.DataFrame matching CRDataProvider output format.
        """
        fetch_start = start_epoch - (prefetch_days * SECONDS_IN_ONE_DAY)

        if symbols:
            sym_list = sql_literals(symbols)
            sym_filter = f"AND symbol IN ({sym_list})"
        else:
            sym_filter = ""

        sql = f"""
        SELECT symbol, date_epoch,
            open, high, low, close,
            (high + low + close) / 3.0 AS average_price,
            volume
        FROM nse.nse_charting_day
        WHERE date_epoch >= {fetch_start}
          AND date_epoch <= {end_epoch}
          {sym_filter}
        ORDER BY symbol, date_epoch
        """

        print(f"  Fetching nse_charting_day: prefetch={prefetch_days}d, "
              f"range={_epoch_to_date_str(fetch_start)} to "
              f"{_epoch_to_date_str(end_epoch)}")

        results = self.client.query(
            sql, timeout=600, limit=10000000, verbose=True,
            memory_mb=16384, threads=6, format="parquet",
        )

        df = _frame(results)
        if df.is_empty():
            return df

        # Cast numeric types
        df = cast_ohlcv_dtypes(df)

        # Add exchange and instrument columns
        df = df.with_columns([
            pl.lit("NSE").alias("exchange"),
            (pl.lit("NSE:") + pl.col("symbol")).alias("instrument"),
        ])

        # Apply oscillation filter (same as CRDataProvider)
        if drop_bad_bars:
            df = self.filter_oscillations(df)

        df = df.sort(["instrument", "date_epoch"])

        print(f"  Fetched {df.height} rows, {df['instrument'].n_unique()} instruments (nse_charting_day)")
        return df

    filter_oscillations = staticmethod(remove_price_oscillations)


class NseChartingRepairedProvider(NseChartingDataProvider):
    """nse_charting_day with engine.charting_repairs applied.

    Fetches the FULL table plus fmp.splits_calendar on every call: a split just outside the
    window still shifts the bars inside it, and a recycled-ticker gap before the window still
    splits the instrument. If the window including prefetch starts before 2001, a third query
    reads historical bhavcopy prices to rebase bars before 3 Jan 2000. It repairs the table
    a batch of symbols at a time (repair_window). Opt in with `data_provider: nse_charting_repaired`.
    `self.info` holds the repairs for the caller to report.
    """

    def __init__(self, api_key=None):
        super().__init__(api_key=api_key)
        self.info = None

    def _repair_input(self, what, sql, limit, columns=None):
        with reading(what):
            data = self.client.query(sql, timeout=600, limit=limit, verbose=False, format="parquet")
            frame = _frame(data)
            if frame.is_empty():
                raise DataFetchError(f"{what} returned no rows, so the repaired prices can't be built")
            return frame.select(columns) if columns else frame

    @reading("the price query")
    def fetch_ohlcv(self, exchanges, symbols=None, start_epoch=None, end_epoch=None, prefetch_days=400,
                    drop_bad_bars=True):
        from engine import charting_repairs as R

        fetch_start = start_epoch - (prefetch_days * SECONDS_IN_ONE_DAY)
        print("  Fetching nse_charting_day (full table) + fmp.splits_calendar for repair")
        raw = self.client.query(
            """SELECT symbol, date_epoch, open, high, low, close,
                      (high + low + close) / 3.0 AS average_price, volume
               FROM nse.nse_charting_day ORDER BY symbol, date_epoch""",
            timeout=600, limit=20000000, verbose=True, memory_mb=16384, threads=6, format="parquet")
        if not provenance.rows(raw):
            return pl.DataFrame()
        splits = self._repair_input("the split calendar query", R.SPLITS_SQL, 200000)
        prints = None
        if fetch_start < R.PRINTS_UNTIL:
            prints = self._repair_input("the old exchange prices query", R.PRINTS_SQL, 2_000_000,
                                        ["symbol", "date_epoch", "close", "volume"])
            if not R.covers_break(prints):
                raise DataFetchError("the old exchange prices query returned no rows on one side of 3 Jan 2000, "
                                     "so the repaired prices can't be built")
        # Each batch keeps only these bars once repaired; the repairs themselves read every bar.
        keep = (pl.col("date_epoch") >= fetch_start) & (pl.col("date_epoch") <= end_epoch)
        if symbols:
            keep &= pl.col("symbol").is_in(list(symbols))
        df, self.info = R.repair_window(pl.scan_parquet(io.BytesIO(raw)), splits, keep, prints=prints)
        del raw
        counts = R.summary(self.info)
        provenance.record_repairs(counts)
        events = counts["split_events"]
        rebased = f", {counts['rebased_symbols']} symbols rebased at 3 Jan 2000" if prints is not None else ""
        print(f"  REPAIR: {events['raw'] + events['double']} split events adjusted ({events['double']} double), "
              f"{counts['dropped_bars']} stray bars dropped, {counts['split_symbols']} symbols split at >1y gaps{rebased}")

        df = cast_ohlcv_dtypes(df)
        df = df.with_columns([
            pl.lit("NSE").alias("exchange"),
            (pl.lit("NSE:") + pl.col("symbol")).alias("instrument"),
        ])
        if drop_bad_bars:
            df = self.filter_oscillations(df)
        df = df.sort(["instrument", "date_epoch"])
        print(f"  Fetched {df.height} rows, {df['instrument'].n_unique()} instruments (nse_charting_day, repaired)")
        return df


# The providers whose exchange the data API can count, by config name; a subclass comes before its base.
API_PROVIDERS = {"cr": CRDataProvider, "bhavcopy": BhavcopyDataProvider,
                 "nse_charting_repaired": NseChartingRepairedProvider, "nse_charting": NseChartingDataProvider}


def resolve_provider(static, data_provider=None):
    """(name, provider) for static.data_provider. A provider passed in is used as it is, under its own name when it
    is an API provider, since the name sets the clock its bars are read in."""
    provider_type = static.get("data_provider", "cr")
    if data_provider is None:
        if provider_type == "bhavcopy":
            data_provider = BhavcopyDataProvider()
        elif provider_type == "nse_charting":
            data_provider = NseChartingDataProvider()
        elif provider_type == "nse_charting_repaired":
            data_provider = NseChartingRepairedProvider()
        else:
            provider_type = "cr"
            data_provider = CRDataProvider(
                format="parquet",
                timeout=static.get("cr_api_timeout", 600),
                memory_mb=static.get("cr_api_memory_mb", 16384),
                threads=static.get("cr_api_threads", 6),
                disk_mb=static.get("cr_api_disk_mb", 40960),
                spike_threshold=static.get("price_oscillation_spike", 2.0),
                mild_threshold=static.get("price_oscillation_mild", 1.3),
                min_mild_count=static.get("price_oscillation_min_count", 5),
            )
    else:
        provider_type = next((name for name, cls in API_PROVIDERS.items() if isinstance(data_provider, cls)),
                             provider_type)
    return provider_type, data_provider
