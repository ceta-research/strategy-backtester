"""A run's benchmark: one price series, kept to the run's sessions and read at its equity curve's points.

static.benchmark names it (config_loader.benchmark_ref): INDEX:<symbol> for an fmp index, read from
fmp.index_prices_daily with its name and currency from fmp.index_list, or <exchange>:<symbol> for a symbol
the run's own data provider holds, fetched as the run's legs are and with its raw splits back-adjusted
(charting_repairs).

Alignment. The curve's points are the simulator's days in the data provider's clock, plus the start anchor
(engine/pipeline.py). An index bar is stamped in that clock: 00:00 UTC on its trade date, a day earlier on
bhavcopy, which files each session at 18:30 UTC the day before and the provider floors that. An index bar
is kept only on the provider's sessions, the days it holds at least half its usual rows, which drops an
index's bars on exchange holidays and on days the provider missed. A symbol from the run's own provider is in
its clock already and is read as the legs read it. Each point takes the latest kept bar at or before it.

There is no benchmark, with a reason, when the series has no bar at or before the first point, misses more
than MAX_GAP sessions in a row (the last ones included), or is an index priced in another currency than the
run's exchange. Shorter gaps take the last close and are counted. A reason is fixed text, since a hosted
result reaches its user as is (lib/provenance.py), and a run never fails for its benchmark.
"""

import bisect
import datetime
import io
import re
from typing import NamedTuple

import polars as pl

from engine import charting_repairs
from engine.config_loader import benchmark_ref
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.data_provider import CRDataProvider, midnight
from lib.cr_client import CetaResearch

MAX_GAP = 5            # sessions in a row a series may miss before the run gets no benchmark
LOOKBACK_DAYS = 14     # how far before the first point the base close is looked for
SESSION_SHARE = 0.5    # a day is a session when the provider holds at least this share of its usual rows
SESSION_WINDOW = 21    # the days around a day whose median row count is its usual

# Each provider's stamp for a session, less 00:00 UTC on its trade date.
CLOCK = {"nse_charting": 0, "nse_charting_repaired": 0, "cr": 0, "bhavcopy": -DAY}
TABLE = {"nse_charting": "nse.nse_charting_day", "nse_charting_repaired": "nse.nse_charting_day",
         "bhavcopy": "nse.nse_bhavcopy_historical", "cr": "fmp.stock_eod"}
INDEX_TABLE = "fmp.index_prices_daily"
TABLES = (INDEX_TABLE, "fmp.index_list", "fmp.splits_calendar", *sorted(set(TABLE.values())))
EXCHANGE_CURRENCY = {"NSE": "INR", "BSE": "INR", "NASDAQ": "USD", "NYSE": "USD", "AMEX": "USD", "US": "USD"}
_CURRENCY = re.compile(r"[A-Z]{3}")

DIVIDENDS = {
    "index": "A price index: dividends are left out, as they are from the strategy's returns.",
    "symbol": "Market price: dividends paid out are left out, as they are from the strategy's returns; "
              "a fund that reinvests its dividends carries them in its price.",
}

NO_CLOCK = "no session calendar is known for this data provider and exchange"
ONE_EXCHANGE = "a benchmark needs a run on one exchange"
OTHER_EXCHANGE = "the benchmark trades on another exchange than the run"
NO_CURRENCY = "no currency is known for the run's exchange"
UNKNOWN_CURRENCY = "no currency is known for the benchmark"
CURRENCY = "the benchmark is priced in {benchmark}, the run in {run}"
NO_DATA = "no data for the benchmark in the run's window"
LATE_START = "the benchmark has no close on or before the backtest's first day"
GAP = "the benchmark misses {n} sessions in a row from {date}"
FETCH_FAILED = "the benchmark's data could not be read"

INDEX_SQL = """SELECT p.date AS date, CAST(p.dateEpoch AS BIGINT) AS date_epoch, p.close AS close,
       l.name AS name, l.currency AS currency
FROM fmp.index_prices_daily p LEFT JOIN fmp.index_list l ON l.symbol = p.symbol
WHERE p.symbol IN ('^{symbol}', '{symbol}') AND p.dateEpoch >= {lo} AND p.dateEpoch <= {hi}
ORDER BY p.dateEpoch"""

