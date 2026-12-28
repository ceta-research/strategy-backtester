"""A run's benchmark: one price series, kept to the run's sessions and read at its equity curve's points.

Omitting static.benchmark selects the exchange's index (config_loader.default_benchmark). An empty
string skips the comparison. INDEX:<symbol> reads an fmp index from fmp.index_prices_daily with its
name and currency from fmp.index_list. <exchange>:<symbol> reads a symbol from the run's own provider
as the run's legs read it, with raw splits back-adjusted (charting_repairs).

Alignment. The curve's points are the simulator's days in the data provider's clock, plus the start anchor
(engine/pipeline.py). An index bar is stamped in that clock: 00:00 UTC on its trade date, a day earlier on
bhavcopy, which files each session at 18:30 UTC the day before and the provider floors that. An index bar
is kept only on the provider's sessions, the days it holds at least half its usual rows, which drops an
index's bars on exchange holidays and on days the provider missed. A symbol from the run's own provider is
in its clock already. When the session query finds any sessions, only the symbol's bars on those days are
kept. Each point takes the latest kept bar at or before it.

There is no benchmark, with a reason, when the series has no bar at or before the first point, misses more
than MAX_GAP sessions in a row (the last ones included), or is an index priced in another currency than the
run's exchange. Shorter gaps take the last close and are counted. A reason is fixed text, since a hosted
result reaches its user as is (lib/provenance.py), and a run never fails for its benchmark.
"""

import bisect
import itertools
import re
from datetime import datetime, timezone
from typing import NamedTuple

import polars as pl

from engine import charting_repairs
from engine.calendar import PROVIDER_CLOCK_SHIFT, default_registry, provider_clock_shift, try_get_calendar
from engine.config_loader import benchmark_ref
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.data_provider import CRDataProvider, _epoch_to_date_str, _frame, midnight
from lib.cr_client import CetaResearch
from lib.provenance import warn

MAX_GAP = 5            # sessions in a row a series may miss before the run gets no benchmark
LOOKBACK_DAYS = 15     # how far before the backtest's start its base close is looked for
SESSION_SHARE = 0.5    # a day is a session when the provider holds at least this share of its usual rows
SESSION_WINDOW = 21    # the days around a day whose median row count is its usual

# Each provider's stamp for a session, less 00:00 UTC on its trade date.
CLOCK = dict(PROVIDER_CLOCK_SHIFT)
TABLE = {"nse_charting": "nse.nse_charting_day", "nse_charting_repaired": "nse.nse_charting_day",
         "bhavcopy": "nse.nse_bhavcopy_historical", "cr": "fmp.stock_eod"}
INDEX_TABLE = "fmp.index_prices_daily"
EXCHANGE_CURRENCY = default_registry().exchange_currencies()
US_PROFILE_EXCHANGES = ("AMEX", "NASDAQ", "NYSE")
_CURRENCY = re.compile(r"[A-Z]{3}")

