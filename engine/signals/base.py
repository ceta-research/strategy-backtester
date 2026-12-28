"""Base protocol and shared utilities for signal generators.

Each strategy implements SignalGenerator to produce orders from OHLCV data.
The pipeline dispatches to the correct generator based on strategy_type in config.
"""

import math
from bisect import bisect_left
from dataclasses import dataclass
from functools import cache, partial
from typing import Protocol

import polars as pl

from engine.config_loader import NEXT_OPEN, get_scanner_config_iterator
from engine.errors import DataFetchError as DataFetchError, reading
from engine.run_checks import sessions_of
from engine.scanner import create_scanner_signals
from engine.utils import numeric_column
from lib.provenance import warn


# ---------------------------------------------------------------------------
# SignalGenerator protocol
# ---------------------------------------------------------------------------

class SignalGenerator(Protocol):
    """Interface that every EOD strategy must implement."""

    def generate_orders(self, context: dict, df_tick_data: pl.DataFrame) -> pl.DataFrame:
        """Produce orders from raw OHLCV data.

        Must return DataFrame with columns:
            instrument, entry_epoch, exit_epoch,
            entry_price, exit_price, entry_volume, exit_volume,
            scanner_config_ids, entry_config_ids, exit_config_ids
        """
        ...


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_STRATEGY_REGISTRY: dict[str, type] = {}


def register_strategy(name: str, cls: type):
    _STRATEGY_REGISTRY[name] = cls


def get_signal_generator(strategy_type: str) -> SignalGenerator:
    """Look up and instantiate the signal generator for a strategy type."""
    if strategy_type not in _STRATEGY_REGISTRY:
        available = ", ".join(sorted(_STRATEGY_REGISTRY.keys()))
        raise ValueError(f"Unknown strategy_type '{strategy_type}'. Available: {available}")
    return _STRATEGY_REGISTRY[strategy_type]()


# ---------------------------------------------------------------------------
# Shared utilities (extracted from scanner.py / order_generator.py)
# ---------------------------------------------------------------------------

def fill_missing_dates(
    df_tick_data: pl.DataFrame,
    *,
    exchange: str | None = None,
    calendar_only: bool = False,
    provider: str | None = None,
    clock_shift: int | None = None,
) -> pl.DataFrame:
    """Fill missing trading dates per instrument so rolling windows work correctly.

    When `calendar_only=True`, fills only trading days from the shared exchange calendar
    (honoring provider `clock_shift`) instead of every UTC calendar day.
    """
    from engine.calendar import date_grid_epochs

    min_epoch = df_tick_data["date_epoch"].min()
    max_epoch = df_tick_data["date_epoch"].max()

    resolved_exchange = exchange
    if resolved_exchange is None and calendar_only and "exchange" in df_tick_data.columns:
        exchanges = df_tick_data["exchange"].drop_nulls().unique().to_list()
        if len(exchanges) == 1:
            resolved_exchange = exchanges[0]

    all_epochs = date_grid_epochs(
        min_epoch,
        max_epoch,
        exchange=resolved_exchange,
        calendar_only=calendar_only,
        provider=provider,
        clock_shift=clock_shift,
    )
    epoch_df = pl.DataFrame({"date_epoch": all_epochs}).cast({"date_epoch": pl.Int64})

    instruments = df_tick_data.select("instrument").unique()
    full_grid = instruments.join(epoch_df, how="cross")

    existing = df_tick_data.select("instrument", "date_epoch")
    missing = full_grid.join(existing, on=["instrument", "date_epoch"], how="anti")

    if missing.height > 0:
        missing = missing.with_columns([
            pl.col("instrument").str.split(":").list.get(0).alias("exchange"),
            pl.col("instrument").str.split(":").list.get(1).alias("symbol"),
        ])
        df_tick_data = pl.concat([df_tick_data, missing], how="diagonal")
        df_tick_data = df_tick_data.sort(["instrument", "date_epoch"])

    return df_tick_data


def backfill_close(df_tick_data: pl.DataFrame) -> pl.DataFrame:
    """Backward-fill close prices within each instrument group."""
    return df_tick_data.with_columns(
        pl.col("close").backward_fill().over("instrument").alias("close")
    )


def add_next_day_values(df_tick_data: pl.DataFrame, *, keep_last: bool = False) -> pl.DataFrame:
    """Add next-day entry fields. Keep the final bar when exit walks need its open and close."""
    df_tick_data = df_tick_data.sort(["instrument", "date_epoch"]).with_columns([
        pl.col("date_epoch").shift(-1).over("instrument").alias("next_epoch"),
        pl.col("open").shift(-1).over("instrument").alias("next_open"),
        pl.col("volume").shift(-1).over("instrument").alias("next_volume"),
    ])
    if keep_last:
        return df_tick_data
    return df_tick_data.filter(pl.col("next_epoch").is_not_null())


