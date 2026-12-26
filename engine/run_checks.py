"""Checks on the prices a run received, before any scanner or strategy filters them."""

import itertools
import math
import time

import polars as pl

from engine import benchmark
from engine.calendar import provider_clock_shift
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from lib.provenance import warn


def complete_days(df):
    """Count rows with no nulls per date, including dates with zero complete rows."""
    if df.is_empty():
        return pl.DataFrame(schema={"epoch": pl.Int64, "n": pl.UInt32})
    return (df.select(pl.col("date_epoch").alias("epoch"), pl.all_horizontal(pl.all().is_not_null()).alias("complete"))
              .drop_nulls("epoch").group_by("epoch", maintain_order=True).agg(pl.col("complete").sum().alias("n")))


def _split_days(counts):
    # A long stretch of zero counts can bring the rolling median down to zero.
    have = set(counts.filter(pl.col("n") > 0)["epoch"])
    sessions = have.intersection(benchmark.sessions(counts))
    return have, sessions, set(counts["epoch"]) - sessions


def sessions_of(df):
    _, sessions, _ = _split_days(complete_days(df))
    return sessions


def thin_days(df):
    _, _, thin = _split_days(complete_days(df))
    return thin


def _expected(provider, exchanges, start, end):
    if len(exchanges) == 1:
        sessions = benchmark.calendar_sessions(next(iter(exchanges)), start, end, provider)
        if sessions is not None:
            return sessions, benchmark.MAX_GAP

    shift = provider_clock_shift(provider)
    days = range(math.ceil((start - shift) / DAY), math.floor((end - shift) / DAY) + 1)
    return [day * DAY + shift for day in days if (day + 3) % 7 < 5], 2 * benchmark.MAX_GAP


def _check_gaps(expected, have, limit):
    for present, dates in itertools.groupby(expected, have.__contains__):
        if present:
            continue
        gap = list(dates)
        if len(gap) <= limit:
            continue
        if gap[0] == expected[0]:
            warn("prices_start_late", len(gap))
        elif gap[-1] == expected[-1]:
            warn("prices_end_early", len(gap))
        else:
            warn("prices_have_gaps", len(gap))


def check_prices(df, provider, exchanges, symbols, start, end, now=None):
    """Report absent symbols, thin days and long gaps in the requested window."""
    start = max(start, 0)
    if symbols:
        found = set()
        if not df.is_empty():
            window = df.select("date_epoch", "symbol").filter(pl.col("date_epoch").is_between(start, end))
            found = set(window["symbol"].unique())
        warn("symbols_missing", len(set(symbols) - found))

    have, _, thin = _split_days(complete_days(df))
    warn("thin_session", sum(epoch >= start for epoch in thin))
    until = min(end, time.time() if now is None else now)
    expected, limit = _expected(provider, exchanges, start, until)
    _check_gaps(expected, have, limit)