# Per-day row counts, bounded on each table's stored column a day wider than asked; fetch_sessions trims.
CALENDAR_SQL = {
    "nse_charting": """SELECT date_epoch AS epoch, COUNT(*) AS n FROM nse.nse_charting_day
WHERE date_epoch >= {lo} AND date_epoch <= {hi} GROUP BY date_epoch""",
    "bhavcopy": """SELECT (date_epoch - date_epoch % 86400) AS epoch, COUNT(*) AS n FROM nse.nse_bhavcopy_historical
WHERE SERIES = 'EQ' AND date_epoch >= {lo} AND date_epoch <= {hi} GROUP BY 1""",
    "cr": """SELECT CAST(dateEpoch AS BIGINT) AS epoch, COUNT(*) AS n FROM fmp.stock_eod
WHERE symbol LIKE '%{suffix}' AND dateEpoch >= {lo} AND dateEpoch <= {hi} GROUP BY 1""",
}
CALENDAR_SQL["nse_charting_repaired"] = CALENDAR_SQL["nse_charting"]


def _date(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).strftime("%Y-%m-%d")


def _priced(df):
    """Bars with a positive close: a value is a ratio of closes."""
    return df.filter(pl.col("close").is_not_null() & (pl.col("close") > 0))


def _query(sql):
    raw = CetaResearch().query(sql, timeout=300, limit=1_000_000, verbose=False, memory_mb=4096, threads=2,
                               format="parquet")
    return pl.read_parquet(io.BytesIO(raw)) if raw else pl.DataFrame()


def sessions(counts):
    """The sorted epochs of a provider's sessions, from its per-day row counts (columns epoch, n)."""
    if counts.is_empty():
        return []
    usual = pl.col("n").cast(pl.Float64).rolling_median(SESSION_WINDOW, center=True, min_samples=1)
    return (counts.sort("epoch").with_columns(usual.alias("usual"))
                  .filter(pl.col("n") >= SESSION_SHARE * pl.col("usual"))["epoch"].to_list())


def has_calendar(provider, exchange):
    return provider in CLOCK and (provider != "cr" or bool(CRDataProvider.EXCHANGE_SUFFIX.get(exchange)))


def fetch_sessions(provider, exchange, lo, hi):
    """The provider's session epochs from lo to hi, in its clock. fmp stamps some cr days a few minutes before
    their midnight; they count on their own day."""
    suffix = CRDataProvider.EXCHANGE_SUFFIX.get(exchange, "")
    counts = _query(CALENDAR_SQL[provider].format(lo=lo - DAY, hi=hi + DAY, suffix=suffix))
    if provider == "cr" and not counts.is_empty():
        counts = (counts.with_columns(midnight(pl.col("epoch")).alias("epoch"))
                        .group_by("epoch", maintain_order=True).agg(pl.col("n").sum()))
    return [e for e in sessions(counts) if lo <= e <= hi]


def index_window(provider, start_epoch, end_epoch):
    """The epochs an index read spans: back far enough for the first point's base close, and on to the trade
    date of the last session the run's legs hold, a day past end_epoch on bhavcopy."""
    return start_epoch - (LOOKBACK_DAYS + 1) * DAY, end_epoch - CLOCK[provider] + DAY


def fetch_index(symbol, lo, hi):
    """An fmp index's rows (date, date_epoch, close, name, currency) from lo to hi."""
    return _query(INDEX_SQL.format(symbol=symbol, lo=lo, hi=hi))


def index_bars(rows, provider, end_epoch):
    """An index's bars (epoch, close) in the provider's clock, one per trade date, up to end_epoch."""
    shift = CLOCK[provider]
    epoch = pl.col("date").str.strptime(pl.Date, "%Y-%m-%d").cast(pl.Int64) * DAY + shift
    return (_priced(rows).sort("date_epoch").unique(subset=["date"], keep="last", maintain_order=True)
                .select(epoch.alias("epoch"), pl.col("close").cast(pl.Float64))
                .filter(pl.col("epoch") <= end_epoch).sort("epoch"))


def fetch_splits(exchange, symbol):
    """A symbol's split events from fmp.splits_calendar, in charting_repairs' shape; NSE only."""
    if exchange != "NSE":
        return pl.DataFrame()
    return _query(f"{charting_repairs.SPLITS_SQL} AND symbol = '{symbol}.NS'")


def symbol_bars(data_provider, exchange, symbol, start_epoch, end_epoch):
    """A symbol's bars (epoch, close) as the run's provider serves them, raw splits back-adjusted."""
    df = data_provider.fetch_ohlcv(exchanges=[exchange], symbols=[symbol], start_epoch=start_epoch,
                                   end_epoch=end_epoch, prefetch_days=LOOKBACK_DAYS + 1)
    if df.is_empty():
        return []
    df = _priced(df.filter(pl.col("symbol") == symbol)).sort("date_epoch")
    splits = fetch_splits(exchange, symbol)
    if not df.is_empty() and not splits.is_empty():
        df = charting_repairs.back_adjust(df, charting_repairs.detect_raw_events(df, splits)).sort("date_epoch")
    return df.select(pl.col("date_epoch").cast(pl.Int64), pl.col("close").cast(pl.Float64)).rows()