def attach_scanner_ids(bars: pl.DataFrame, scanned: pl.DataFrame) -> pl.DataFrame:
    """Tag the full history without losing warm-up bars or multiplying duplicate dates."""
    keys = ["instrument", "date_epoch"]
    eligible = scanned.drop_nulls("scanner_config_ids").select(*keys, "scanner_config_ids").unique(subset=keys)
    return bars.join(eligible, on=keys, how="left", maintain_order="left")


def instrument_bars(df: pl.DataFrame, *extra: str) -> dict:
    """Sorted columns for exit walks, with one set of views per instrument."""
    names = {"date_epoch": "epochs", "scanner_config_ids": "scanner_config_ids"}
    columns = ["date_epoch", "close", "open", *extra]
    bars = {}
    for (instrument,), group in df.group_by("instrument", maintain_order=True):
        group = group.select(columns).sort("date_epoch")
        bars[instrument] = {
            names.get(name, name + "s"): numeric_column(group[name])
            for name in columns
        }
    return bars


def epoch_index(epochs, epoch):
    """Like list.index on an ascending epoch column, including the first match on ties."""
    index = bisect_left(epochs, epoch)
    if index == len(epochs) or epochs[index] != epoch:
        raise ValueError(f"No bar at {epoch}")
    return index


def sanitize_orders(df_orders: pl.DataFrame, min_entry_price: float = 0.10,
                     max_return_mult: float = 5.0,
                     diagnostic_threshold: float = 20.0) -> pl.DataFrame:
    """Remove bad orders caused by data quality issues (splits, zero prices, etc).

    Applied in pipeline after signal generation, before simulation.

    Filters:
        1. entry_price <= min_entry_price (sub-penny, zero, or near-zero)
        2. exit_price <= 0
        3. Per-trade return > max_return_mult (caps exit_price; catches reverse splits,
           price unit mismatches, and other data errors)

    Args:
        df_orders: DataFrame with entry_price, exit_price columns.
        min_entry_price: Minimum valid entry price (default $0.10).
        max_return_mult: Maximum allowed exit/entry ratio (default 5.0 = 500%).
        diagnostic_threshold: If > 0, log the count of orders that would
            exceed this ratio without dropping them. Surfaces suspicious
            orders when the cap is permissive (e.g. 999x). Pass 0 to
            disable. Default 20.0 (2000%).

    Returns:
        Sanitized DataFrame with bad rows removed and extreme exits capped.
    """
    if df_orders.is_empty():
        return df_orders

    before = df_orders.height

    # Filter out zero / near-zero entry prices
    df_orders = df_orders.filter(pl.col("entry_price") > min_entry_price)

    # Filter out zero / negative exit prices
    df_orders = df_orders.filter(pl.col("exit_price") > 0)

    # Count pre-cap so the log reflects raw signal-gen output, not the
    # post-cap state.
    diag_count = 0
    if diagnostic_threshold and diagnostic_threshold > 0:
        diag_count = int(
            df_orders.filter(
                pl.col("exit_price") > pl.col("entry_price") * diagnostic_threshold
            ).height
        )

    # Cap extreme returns (reverse splits, data errors)
    max_exit = pl.col("entry_price") * max_return_mult
    df_orders = df_orders.with_columns(
        pl.when(pl.col("exit_price") > max_exit)
        .then(max_exit)
        .otherwise(pl.col("exit_price"))
        .alias("exit_price")
    )

    removed = before - df_orders.height
    if removed > 0:
        print(f"  Sanitized: removed {removed} bad orders ({removed/before*100:.1f}%), "
              f"capped returns at {max_return_mult:.0f}x")
    if diag_count > 0:
        print(
            f"  Sanitize diagnostic: {diag_count} orders exceed "
            f"{diagnostic_threshold:.0f}x return (current cap: "
            f"{max_return_mult:.0f}x — not dropped). Review for data quality."
        )

    return df_orders


def rank_by_momentum(candidates: pl.DataFrame) -> pl.DataFrame:
    """Highest trailing return first, with ties in instrument order."""
    return candidates.sort(["momentum_return", "instrument"], descending=[True, False])


def rank_by_score(scores: dict[str, float]) -> list[str]:
    """Highest score first, with ties in instrument order."""
    return sorted(scores, key=lambda inst: (-scores[inst], inst))


def run_scanner(context: dict, df_tick_data: pl.DataFrame) -> tuple[dict[int, set], pl.DataFrame]:
    """Run the standard scanner phase: liquidity + price filter, return tagged df.

    This is the shared scanner used by all dip-buy / momentum / breakout generators.
    Skips fill_missing_dates / backfill_close / n_day_gain (use apply_liquidity_filter
    for strategies that need those).

    Returns:
        (shortlist_tracker, df_trimmed)
        - shortlist_tracker: {scanner_config_id: set(uid_strings)}
        - df_trimmed: df filtered to start_epoch with scanner_config_ids column
    """
    shortlist, scanned = _scan(context, df_tick_data)
    return {key: set(uids) for key, uids in shortlist.items()}, scanned


