"""Keep prices on trading days and check them before any scanner or strategy filters them."""

import itertools
import math
import time

import polars as pl

from engine import benchmark, errors
from engine.calendar import provider_clock_shift
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.data_provider import API_PROVIDERS
from lib.provenance import warn


def complete_days(df):
    """Count rows with no nulls per date, including dates with zero complete rows."""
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


def _exchange_days(df, symbols):
    """One row per exchange and date, with counts when the run fetched the whole exchange."""
    if symbols:
        return df.select("exchange", "date_epoch").unique(maintain_order=True)
    priced = pl.col("close").is_finite() & (pl.col("close") > 0)
    return (df.select("exchange", "date_epoch", priced.alias("priced"))
              .group_by("exchange", "date_epoch", maintain_order=True).agg(pl.col("priced").sum().alias("n")))


def _query_sessions(provider, exchange, start, end):
    with errors.reading("the session query"):
        sessions = benchmark.fetch_sessions(provider, exchange, start, end)
    if not sessions:
        raise errors.DataFetchError("the session query returned no sessions")
    return sessions


def keep_sessions(df, provider, data_provider, symbols, start, end):
    """Keep each exchange's bars on its sessions, judging listed symbols by the whole exchange."""
    api = isinstance(data_provider, API_PROVIDERS)
    if df.is_empty() or (symbols and not api):
        return df

    days = _exchange_days(df, symbols)
    filters = []
    for (exchange,), counts in days.group_by("exchange", maintain_order=True):
        if symbols:
            sessions = _query_sessions(provider, exchange, start, end)
        else:
            _, sessions, _ = _split_days(counts.drop_nulls("date_epoch").rename({"date_epoch": "epoch"}))
            if api:
                sessions = benchmark.open_days(sessions, provider, exchange)
        filters.append((pl.col("exchange") == exchange) & pl.col("date_epoch").is_in(sessions))

    keep = pl.any_horizontal(filters)
    kept_days = days.filter(keep)
    if kept_days.height == days.height:
        return df
    kept = df.filter(keep)
    n = days["date_epoch"].n_unique() - kept_days["date_epoch"].n_unique()
    print(f"  Trading days: left out {n} thin days ({df.height - kept.height} bars)")
    return kept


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
        priced = df.filter(pl.col("date_epoch").is_between(start, end), pl.col("close").is_finite(),
                           pl.col("close") > 0)
        warn("symbols_missing", len(set(symbols) - set(priced["symbol"].unique())))

    have, _, thin = _split_days(complete_days(df))
    warn("thin_session", sum(epoch >= start for epoch in thin))
    until = min(end, time.time() if now is None else now)
    expected, limit = _expected(provider, exchanges, start, until)
    _check_gaps(expected, have, limit)
