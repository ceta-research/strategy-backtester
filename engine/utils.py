"""Utility functions for the simulation engine.

Ported from ATO_Simulator/simulator/steps/simulate_step/util.py (lines 1-230).
Only the functions needed for in-memory pipeline are included.
"""

import bisect
from collections import defaultdict
from collections.abc import Mapping
from typing import Dict, Set, Tuple

import numpy as np
import polars as pl

from engine.calendar import ExchangeCalendar, provider_clock_shift, try_get_calendar
from engine.constants import SECONDS_IN_ONE_DAY


def numeric_column(series: pl.Series):
    """Read native Python numbers without boxing a whole column. Keep nulls distinct from NaN."""
    if series.null_count() or not (series.dtype.is_integer() or series.dtype.is_float()):
        return series
    return memoryview(series.to_numpy())


def config_masks(df: pl.DataFrame) -> tuple[dict[int, pl.Series], ...]:
    """One bit per order per config. Split shared tags once per distinct string."""
    maps = []
    for name in ("scanner_config_ids", "entry_config_ids", "exit_config_ids"):
        tags = df[name].cast(pl.String)
        by_id = defaultdict(list)
        for tag in tags.unique():
            for value in tag.split(","):
                if value:
                    # Select every tier here. OrderKey still sees the full tier suffix.
                    if name == "entry_config_ids":
                        value = value.partition("_t")[0]
                    by_id[int(value)].append(tag)
        maps.append({key: tags.is_in(values) for key, values in by_id.items()})
    return tuple(maps)


def create_config_df_loc_lookup(
    df: pl.DataFrame,
) -> Tuple[Dict[int, Set[int]], Dict[int, Set[int]], Dict[int, Set[int]]]:
    """Row sets for callers of the original lookup API. Sweeps use the masks directly."""
    return tuple(defaultdict(set, {k: set(mask.arg_true()) for k, mask in masks.items()})
                 for masks in config_masks(df))


class _DayStats(Mapping):
    """Read one day's instrument values from shared arrays only when requested."""

    def __init__(self, epoch, instruments):
        self.epoch = epoch
        self.instruments = instruments

    def __getitem__(self, instrument):
        epochs, rows, closes, turnover = self.instruments[instrument]
        i = bisect.bisect_left(epochs, self.epoch)
        if i == len(epochs) or epochs[i] != self.epoch:
            raise KeyError(instrument)
        row = rows[i]
        return {"close": closes[row], "avg_txn": turnover[row]}

    def __iter__(self):
        return (name for name in self.instruments if name in self)

    def __len__(self):
        return sum(1 for _ in self)


def _fill_index(epochs, sessions):
    """Map each real or filled date to its source row. Never fill through a null by value."""
    start, end = int(epochs[0]), int(epochs[-1])
    if sessions is None:
        grid = np.arange(start, end + SECONDS_IN_ONE_DAY, SECONDS_IN_ONE_DAY)
    else:
        grid = sessions[bisect.bisect_left(sessions, start):bisect.bisect_right(sessions, end)]

    # Only observations on the grid seed a fill. Keep off-grid observations on their own dates.
    dates = np.union1d(epochs, grid)
    rows = np.searchsorted(epochs, dates, side="right") - 1
    observed = epochs[rows] == dates
    seeds = observed & np.isin(dates, grid, assume_unique=True)
    fills = np.maximum.accumulate(np.where(seeds, rows, -1))
    rows = np.where(observed, rows, fills)
    valid = rows >= 0
    return memoryview(dates[valid]), memoryview(rows[valid].astype(np.int32))


def create_epoch_wise_instrument_stats(
    df_tick_data: pl.DataFrame,
    *,
    exchange: str | None = None,
    calendar: ExchangeCalendar | None = None,
    provider: str | None = None,
    clock_shift: int | None = None,
) -> dict:
    """Build {epoch: {instrument: {close, avg_txn}}} lookup with forward-fill.

    Used by simulator for MTM and by ranking for instrument scores. When `calendar`
    or a registered `exchange` is provided, forward-fill spans only that exchange's
    trading days from the shared calendar (honoring provider `clock_shift`, such as
    `-86400` for `bhavcopy`) instead of every UTC calendar day.
    """
    cal = calendar if calendar is not None else try_get_calendar(exchange)
    if df_tick_data.is_empty():
        return {}
    ticks = df_tick_data.select(
        "instrument", "date_epoch", "close", (pl.col("volume") * pl.col("average_price")).alias("avg_txn")
    ).sort(["instrument", "date_epoch"]).with_columns(
        pl.col("avg_txn").rolling_mean(window_size=30, min_samples=1).over("instrument")
    )

    sessions = None
    if cal is not None:
        shift = provider_clock_shift(provider) if clock_shift is None else clock_shift
        dates = ticks["date_epoch"]
        sessions = np.asarray(cal.trading_day_epochs(dates.min(), dates.max(), clock_shift=shift), dtype=np.int64)

    instruments = {}
    days = set()
    for (name,), group in ticks.group_by("instrument", maintain_order=True):
        epochs, rows = _fill_index(group["date_epoch"].to_numpy(), sessions)
        days.update(epochs)
        instruments[name] = (epochs, rows, numeric_column(group["close"]), numeric_column(group["avg_txn"]))
    return {day: _DayStats(day, instruments) for day in sorted(days)}