def scanned_bars(context: dict, df_tick_data: pl.DataFrame) -> pl.DataFrame:
    """Catalog strategies only need the tags, so don't materialize Python UID sets."""
    return _scan(context, df_tick_data)[1].drop("uid")


def _scan(context, df_tick_data):
    import time as _time

    t0 = _time.time()
    df = df_tick_data.clone()
    start_epoch = context.get("start_epoch", context["static_config"]["start_epoch"])

    # min_real_history_days (IPO-age experiment, 2026-07-05): when > 0, rows
    # are scanner-eligible only once the instrument has >= that many CALENDAR
    # days of real history in the loaded frame. first_real_epoch is derived
    # from the raw provider rows (this path has no calendar grid / backfill,
    # so the first bar is a faithful listing proxy on nse_charting; on
    # bhavcopy renames masquerade as young listings — interpret accordingly).
    # Left-edge exemption: an instrument whose first bar falls within 7 days
    # of the loaded window's start predates the window (listing date unknown)
    # and is treated as mature. Sweeping different values in one run is
    # disallowed: entry/regime state is computed from the UNION-tagged
    # universe before per-config order intersection, so arms would leak into
    # each other — run separate configs instead.
    _age_values = {
        sc.get("min_real_history_days", 0)
        for sc in get_scanner_config_iterator(context)
    }
    if len(_age_values) > 1:
        raise ValueError(
            f"min_real_history_days must not be swept within one run "
            f"(got {sorted(_age_values)}); use one config file per value."
        )
    min_age_days = _age_values.pop() if _age_values else 0
    age_df = None
    data_min_epoch = None
    if min_age_days > 0:
        prefetch_days = context["static_config"].get("prefetch_days", 400)
        if min_age_days > prefetch_days - 7:
            raise ValueError(
                f"min_real_history_days={min_age_days} must be <= "
                f"prefetch_days-7={prefetch_days - 7}, else left-edge "
                f"instruments (unknown listing date) and true young listings "
                f"are indistinguishable."
            )
        data_min_epoch = df["date_epoch"].min()
        age_df = df.group_by("instrument", maintain_order=True).agg(
            pl.col("date_epoch").min().alias("first_real_epoch")
        )

    shortlist_tracker = {}
    for scanner_config in get_scanner_config_iterator(context):
        df_scan = df.clone()

        filter_exprs = []
        for instrument in scanner_config["instruments"]:
            if instrument["symbols"]:
                filter_exprs.append(
                    (pl.col("exchange") == instrument["exchange"])
                    & (pl.col("symbol").is_in(instrument["symbols"]))
                )
            else:
                filter_exprs.append(pl.col("exchange") == instrument["exchange"])
        if filter_exprs:
            combined = filter_exprs[0]
            for expr in filter_exprs[1:]:
                combined = combined | expr
            df_scan = df_scan.filter(combined)

        atc = scanner_config["avg_day_transaction_threshold"]
        df_scan = df_scan.with_columns(
            (pl.col("volume") * pl.col("average_price")).alias("avg_txn_turnover")
        )
        df_scan = df_scan.sort(["instrument", "date_epoch"]).with_columns(
            pl.col("avg_txn_turnover")
            .rolling_mean(window_size=atc["period"], min_samples=1)
            .over("instrument")
            .alias("avg_txn_turnover")
        )
        df_scan = df_scan.drop_nulls()
        df_scan = df_scan.filter(pl.col("close") > scanner_config["price_threshold"])
        df_scan = df_scan.filter(pl.col("avg_txn_turnover") > atc["threshold"])

        # scanner.apply_n_day_gain (2026-10-09, default OFF): run_scanner has always
        # skipped the n_day_gain filter that the pandas original applied
        # unconditionally in scanner_step/process_step.py:100. That omission has two
        # effects, not one: it drops the momentum requirement (gain > threshold), AND
        # it removes an implicit AGE FLOOR, because `shifted_close` is null for an
        # instrument's first n-1 bars and the original dropped those rows -- so a name
        # with fewer than `n` bars could never be scanned at all. Combined with the
        # nulls-first ranking regression, that is why the port's book filled with
        # recent listings the original could not have bought.
        # Default OFF because run_scanner is shared by every dip-buy / momentum /
        # breakout generator and turning it on changes all of them; opt in per config.
        if scanner_config.get("apply_n_day_gain"):
            ngc = scanner_config["n_day_gain_threshold"]
            df_scan = df_scan.with_columns(
                pl.col("close").shift(ngc["n"] - 1).over("instrument").alias("_shifted_close")
            )
            df_scan = df_scan.with_columns(
                ((pl.col("close") - pl.col("_shifted_close")) * 100.0
                 / pl.col("_shifted_close")).alias("_gain")
            )
            # drop_nulls BEFORE the comparison, matching the original: this is the
            # step that enforces the age floor.
            df_scan = df_scan.drop_nulls(subset=["_gain"])
            df_scan = df_scan.filter(pl.col("_gain") > ngc["threshold"])
            df_scan = df_scan.drop(["_shifted_close", "_gain"])

        if min_age_days > 0:
            df_scan = df_scan.join(age_df, on="instrument", how="left")
            df_scan = df_scan.filter(
                (pl.col("first_real_epoch") <= data_min_epoch + 7 * 86400)
                | ((pl.col("date_epoch") - pl.col("first_real_epoch"))
                   >= min_age_days * 86400)
            )

        uid_series = df_scan.select(
            (pl.col("instrument").cast(pl.Utf8) + pl.lit(":") + pl.col("date_epoch").cast(pl.Utf8)).alias("uid")
        )["uid"]
        shortlist_tracker[scanner_config["id"]] = uid_series

    df_trimmed = df.filter(pl.col("date_epoch") >= start_epoch).drop_nulls()
    df_trimmed = df_trimmed.with_columns(
        (pl.col("instrument").cast(pl.Utf8) + pl.lit(":") + pl.col("date_epoch").cast(pl.Utf8)).alias("uid")
    )
    df_trimmed = create_scanner_signals(df_trimmed, shortlist_tracker)

    elapsed = round(_time.time() - t0, 2)
    print(f"  Scanner: {elapsed}s, {df_trimmed.height} rows")

    return shortlist_tracker, df_trimmed