DIVIDENDS = {
    "index": "A price index: dividends are left out, as they are from the strategy's returns.",
    "symbol": "Market price: dividends paid out are left out, as they are from the strategy's returns; "
              "a fund that reinvests its dividends carries them in its price. Splits are adjusted; a demerger "
              "shows as a fall in its price.",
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

CR_US_CALENDAR_SQL = """SELECT CAST(e.dateEpoch AS BIGINT) AS epoch, COUNT(*) AS n
FROM fmp.stock_eod e JOIN fmp.profile p ON e.symbol = p.symbol
WHERE p.exchange IN ({exchanges}) AND e.dateEpoch >= {lo} AND e.dateEpoch <= {hi}
GROUP BY 1"""


def _priced(df):
    """Bars with a positive close: a value is a ratio of closes."""
    return df.filter(pl.col("close").is_not_null() & (pl.col("close") > 0))


def _query(sql, client=None):
    raw = (client or CetaResearch()).query(sql, timeout=300, limit=1_000_000, verbose=False, memory_mb=4096,
                                           threads=2, format="parquet")
    return _frame(raw)


def sessions(counts, centered=True):
    """The sorted epochs of a provider's sessions, from its per-day row counts (columns epoch, n)."""
    if counts.is_empty():
        return []
    usual = pl.col("n").cast(pl.Float64).rolling_median(SESSION_WINDOW, center=centered, min_samples=1)
    kept = counts.sort("epoch").filter(pl.col("n") >= SESSION_SHARE * usual)
    # At a window's edge a cluster of stray days can set the usual count, so judge the kept days until none goes.
    while centered and kept.height < counts.height:
        counts, kept = kept, kept.filter(pl.col("n") >= SESSION_SHARE * usual)
    return kept["epoch"].to_list()


def _us_profile_exchanges(exchange):
    return US_PROFILE_EXCHANGES if exchange == "US" else (exchange,)


def has_calendar(provider, exchange):
    return provider in CLOCK and (
        provider != "cr"
        or bool(CRDataProvider.EXCHANGE_SUFFIX.get(exchange))
        or exchange in CRDataProvider.US_EXCHANGES
    )


def calendar_sessions(exchange, lo, hi, provider="cr"):
    """Trading-day epochs from the shared exchange calendar in provider's clock, or None if unknown."""
    cal = try_get_calendar(exchange)
    if cal is None or provider not in CLOCK:
        return None
    return cal.trading_day_epochs(lo, hi, clock_shift=CLOCK[provider])


def fetch_sessions(provider, exchange, lo, hi, centered=True, client=None):
    """The provider's session epochs from lo to hi, in its clock. fmp stamps some cr days a few minutes before
    their midnight; they count on their own day. Drops dates the shared calendar marks closed when the
    calendar covers that year. centered=False judges each day by the days before it alone."""
    if provider == "cr" and exchange in CRDataProvider.US_EXCHANGES:
        exchanges = ", ".join(f"'{e}'" for e in _us_profile_exchanges(exchange))
        sql = CR_US_CALENDAR_SQL.format(exchanges=exchanges, lo=lo - DAY, hi=hi + DAY)
    else:
        suffix = CRDataProvider.EXCHANGE_SUFFIX.get(exchange, "")
        sql = CALENDAR_SQL[provider].format(lo=lo - DAY, hi=hi + DAY, suffix=suffix)
    counts = _query(sql, client)
    if provider == "cr" and not counts.is_empty():
        counts = (counts.with_columns(midnight(pl.col("epoch")).alias("epoch"))
                        .group_by("epoch", maintain_order=True).agg(pl.col("n").sum()))
    found = [e for e in sessions(counts, centered) if lo <= e <= hi]
    return open_days(found, provider, exchange)


def open_days(epochs, provider, exchange):
    """epochs less the dates the shared calendar marks closed in a year it covers."""
    cal = try_get_calendar(exchange)
    if cal is None:
        return epochs
    shift = provider_clock_shift(provider)
    kept = []
    for ep in epochs:
        trade_date = datetime.fromtimestamp(ep - shift, tz=timezone.utc).date()
        if cal.has_holiday_coverage(trade_date.year) and not cal.is_trading_day(trade_date):
            continue
        kept.append(ep)
    return kept


def index_window(provider, start_epoch, end_epoch):
    """The epochs an index read spans: back far enough for the first point's base close, and on to the trade
    date of the last session the run's legs hold, a day past end_epoch on bhavcopy."""
    return start_epoch - LOOKBACK_DAYS * DAY, end_epoch - CLOCK[provider] + DAY


def fetch_index(symbol, lo, hi, client=None):
    """An fmp index's rows (date, date_epoch, close, name, currency) from lo to hi."""
    return _query(INDEX_SQL.format(symbol=symbol, lo=lo, hi=hi), client)


def index_bars(rows, provider, end_epoch):
    """An index's bars (epoch, close) in the provider's clock, one per trade date, up to end_epoch."""
    shift = CLOCK[provider]
    epoch = pl.col("date").str.strptime(pl.Date, "%Y-%m-%d").cast(pl.Int64) * DAY + shift
    return (_priced(rows).sort("date_epoch").unique(subset=["date"], keep="last", maintain_order=True)
                .select(epoch.alias("epoch"), pl.col("close").cast(pl.Float64))
                .filter(pl.col("epoch") <= end_epoch).sort("epoch"))


def on_sessions(bars, session_epochs):
    """An index's bars on the provider's sessions only: an index files bars on exchange holidays and on days the
    provider missed."""
    kept = set(session_epochs)
    return [b for b in bars if b[0] in kept]


def fetch_splits(exchange, symbol):
    """A symbol's split events from fmp.splits_calendar, in charting_repairs' shape; NSE only."""
    if exchange != "NSE":
        return pl.DataFrame()
    return _query(f"SELECT * FROM ({charting_repairs.SPLITS_SQL}) WHERE symbol = '{symbol}'")


def symbol_bars(df_tick_data, data_provider, exchange, symbol, start_epoch, end_epoch, session_epochs):
    """A symbol's bars (epoch, close) as the run's legs read them: from the run's own fetch when it holds the
    symbol, else fetched the same way; on the sessions only, if there are any, then raw splits back-adjusted."""
    held = "instrument" in df_tick_data.columns
    instruments = [f"{exchange}:{symbol}"]
    if exchange in CRDataProvider.US_EXCHANGES and exchange != "US":
        instruments.append(f"US:{symbol}")
    df = df_tick_data.filter(pl.col("instrument").is_in(instruments)) if held else pl.DataFrame()
    if df.is_empty():
        df = data_provider.fetch_ohlcv(exchanges=[exchange], symbols=[symbol], start_epoch=start_epoch,
                                       end_epoch=end_epoch, prefetch_days=LOOKBACK_DAYS)
        if df.is_empty():
            return []
        df = df.filter(pl.col("symbol") == symbol)
    df = _priced(df).sort("date_epoch")
    if session_epochs:  # before the splits: a stray bar at a price of its own hides a split's jump
        df = df.filter(pl.col("date_epoch").is_in(session_epochs))
    splits = fetch_splits(exchange, symbol)
    if not df.is_empty() and not splits.is_empty():
        df = charting_repairs.back_adjust(df, charting_repairs.detect_raw_events(df, splits)).sort("date_epoch")
    return df.select(pl.col("date_epoch").cast(pl.Int64), pl.col("close").cast(pl.Float64)).rows()


class Reading(NamedTuple):
    values: list | None
    base_epoch: int | None
    filled: int
    reason: str | None


def read(points, bars, sessions, capital, clock=0):
    """The benchmark's value at each of the curve's points (sorted epochs), from bars (sorted (epoch, close))
    and the provider's sessions (sorted epochs). clock is the provider's stamp less the trade date, to name a
    gap by its trade date."""
    epochs = [e for e, _ in bars]
    base = bisect.bisect_right(epochs, points[0]) - 1
    if base < 0:
        return Reading(None, None, 0, LATE_START)
    base_epoch, base_close = bars[base]

    have = set(epochs)
    span = [s for s in sessions if base_epoch < s <= points[-1]]
    gaps = [list(g) for present, g in itertools.groupby(span, have.__contains__) if not present]
    long = next((g for g in gaps if len(g) > MAX_GAP), None)
    if long:
        return Reading(None, base_epoch, 0, GAP.format(n=len(long), date=_epoch_to_date_str(long[0] - clock)))

    values = [capital * bars[bisect.bisect_right(epochs, p) - 1][1] / base_close for p in points]
    return Reading(values, base_epoch, sum(map(len, gaps)), None)


class Benchmark:
    """One run's benchmark series, fetched once and read at each config's curve points."""

    def __init__(self, info, bars=(), session_epochs=(), clock=0, reason=None):
        self.info, self.bars, self.sessions = info, list(bars), list(session_epochs)
        self.clock, self.reason = clock, reason
        self._warned = False
        if reason in (FETCH_FAILED, NO_DATA, UNKNOWN_CURRENCY):
            self._warn_unreadable()

    def _warn_unreadable(self):
        if not self._warned:
            warn("benchmark_unreadable")
            self._warned = True

    @classmethod
    def fetch(cls, ref, provider, data_provider, df_tick_data, exchanges, start_epoch, end_epoch):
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
            cal = try_get_calendar(exchange)
            run_currency = cal.currency if cal is not None else None
        if run_currency is None:
            return cls(info, reason=NO_CURRENCY)
        lo, hi = index_window(provider, start_epoch, end_epoch)
        try:
            if kind == "index":
                client = getattr(data_provider, "client", None)
                rows = fetch_index(symbol, lo, hi, client=client)
                if rows.is_empty():
                    return cls(info, reason=NO_DATA)
                info["name"], currency = rows["name"][-1], rows["currency"][-1]
                if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
                    return cls(info, reason=UNKNOWN_CURRENCY)
                info["currency"] = currency
                if currency != run_currency:
                    return cls(info, reason=CURRENCY.format(benchmark=currency, run=run_currency))
                session_epochs = fetch_sessions(provider, exchange, lo, end_epoch, client=client)
                bars = on_sessions(index_bars(rows, provider, end_epoch).rows(), session_epochs)
            else:
                info["currency"] = run_currency
                session_epochs = fetch_sessions(provider, exchange, lo, end_epoch)
                bars = symbol_bars(df_tick_data, data_provider, exchange, symbol, start_epoch, end_epoch,
                                   session_epochs)
                if not bars:
                    return cls(info, reason=NO_DATA)
        except (Exception, pl.exceptions.PanicException) as e:  # a run never fails for its benchmark
            print(f"  Benchmark {ref}: its data could not be read ({type(e).__name__})")
            return cls(info, reason=FETCH_FAILED)
        if not session_epochs:
            warn("benchmark_sessions_empty")
        print(f"  Benchmark {ref}: {len(bars)} bars, {len(session_epochs)} sessions")
        return cls(info, bars, session_epochs, clock=CLOCK[provider])

    def read(self, points, capital):
        """(values at points, or None) and the result's meta.benchmark block."""
        meta = {**self.info, "base_date": None, "filled_sessions": 0, "reason": self.reason}
        if self.reason:
            return None, meta
        got = read(points, self.bars, self.sessions, capital, self.clock)
        if got.reason:
            self._warn_unreadable()
        meta["base_date"] = None if got.base_epoch is None else _epoch_to_date_str(got.base_epoch - self.clock)
        meta["filled_sessions"], meta["reason"] = got.filled, got.reason
        return got.values, meta

    def attach(self, sweep, result):
        """Read the benchmark at the result's points and record its coverage on the sweep."""
        points = [e for e, _ in result.equity_curve]
        values, meta = self.read(points, sweep.meta["capital"])
        sweep.meta["benchmark"] = {**meta, "risk_free_rate": result.strategy["risk_free_rate"]}
        if values is not None:
            result.set_benchmark_values(points, values)