class Reading(NamedTuple):
    values: list | None
    base_epoch: int | None
    filled: int
    reason: str | None


def read(points, bars, sessions, on_sessions_only, capital, clock=0):
    """The benchmark's value at each of the curve's points (sorted epochs), from bars (sorted (epoch, close))
    and the provider's sessions (sorted epochs). clock is the provider's stamp less the trade date, to name a
    gap by its trade date."""
    if on_sessions_only:
        kept = set(sessions)
        bars = [b for b in bars if b[0] in kept]
    epochs = [e for e, _ in bars]
    base = bisect.bisect_right(epochs, points[0]) - 1
    if base < 0:
        return Reading(None, None, 0, LATE_START)
    base_epoch, base_close = bars[base]

    have, runs, start, run = set(epochs), [], None, 0
    for s in sessions:
        if s <= base_epoch or s > points[-1]:
            continue
        if s in have:
            if run:
                runs.append((start, run))
            run = 0
        else:
            start = s if run == 0 else start
            run += 1
    if run:
        runs.append((start, run))
    filled = sum(n for _, n in runs)
    long = next(((s, n) for s, n in runs if n > MAX_GAP), None)
    if long:
        return Reading(None, base_epoch, filled, GAP.format(n=long[1], date=_date(long[0] - clock)))

    values = [capital * bars[bisect.bisect_right(epochs, p) - 1][1] / base_close for p in points]
    return Reading(values, base_epoch, filled, None)


class Benchmark:
    """One run's benchmark series, fetched once and read at each config's curve points."""

    def __init__(self, info, bars=(), session_epochs=(), on_sessions_only=True, clock=0, reason=None):
        self.info, self.bars, self.sessions = info, list(bars), list(session_epochs)
        self.on_sessions_only, self.clock, self.reason = on_sessions_only, clock, reason

    @classmethod
    def fetch(cls, ref, provider, data_provider, exchanges, start_epoch, end_epoch):
        """The benchmark ref names for a run on these exchanges and provider, or None for no ref."""
        parsed = benchmark_ref(ref)
        if parsed is None:
            return None
        source, symbol = parsed
        kind = "index" if source == "INDEX" else "symbol"
        info = {"ref": ref, "name": None if kind == "index" else symbol, "kind": kind,
                "table": INDEX_TABLE if kind == "index" else TABLE.get(provider), "currency": None,
                "dividends": DIVIDENDS[kind]}
        exchanges = sorted(set(exchanges))
        if len(exchanges) != 1:
            return cls(info, reason=ONE_EXCHANGE)
        exchange = exchanges[0]
        if not has_calendar(provider, exchange):
            return cls(info, reason=NO_CLOCK)
        if kind == "symbol" and source != exchange:
            return cls(info, reason=OTHER_EXCHANGE)
        run_currency = EXCHANGE_CURRENCY.get(exchange)
        if run_currency is None:
            return cls(info, reason=NO_CURRENCY)
        try:
            if kind == "index":
                rows = fetch_index(symbol, *index_window(provider, start_epoch, end_epoch))
                if rows.is_empty():
                    return cls(info, reason=NO_DATA)
                info["name"], currency = rows["name"][-1], rows["currency"][-1]
                if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
                    return cls(info, reason=UNKNOWN_CURRENCY)
                info["currency"] = currency
                if currency != run_currency:
                    return cls(info, reason=CURRENCY.format(benchmark=currency, run=run_currency))
                bars = index_bars(rows, provider, end_epoch).rows()
            else:
                info["currency"] = run_currency
                bars = symbol_bars(data_provider, exchange, symbol, start_epoch, end_epoch)
                if not bars:
                    return cls(info, reason=NO_DATA)
            session_epochs = fetch_sessions(provider, exchange, start_epoch - (LOOKBACK_DAYS + 1) * DAY, end_epoch)
        except Exception as e:  # noqa: BLE001 - a run never fails for its benchmark
            print(f"  Benchmark {ref}: its data could not be read ({type(e).__name__})")
            return cls(info, reason=FETCH_FAILED)
        print(f"  Benchmark {ref}: {len(bars)} bars, {len(session_epochs)} sessions")
        return cls(info, bars, session_epochs, on_sessions_only=kind == "index", clock=CLOCK[provider])

    def read(self, points, capital):
        """(values at points, or None) and the result's meta.benchmark block."""
        meta = {**self.info, "base_date": None, "filled_sessions": 0, "reason": self.reason}
        if self.reason:
            return None, meta
        got = read(points, self.bars, self.sessions, self.on_sessions_only, capital, self.clock)
        meta["base_date"] = None if got.base_epoch is None else _date(got.base_epoch - self.clock)
        meta["filled_sessions"], meta["reason"] = got.filled, got.reason
        return got.values, meta