def exit_bars(group: pl.DataFrame) -> dict:
    """Aligned prices for an exit walk on one instrument sorted by date."""
    return {
        "epochs": group["date_epoch"].to_list(),
        "closes": group["close"].to_list(),
        "opens": group["open"].to_list(),
    }


def exit_fill_param(exit_cfg: dict) -> dict:
    """exit_fill for a generator whose close-triggered exits can fill at the next open; config_loader
    derives exit_before_entry's default from it."""
    return {"exit_fill": exit_cfg.get("exit_fill", [NEXT_OPEN])}


def fill_opens(exit_config: dict, opens: list):
    """The opens an exit walk fills at, or None to fill at the trigger close."""
    return opens if exit_config["exit_fill"] == NEXT_OPEN else None


def fill_exit_bar(bars: dict, exit_config: dict, j: int) -> tuple:
    """Fill a custom walk's trigger, or its last close if the walk ran to the end."""
    opens = fill_opens(exit_config, bars["opens"])
    return fill_at_with_close_flag(bars["epochs"], bars["closes"], opens, j)


def fill_at_with_close_flag(epochs, closes, opens, j, keep_close_on=None):
    """(epoch, price, exit_at_close) of an exit decided at bar j's close.

    Fills at the next bar's open (exit_at_close=False) when opens are given, that bar exists with
    a finite open above 0 and bar j isn't keep_close_on (the order's planned exit day, whose close
    is its exit either way); else bar j's close (exit_at_close=True).
    """
    if opens is not None and epochs[j] != keep_close_on and j + 1 < len(epochs):
        nxt = opens[j + 1]
        if nxt is not None and math.isfinite(nxt) and nxt > 0:
            return epochs[j + 1], nxt, False
    return epochs[j], closes[j], True


def fill_at(epochs, closes, opens, j, keep_close_on=None):
    """(epoch, price) of an exit decided at bar j's close.

    The next bar's open when opens are given, that bar exists with a finite open above 0 and bar j
    isn't keep_close_on (the order's planned exit day, whose close is its exit either way); else
    bar j's close.
    """
    ep, px, _ = fill_at_with_close_flag(epochs, closes, opens, j, keep_close_on=keep_close_on)
    return ep, px


def hold_to_rebalance(epochs, closes, opens, first_idx, exit_date, entry_price, stop_loss_pct,
                      *, return_at_close=False):
    """(epoch, price) a position held from bar first_idx exits at: its stop, or the close of exit_date, the
    next rebalance. A close at or below entry_price * (1 - stop_loss_pct) stops it when stop_loss_pct > 0,
    filled through fill_at. A missing exit_date bar exits at the last close before it; (None, None) when
    there is none.

    When return_at_close is True, returns (epoch, price, exit_at_close).
    """
    stop_price = entry_price * (1 - stop_loss_pct) if stop_loss_pct > 0 else 0
    for j in range(first_idx, len(epochs)):
        if epochs[j] > exit_date:
            break
        c = closes[j]
        if c is None:
            continue
        if stop_price > 0 and c <= stop_price:
            ep, px, at_close = fill_at_with_close_flag(epochs, closes, opens, j, keep_close_on=exit_date)
            return (ep, px, at_close) if return_at_close else (ep, px)
        if epochs[j] == exit_date:
            return (exit_date, c, True) if return_at_close else (exit_date, c)
    for j in range(len(epochs) - 1, -1, -1):
        if epochs[j] <= exit_date and closes[j] is not None:
            return (epochs[j], closes[j], True) if return_at_close else (epochs[j], closes[j])
    return (None, None, False) if return_at_close else (None, None)


def walk_forward_exit(
    epochs: list, closes: list, start_idx: int,
    entry_epoch: int, entry_price: float, peak_price: float,
    trailing_stop_fraction: float, max_hold_days: int,
    *,
    require_peak_recovery: bool,
    opens: list = None,
    bull_epochs: set = None,
    return_at_close: bool = False,
) -> tuple:
    """Walk forward from entry to find exit via TSL (with optional peak recovery gate).

    Signal is evaluated at close[T]. If opens is provided, exit at open[T+1]
    (MOC execution matching standalone behavior). Otherwise exit at close[T].

    Args:
        epochs: list of date_epoch values for the instrument
        closes: list of close prices for the instrument
        start_idx: index in epochs/closes where entry_epoch lives
        entry_epoch: entry date epoch
        entry_price: entry price
        peak_price: rolling peak price at entry (target for recovery)
        trailing_stop_fraction: trailing stop-loss as a FRACTION (0.05 = 5%,
            0 = no TSL / peak-recovery-only mode). Explicitly NOT a percent —
            passing 5.0 would silently disable TSL (WFE-1 footgun noted in
            code review 2026-04-21). `engine.exits.trailing_stop` uses
            percent units; keep the two conventions distinguishable at the
            parameter name level.
        max_hold_days: max holding period in calendar days (0 = no limit)
        require_peak_recovery: keyword-only, REQUIRED.
            True  — TSL only activates after price recovers to peak_price.
                    Correct for dip-buy strategies (entry is below peak).
            False — TSL is active from entry.
                    Correct for breakout/momentum strategies (entry IS at peak).
            Audit P0 #10: pre-fix, this had a default of True, and breakout
            signals silently inherited dip-buy semantics. Making it mandatory
            forces each signal to make the choice explicit.
        opens: optional list of open prices; if provided, exit at next-day open
        bull_epochs: days to keep holding, including days with no regime reading

    Returns:
        (exit_epoch, exit_price) or (None, None) if no exit found and no data remains.
        When return_at_close is True, returns (exit_epoch, exit_price, exit_at_close)
        or (None, None, False).
    """
    # Runtime guard: trailing_stop_fraction MUST be a fraction (0 <= f <= 1).
    # Historical WFE-1 footgun: passing 5.0 ("5 percent") computes
    # `trail_high * (1 - 5.0) = -4 * trail_high`, which the `c <= ...` test
    # never satisfies for positive c — silently disabling TSL. Raise instead.
    if trailing_stop_fraction < 0 or trailing_stop_fraction > 1:
        raise ValueError(
            f"trailing_stop_fraction must be in [0, 1] (e.g. 0.05 for 5%); "
            f"got {trailing_stop_fraction}. If you have a percent value, "
            f"divide by 100 at the call site."
        )

    def _exit_at(j):
        ep, px, at_close = fill_at_with_close_flag(epochs, closes, opens, j)
        return (ep, px, at_close) if return_at_close else (ep, px)

    trail_high = entry_price

    if trailing_stop_fraction == 0:
        for j in range(start_idx, len(epochs)):
            c = closes[j]
            if c is None:
                continue
            hold_days = (epochs[j] - entry_epoch) / 86400
            if max_hold_days > 0 and hold_days >= max_hold_days:
                return _exit_at(j)
            if bull_epochs is not None and epochs[j] not in bull_epochs:
                return _exit_at(j)
            if c >= peak_price:
                return _exit_at(j)
    else:
        reached_peak = not require_peak_recovery  # If no gate, TSL active immediately
        for j in range(start_idx, len(epochs)):
            c = closes[j]
            if c is None:
                continue
            if c > trail_high:
                trail_high = c
            hold_days = (epochs[j] - entry_epoch) / 86400
            if max_hold_days > 0 and hold_days >= max_hold_days:
                return _exit_at(j)
            if bull_epochs is not None and epochs[j] not in bull_epochs:
                return _exit_at(j)
            if c >= peak_price:
                reached_peak = True
            if reached_peak and c <= trail_high * (1 - trailing_stop_fraction):
                return _exit_at(j)

    # No exit trigger found - exit at last available bar
    if len(epochs) > start_idx:
        return (epochs[-1], closes[-1], True) if return_at_close else (epochs[-1], closes[-1])

    return (None, None, False) if return_at_close else (None, None)


def compute_direction_score(df_tick_data: pl.DataFrame, n_day_ma: int = 3) -> dict:
    """Compute market breadth direction score per epoch.

    For each date, calculates what fraction of instruments have close > N-day MA.
    Returns dict mapping epoch -> direction_score (0.0 to 1.0).
    Matches ATO_Simulator's direction_score filter logic.

    Args:
        df_tick_data: Full tick data (all instruments)
        n_day_ma: Moving average period (default 3, matching ATO config)

    Returns:
        dict of {epoch: float} where float is fraction of instruments in uptrend
    """
    df = df_tick_data.select(["instrument", "date_epoch", "close"]).sort(
        ["instrument", "date_epoch"]
    )

    # N-day MA per instrument
    df = df.with_columns(
        pl.col("close")
        .rolling_mean(window_size=n_day_ma, min_samples=1)
        .over("instrument")
        .alias("n_day_ma")
    )

    # Uptrend flag: 1 if close > MA, else 0
    df = df.with_columns(
        pl.when(pl.col("close") > pl.col("n_day_ma"))
        .then(1.0)
        .otherwise(0.0)
        .alias("uptrend")
    )

    # Aggregate: mean uptrend across all instruments per date
    direction_scores = (
        df.group_by("date_epoch", maintain_order=True)
        .agg(pl.col("uptrend").mean().alias("direction_score"))
        .sort("date_epoch")
    )

    return dict(
        zip(
            direction_scores["date_epoch"].to_list(),
            direction_scores["direction_score"].to_list(),
        )
    )


def compute_rsi(series: pl.Expr, period: int) -> pl.Expr:
    """Compute RSI using exponential moving average of gains/losses."""
    delta = series.diff()
    gain = pl.when(delta > 0).then(delta).otherwise(0.0)
    loss = pl.when(delta < 0).then(-delta).otherwise(0.0)
    avg_gain = gain.ewm_mean(span=period, adjust=False, min_samples=period)
    avg_loss = loss.ewm_mean(span=period, adjust=False, min_samples=period)
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


@dataclass(frozen=True)
class Regime:
    """Only a bullish reading admits an entry. An unknown reading can't trigger a sale."""

    bullish: set[int] | None
    unknown: set[int]

    @property
    def hold_epochs(self) -> set[int] | None:
        return None if self.bullish is None else self.bullish | self.unknown

    def with_internal(self, internal: set[int]):
        # A bearish internal reading is decisive even if the external bar is missing.
        return Regime(combine_regimes(self.bullish, internal), self.unknown & internal)


def combine_regimes(external: set[int] | None, internal: set[int]) -> set[int]:
    """None disables the external filter. An empty set blocks every entry."""
    return internal if external is None else external & internal


def _external_regime(df, instrument, period, *, start_epoch) -> Regime:
    if not instrument or period <= 0:
        return Regime(None, set())

    # A bad close costs one reading, not the next full window of averages.
    close = pl.col("close")
    regime = df.filter(pl.col("instrument") == instrument, close.is_finite(), close > 0).sort("date_epoch")
    if regime.is_empty() or (start_epoch is not None and regime["date_epoch"][-1] < start_epoch):
        warn("regime_instrument_missing")
        raise DataFetchError(f"no usable prices for regime instrument {instrument} in the run window")

    average = close.rolling_mean(window_size=period, min_samples=period)
    ready = regime.with_columns(average.alias("regime_sma")).drop_nulls("regime_sma")
    bullish = set(ready.filter(close > pl.col("regime_sma"))["date_epoch"])
    unknown = set(df["date_epoch"].drop_nulls().unique()) - set(ready["date_epoch"])
    if start_epoch is not None:
        missing = {epoch for epoch in unknown if epoch >= start_epoch}
        if missing:
            warn("regime_sessions_missing", len(missing & sessions_of(df)))

    total = ready.height
    pct = len(bullish) / total * 100 if total > 0 else 0
    print(f"  Regime filter: {instrument} > SMA({period}), "
          f"{len(bullish)}/{total} days bullish ({pct:.0f}%)")
    return Regime(bullish, unknown)


def regime_lookup(df, start_epoch):
    """Cache each instrument and period once per generator run, including across entry and exit."""
    return cache(partial(_external_regime, df, start_epoch=start_epoch))


def build_regime_filter(df, instrument, period, *, start_epoch=None, exit_only=False):
    """Return bullish days for entries, or None when disabled. An empty set blocks every entry.

    For an exit walk, exit_only includes unknown days among the days to keep holding.
    """
    regime = _external_regime(df, instrument, period, start_epoch=start_epoch)
    return regime.hold_epochs if exit_only else regime.bullish


# ---------------------------------------------------------------------------
# Fundamental data utilities (shared by dip-buy / breakout strategies)
# ---------------------------------------------------------------------------

def fundamentals_lag(context):
    """Days after a fiscal period's end before a screen may use its figures (config_loader sets and checks it)."""
    return context["static_config"]["fundamentals_lag_days"]


@reading("the fundamentals query")
def fetch_fundamentals(exchanges):
    """Fetch FY fundamental ratios from fmp.financial_ratios.

    Returns dict[bare_symbol, list[{epoch, roe, de, pe}]] sorted by epoch.
    """
    from lib.cr_client import CetaResearch

    cr = CetaResearch()

    suffix_filters = []
    suffixes = []
    for exchange in exchanges:
        if exchange == "NSE":
            suffix_filters.append("symbol LIKE '%.NS'")
            suffixes.append(".NS")
        elif exchange == "US":
            suffix_filters.append(
                "symbol NOT LIKE '%.%' AND symbol NOT LIKE '%-%'"
            )

    if not suffix_filters:
        return {}

    where_clause = " OR ".join(f"({f})" for f in suffix_filters)
    sql = f"""
    SELECT symbol, CAST(dateEpoch AS BIGINT) AS dateEpoch,
           netIncomePerShare, shareholdersEquityPerShare,
           debtToEquityRatio, priceToEarningsRatio
    FROM fmp.financial_ratios
    WHERE ({where_clause})
      AND period = 'FY'
      AND shareholdersEquityPerShare IS NOT NULL
      AND shareholdersEquityPerShare > 0
    ORDER BY symbol, dateEpoch
    """

    print("  Fetching fundamental ratios (FY)...")
    results = cr.query(
        sql, timeout=600, limit=10000000, verbose=False,
        memory_mb=16384, threads=6,
    )

    if not results:
        print("  WARNING: No fundamental data fetched")
        return {}

    fundamentals = {}
    for r in results:
        sym = r["symbol"]
        for suffix in suffixes:
            if sym.endswith(suffix):
                sym = sym[: -len(suffix)]
                break

        epoch = int(r.get("dateEpoch") or 0)
        if epoch <= 0:
            continue

        ni = r.get("netIncomePerShare")
        eq = r.get("shareholdersEquityPerShare")
        roe = (
            (float(ni) / float(eq) * 100)
            if (ni is not None and eq and float(eq) > 0)
            else None
        )
        de = r.get("debtToEquityRatio")
        pe = r.get("priceToEarningsRatio")

        if sym not in fundamentals:
            fundamentals[sym] = []
        fundamentals[sym].append({
            "epoch": epoch,
            "roe": roe,
            "de": float(de) if de is not None else None,
            "pe": float(pe) if pe is not None else None,
        })

    for sym in fundamentals:
        fundamentals[sym].sort(key=lambda x: x["epoch"])

    print(
        f"  Loaded fundamentals for {len(fundamentals)} symbols, "
        f"{sum(len(v) for v in fundamentals.values())} data points"
    )
    return fundamentals


def get_fundamental_at(fundamentals, symbol, epoch, *, lag_days):
    """Get latest fundamental data available before lag-adjusted epoch."""
    records = fundamentals.get(symbol)
    if not records:
        return None
    lag_epoch = epoch - lag_days * 86400
    best = None
    for rec in records:
        if rec["epoch"] <= lag_epoch:
            best = rec
        else:
            break
    return best


def passes_fundamental_filter(
    fundamentals, symbol, epoch, roe_threshold, pe_threshold, de_threshold,
    missing_mode, *, lag_days,
):
    """Check if a stock passes fundamental filters at a given epoch."""
    if roe_threshold <= 0 and pe_threshold <= 0 and de_threshold <= 0:
        return True

    fund = get_fundamental_at(fundamentals, symbol, epoch, lag_days=lag_days)
    if fund is None:
        return missing_mode != "skip"

    if roe_threshold > 0:
        roe = fund.get("roe")
        if roe is not None and roe < roe_threshold:
            return False

    if de_threshold > 0:
        de = fund.get("de")
        if de is not None and de > de_threshold:
            return False

    if pe_threshold > 0:
        pe = fund.get("pe")
        if pe is not None and (pe <= 0 or pe > pe_threshold):
            return False

    return True


EMPTY_ORDERS_SCHEMA = {
    "instrument": pl.Utf8,
    "entry_epoch": pl.Float64,
    "exit_epoch": pl.Float64,
    "entry_price": pl.Float64,
    "exit_price": pl.Float64,
    "entry_volume": pl.Float64,
    "exit_volume": pl.Float64,
    "scanner_config_ids": pl.Utf8,
    "entry_config_ids": pl.Utf8,
    "exit_config_ids": pl.Utf8,
}

ORDER_COLUMNS = [
    "instrument", "entry_epoch", "exit_epoch",
    "entry_price", "exit_price", "entry_volume", "exit_volume",
    "scanner_config_ids", "entry_config_ids", "exit_config_ids",
]

EXIT_ORDERS_SCHEMA = {**EMPTY_ORDERS_SCHEMA, "exit_reason": pl.String, "exit_at_close": pl.Boolean}


def empty_orders() -> pl.DataFrame:
    """Return an empty DataFrame with the standard order schema."""
    return pl.DataFrame(schema=EMPTY_ORDERS_SCHEMA)


def validate_orders(df_orders: pl.DataFrame, strategy_type: str) -> None:
    """Validate that generate_orders() output has required columns.

    Raises ValueError with a clear message if columns are missing,
    so bugs in signal generators surface immediately instead of causing
    cryptic errors deep in the simulator.
    """
    missing = [col for col in ORDER_COLUMNS if col not in df_orders.columns]
    if missing:
        raise ValueError(
            f"{strategy_type}.generate_orders() output missing columns: {', '.join(missing)}. "
            f"Required: {ORDER_COLUMNS}"
        )


class OrderBuffer:
    """Keep only one batch of Python values while accumulating Polars order columns."""

    BATCH_SIZE = 8192

    def __init__(self, schema=None):
        self._schema = schema
        self._columns = {}
        self._batches = []
        self._count = 0

    def __len__(self):
        return self._count

    def append(self, row):
        if not self._columns:
            self._columns = {name: [] for name in (self._schema or row)}
        for name, column in self._columns.items():
            column.append(row[name])
        self._count += 1
        if self._count % self.BATCH_SIZE == 0:
            self._flush()

    def _flush(self):
        if self._columns:
            self._batches.append(pl.DataFrame(self._columns, schema=self._schema, strict=False))
            self._columns = {}

    def finish(self):
        self._flush()
        if not self._batches:
            return pl.DataFrame(schema=self._schema or EMPTY_ORDERS_SCHEMA)
        # A nullable column may be entirely null in one batch.
        batches, self._batches = self._batches, []
        return pl.concat(batches, how="vertical_relaxed", rechunk=False)


def finalize_orders(all_order_rows: list[dict] | OrderBuffer, elapsed: float) -> pl.DataFrame:
    """Convert order rows to sorted DataFrame, or return empty if none."""
    if not all_order_rows:
        print(f"  Signal gen: {elapsed}s, 0 orders")
        return empty_orders()

    df_orders = all_order_rows.finish() if isinstance(all_order_rows, OrderBuffer) else pl.DataFrame(all_order_rows)
    # Select standard columns plus any extra columns present (e.g. dip_pct for ranking)
    cols = [c for c in ORDER_COLUMNS if c in df_orders.columns]
    extra_cols = [c for c in df_orders.columns if c not in ORDER_COLUMNS]
    df_orders = df_orders.select(cols + extra_cols).sort(["instrument", "entry_epoch", "exit_epoch"])
    print(f"  Signal gen: {elapsed}s, {df_orders.height} orders")
    return df_orders


def apply_liquidity_filter(df_tick_data: pl.DataFrame, context: dict) -> pl.DataFrame:
    """Apply scanner-phase liquidity/price filters and tag scanner_config_ids.

    Runs the standard scanner logic: exchange/symbol filter, rolling avg turnover,
    n-day gain, price threshold. Returns DataFrame with scanner_config_ids column.
    """
    df_tick_data = fill_missing_dates(df_tick_data)
    df_tick_data = backfill_close(df_tick_data)
    shortlist_tracker = {}

    for scanner_config in get_scanner_config_iterator(context):
        df = df_tick_data.clone()

        # Exchange/symbol filter
        filter_exprs = []
        for instrument in scanner_config["instruments"]:
            if instrument["symbols"]:
                filter_exprs.append(
                    (pl.col("exchange") == instrument["exchange"])
                    & (pl.col("symbol").is_in(instrument["symbols"]))
                )
            else:
                filter_exprs.append(pl.col("exchange") == instrument["exchange"])

        if filter_exprs:
            combined = filter_exprs[0]
            for expr in filter_exprs[1:]:
                combined = combined | expr
            df = df.filter(combined)

        # Rolling avg turnover
        atc = scanner_config["avg_day_transaction_threshold"]
        df = df.with_columns(
            (pl.col("volume") * pl.col("average_price")).alias("avg_txn_turnover")
        )
        df = df.sort(["instrument", "date_epoch"]).with_columns(
            pl.col("avg_txn_turnover")
            .rolling_mean(window_size=atc["period"], min_samples=1)
            .over("instrument")
            .alias("avg_txn_turnover")
        )

        # N-day gain
        ngc = scanner_config["n_day_gain_threshold"]
        df = df.with_columns(
            pl.col("close").shift(ngc["n"] - 1).over("instrument").alias("shifted_close")
        )
        df = df.with_columns(
            ((pl.col("close") - pl.col("shifted_close")) * 100.0 / pl.col("shifted_close")).alias("gain")
        )

        df = df.drop_nulls()
        df = df.filter(pl.col("close") > scanner_config["price_threshold"])
        df = df.filter(pl.col("avg_txn_turnover") > atc["threshold"])
        df = df.filter(pl.col("gain") > ngc["threshold"])

        uid_series = df.select(
            (pl.col("instrument").cast(pl.Utf8) + pl.lit(":") + pl.col("date_epoch").cast(pl.Utf8)).alias("uid")
        )["uid"]
        shortlist_tracker[scanner_config["id"]] = uid_series

    # Trim prefetch, add UIDs, tag scanner signals
    start_epoch = context.get("start_epoch", context["static_config"]["start_epoch"])
    df_tick_data = df_tick_data.filter(pl.col("date_epoch") >= start_epoch)
    df_tick_data = df_tick_data.drop_nulls()
    df_tick_data = df_tick_data.with_columns(
        (pl.col("instrument").cast(pl.Utf8) + pl.lit(":") + pl.col("date_epoch").cast(pl.Utf8)).alias("uid")
    )

    return create_scanner_signals(df_tick_data, shortlist_tracker)
