"""A run's benchmark (engine/benchmark.py): its reference, the run's sessions, each bar's stamp, the reading at
the curve's points, the fetch, and what a result carries. No test calls the API."""

import datetime
import os
import random
import re
import sys
import tempfile

import polars as pl
import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import benchmark as B  # noqa: E402
from engine import config_loader  # noqa: E402
from engine.calendar import default_registry  # noqa: E402
from engine.config_loader import ConfigError, benchmark_ref, build_config  # noqa: E402
from engine.constants import SECONDS_IN_ONE_DAY as DAY  # noqa: E402
from engine.data_provider import CRDataProvider  # noqa: E402
from engine.pipeline import run_pipeline  # noqa: E402
from lib import provenance  # noqa: E402
from lib.backtest_result import BacktestResult  # noqa: E402
from lib.cr_client import CetaResearchError  # noqa: E402
from lib.equity_curve import EquityCurve, Frequency  # noqa: E402
from lib.metrics import compute_metrics_from_curve  # noqa: E402
from tests.api_stub import parquet_bytes, stub_queries  # noqa: E402
from tests.test_pipeline import MINIMAL_CONFIG, FakeProvider, make_deterministic_data  # noqa: E402

MON = 1704067200  # 2024-01-01, a Monday
CAPITAL = 1_000_000


def day(i):
    return MON + i * DAY


def iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).strftime("%Y-%m-%d")


def weekdays(first, last):
    """Epochs of the weekdays from day(first) through day(last)."""
    return [day(i) for i in range(first, last + 1)
            if datetime.datetime.fromtimestamp(day(i), datetime.UTC).weekday() < 5]


def every_day(first, last):
    return [day(i) for i in range(first, last + 1)]


# ── The reference ────────────────────────────────────────────────────────


@pytest.mark.parametrize("ref, want", [
    ("", None),
    ("INDEX:NSEI", ("INDEX", "NSEI")),
    ("INDEX:RTSI.ME", ("INDEX", "RTSI.ME")),
    ("NSE:NIFTYBEES", ("NSE", "NIFTYBEES")),
    ("NSE:M&M", ("NSE", "M&M")),
    ("NSE:BAJAJ-AUTO", ("NSE", "BAJAJ-AUTO")),
])
def test_a_reference_names_its_source_and_symbol(ref, want):
    assert benchmark_ref(ref) == want


@pytest.mark.parametrize("ref", [
    "^NSEI", "NSEI", "INDEX:", "INDEX:^NSEI", "nse:TCS", "NSE:tcs", "NSE:N'X", "NSE:A;B", "INDEX:NSEI ",
    "NSE:" + "A" * 21, 5, None, ["INDEX:NSEI"], True,
])
def test_a_malformed_reference_is_refused_with_fixed_words(ref):
    with pytest.raises(ConfigError) as refused:
        benchmark_ref(ref)
    assert refused.value.field == "static.benchmark"
    assert refused.value.want == config_loader.BENCHMARK_WANT


@pytest.mark.parametrize("exchange", [*default_registry().codes, "US", "AMEX"])
def test_each_catalog_exchange_defaults_to_its_price_index(monkeypatch, exchange):
    indices = {"NSE": "NSEI", "BSE": "BSESN", "NASDAQ": "IXIC", "NYSE": "GSPC", "LSE": "FTSE"}
    calendar = default_registry().get(exchange)
    symbol = indices[calendar.code]
    instruments = [[{"exchange": exchange, "symbols": []}]]
    ref = build_config({"scanner": {"instruments": instruments}})["static_config"]["benchmark"]
    assert ref == f"INDEX:{symbol}"

    sessions = weekdays(0, 30)
    index = index_frame(closes(sessions), name=symbol, currency=calendar.currency)
    sent = stub_queries(monkeypatch, answering(index=index, calendar=calendar_frame(sessions)))
    provider = CRDataProvider(api_key="test-only")
    monkeypatch.setattr(B, "CetaResearch", lambda: pytest.fail("the benchmark must use the run's API client"))
    values, meta = fetch_read(ref, provider="cr", exchanges=(exchange,), data_provider=provider)
    assert f"'^{symbol}'" in sent[0] and meta["reason"] is None
    assert values[0] == CAPITAL and values[-1] > CAPITAL


def test_only_a_single_known_exchange_gets_a_default_across_the_whole_sweep():
    def reference(*groups):
        instruments = [[{"exchange": e, "symbols": []} for e in group] for group in groups]
        return build_config({"scanner": {"instruments": instruments}})["static_config"]["benchmark"]

    assert build_config({})["static_config"]["benchmark"] == "INDEX:NSEI"
    assert reference(["NSE"], ["NSE"]) == "INDEX:NSEI"
    assert reference(["NSE"], ["BSE"]) == ""
    assert reference(["NSE", "BSE"]) == ""
    assert reference(["JPX"]) == ""
    assert reference([]) == ""


@pytest.mark.parametrize("exchanges, rate", [
    (["NSE", "NSE"], 0.065), (["BSE"], 0.065), (["XNSE"], 0.065), (["XBOM"], 0.065),
    (["US"], 0.02), (["LSE"], 0.02), (["JPX"], 0.02), (["NSE", "NYSE"], 0.02),
])
def test_risk_free_rate_follows_the_scanner_even_without_a_benchmark(exchanges, rate):
    instruments = [[{"exchange": e, "symbols": []}] for e in exchanges]
    config = build_config({"static": {"benchmark": ""}, "scanner": {"instruments": instruments}})
    assert config["static_config"]["risk_free_rate"] == rate


@pytest.mark.parametrize("value", [None, True, "0.065", [0.065], float("nan"), float("inf"), -1, 1, 6.5])
def test_risk_free_rate_must_be_an_annual_fraction(value):
    with pytest.raises(ConfigError) as refused:
        build_config({"static": {"risk_free_rate": value}})
    assert refused.value.field == "static.risk_free_rate"
    assert "annual fraction" in refused.value.want


def test_the_loader_refuses_a_malformed_benchmark():
    with pytest.raises(ConfigError) as refused:
        build_config({"static": {"benchmark": "^NSEI"}})
    assert refused.value.field == "static.benchmark"


# ── The run's sessions ───────────────────────────────────────────────────


def counts(rows):
    return pl.DataFrame({"epoch": [e for e, _ in rows], "n": [n for _, n in rows]},
                        schema={"epoch": pl.Int64, "n": pl.Int64})


def test_a_session_is_a_day_the_provider_holds_most_of_its_usual_rows():
    days = weekdays(0, 40)
    thin = days[20]
    got = B.sessions(counts([(d, 40 if d == thin else 2000) for d in days]))
    assert thin not in got
    assert got == [d for d in days if d != thin]


def test_sessions_follow_a_growing_universe():
    days = weekdays(0, 400)
    got = B.sessions(counts([(d, 100 + 10 * i) for i, d in enumerate(days)]))
    assert got == days


def test_no_rows_no_sessions():
    assert B.sessions(counts([])) == []


# ── Stamping an index bar in the run provider's clock ────────────────────


def index_rows(rows):
    """fmp.index_prices_daily as the fetch returns it: date, date_epoch, close."""
    return pl.DataFrame({"date": [d for d, _, _ in rows], "date_epoch": [e for _, e, _ in rows],
                         "close": [c for _, _, c in rows]},
                        schema={"date": pl.Utf8, "date_epoch": pl.Int64, "close": pl.Float64})


@pytest.mark.parametrize("provider, shift", [("nse_charting", 0), ("cr", 0), ("bhavcopy", -DAY)])
def test_an_index_bar_takes_the_providers_stamp_for_its_trade_date(provider, shift):
    bars = B.index_bars(index_rows([("2024-01-05", day(4), 100.0)]), provider, end_epoch=day(30))
    assert bars.rows() == [(day(4) + shift, 100.0)]


def test_twin_rows_of_one_day_keep_one_bar():
    floored = day(4) - 400  # fmp's floored stamp: the same trade date, 400 s before its midnight
    bars = B.index_bars(index_rows([("2024-01-05", floored, 100.0), ("2024-01-05", day(4), 100.0),
                                    ("2024-01-08", day(7), 101.0)]), "nse_charting", end_epoch=day(30))
    assert bars.rows() == [(day(4), 100.0), (day(7), 101.0)]


def test_a_bar_with_no_positive_close_is_dropped():
    rows = pl.DataFrame({"date": ["2024-01-05", "2024-01-08", "2024-01-09"], "date_epoch": [day(4), day(7), day(8)],
                         "close": [None, 0.0, 101.0]},
                        schema={"date": pl.Utf8, "date_epoch": pl.Int64, "close": pl.Float64})
    assert B.index_bars(rows, "nse_charting", end_epoch=day(30)).rows() == [(day(8), 101.0)]


def test_a_bhavcopy_run_reads_the_session_dated_after_its_end():
    """The bhavcopy legs keep bars stamped up to end_epoch, which holds the session dated a day later."""
    rows = index_rows([("2024-01-05", day(4), 100.0), ("2024-01-08", day(7), 101.0), ("2024-01-09", day(8), 102.0)])
    assert B.index_bars(rows, "bhavcopy", end_epoch=day(7)).rows() == [(day(3), 100.0), (day(6), 101.0),
                                                                         (day(7), 102.0)]
    assert B.index_bars(rows, "nse_charting", end_epoch=day(7)).rows() == [(day(4), 100.0), (day(7), 101.0)]
    lo, hi = B.index_window("bhavcopy", start_epoch=day(0), end_epoch=day(7))
    assert lo <= day(0) - B.LOOKBACK_DAYS * DAY and hi >= day(8)


def test_an_unknown_provider_has_no_clock():
    with pytest.raises(KeyError):
        B.index_bars(index_rows([("2024-01-05", day(4), 100.0)]), "parquet", end_epoch=day(30))


# ── Reading at the curve's points ────────────────────────────────────────


def closes(epochs, start=100.0):
    return [(e, start + i) for i, e in enumerate(epochs)]


def test_each_point_takes_the_latest_bar_at_or_before_it():
    sessions = weekdays(0, 13)
    points = every_day(0, 13)
    got = B.read(points, closes(sessions), sessions, capital=CAPITAL)
    assert got.reason is None and got.filled == 0 and len(got.values) == len(points)
    by_point = dict(zip(points, got.values))
    assert by_point[day(0)] == CAPITAL
    assert by_point[day(4)] == pytest.approx(CAPITAL * 104 / 100)
    assert by_point[day(5)] == by_point[day(6)] == by_point[day(4)]  # the weekend holds Friday's close
    assert by_point[day(7)] == pytest.approx(CAPITAL * 105 / 100)


def test_the_first_point_takes_the_last_close_before_it():
    """A run that opens on a holiday (2024-01-01 here) is based on the session before it."""
    sessions = [day(-3)] + weekdays(1, 10)
    bars = [(day(-3), 50.0)] + [(e, 55.0) for e in weekdays(1, 10)]
    got = B.read(every_day(0, 10), bars, sessions, capital=CAPITAL)
    assert got.values[0] == CAPITAL
    assert got.values[1] == pytest.approx(CAPITAL * 55 / 50)
    assert got.base_epoch == day(-3)


def test_an_index_bar_off_the_runs_sessions_is_dropped():
    holiday = day(2)
    sessions = [d for d in weekdays(0, 10) if d != holiday]
    bars = [(d, 100.0) for d in sessions] + [(holiday, 999.0)]
    bars.sort()
    index = B.read(every_day(0, 10), B.on_sessions(bars, sessions), sessions, capital=CAPITAL)
    assert index.values[2] == CAPITAL
    symbol = B.read(every_day(0, 10), bars, sessions, capital=CAPITAL)
    assert symbol.values[2] == pytest.approx(CAPITAL * 9.99)  # a symbol is read as the run's legs read it


def test_five_missing_sessions_are_filled_and_counted():
    sessions = weekdays(0, 27)
    missing = set(sessions[5:10])
    got = B.read(every_day(0, 27), closes([s for s in sessions if s not in missing]), sessions, capital=CAPITAL)
    assert got.reason is None and got.filled == 5


def test_six_missing_sessions_give_no_benchmark_and_say_from_when():
    sessions = weekdays(0, 27)
    missing = set(sessions[5:11])
    got = B.read(every_day(0, 27), closes([s for s in sessions if s not in missing]), sessions, capital=CAPITAL)
    assert got.values is None and got.filled == 0
    assert got.reason == B.GAP.format(n=6, date=iso(sessions[5]))


@pytest.mark.parametrize("missing", [2, 6])
def test_a_trailing_gap_counts_like_any_other(missing):
    sessions = weekdays(0, 27)
    got = B.read(every_day(0, 27), closes(sessions[:-missing]), sessions, capital=CAPITAL)
    assert got.filled == (missing if missing <= B.MAX_GAP else 0)  # a refused series filled nothing
    assert got.reason == (None if missing <= B.MAX_GAP else B.GAP.format(n=missing, date=iso(sessions[-missing])))


def test_a_bhavcopy_gap_names_the_trade_date():
    """bhavcopy stamps each session a day early, so its session epochs are trade dates less a day."""
    sessions = [d - DAY for d in weekdays(0, 27)]
    missing = sessions[5:11]
    got = B.read(every_day(-1, 27), closes([s for s in sessions if s not in missing]), sessions, capital=CAPITAL, clock=-DAY)
    assert got.reason == B.GAP.format(n=6, date=iso(missing[0] + DAY))


def test_a_series_that_starts_after_the_first_point_is_never_back_filled():
    sessions = weekdays(0, 20)
    got = B.read(every_day(0, 20), closes(sessions[3:]), sessions, capital=CAPITAL)
    assert got.values is None and got.reason == B.LATE_START


def test_sessions_before_the_base_bar_are_not_gaps():
    sessions = weekdays(-30, 20)
    bars = closes([d for d in sessions if d >= day(-3)])
    got = B.read(every_day(0, 20), bars, sessions, capital=CAPITAL)
    assert got.reason is None and got.filled == 0


# ── The one-day slip ─────────────────────────────────────────────────────


def beta(points, strategy, bench):
    port = EquityCurve.from_pairs(list(zip(points, strategy)), Frequency.DAILY_CALENDAR)
    bm = EquityCurve.from_pairs(list(zip(points, bench)), Frequency.DAILY_CALENDAR)
    return compute_metrics_from_curve(port, bm)["comparison"]["beta"]


def test_beta_holds_only_when_the_index_takes_a_bhavcopy_runs_stamp():
    """A bhavcopy run carries each session a day early; an index stamped by its own date sits a day late."""
    rng = random.Random(7)
    trade_dates = weekdays(0, 560)
    index, legs, rows = 1000.0, 1.0, []
    leg_bars = {}
    for i, t in enumerate(trade_dates):
        r = rng.gauss(0, 0.01)
        index *= 1 + r
        legs *= 1 + 0.6 * r + rng.gauss(0, 0.004)
        rows.append((iso(t), t, index))
        if i:  # the legs start a session after the index, so even the late stamp has a base close
            leg_bars[t - DAY] = legs  # the bhavcopy clock
    sessions = sorted(leg_bars)
    points = list(range(sessions[0], sessions[-1] + DAY, DAY))
    strategy, last = [], None
    for p in points:
        last = leg_bars.get(p, last)
        strategy.append(last)
    end = points[-1]

    bars = B.on_sessions(B.index_bars(index_rows(rows), "bhavcopy", end).rows(), sessions)
    aligned = B.read(points, bars, sessions, capital=CAPITAL, clock=-DAY)
    assert beta(points, strategy, aligned.values) == pytest.approx(0.6, abs=0.06)

    # A day late: the index stamped by its own date. A day early: every bar a day before the legs' session.
    late = B.read(points, B.index_bars(index_rows(rows), "nse_charting", end).rows(), sessions, capital=CAPITAL)
    early = B.read(points, [(e - DAY, c) for e, c in bars], [s - DAY for s in sessions], capital=CAPITAL, clock=-DAY)
    for slipped in (late, early):
        assert slipped.values is not None
        assert abs(beta(points, strategy, slipped.values)) < 0.15


# ── What the result carries ──────────────────────────────────────────────


def result_with_points(epochs):
    br = BacktestResult("s", {}, "PORTFOLIO", "NSE", CAPITAL)
    for i, e in enumerate(epochs):
        br.add_equity_point(e, CAPITAL + i)
    return br


def test_a_benchmark_on_other_epochs_is_refused():
    br = result_with_points([day(0), day(1), day(2)])
    with pytest.raises(ValueError):
        br.set_benchmark_values([day(0), day(1), day(3)], [1.0, 2.0, 3.0])


def test_each_equity_point_carries_the_benchmarks_value():
    epochs = every_day(0, 30)
    br = result_with_points(epochs)
    br.set_benchmark_values(epochs, [CAPITAL * (1 + i / 100) for i in range(len(epochs))])
    points = br.to_dict()["equity_curve"]
    assert points[3]["benchmark"] == pytest.approx(CAPITAL * 1.03)
    assert br.to_dict()["benchmark"]["cagr"] > 0


def test_a_curve_without_a_benchmark_has_no_benchmark_on_its_points():
    br = result_with_points(every_day(0, 30))
    d = br.to_dict()
    assert "benchmark" not in d["equity_curve"][0]
    assert d["benchmark"] is None and d["comparison"] is None


def test_comparison_carries_the_correlation_from_twenty_periods():
    epochs = every_day(0, 40)
    rng = random.Random(3)
    bench, port = [100.0], [100.0]
    for _ in epochs[1:]:
        r = rng.gauss(0, 0.01)
        bench.append(bench[-1] * (1 + r))
        port.append(port[-1] * (1 + 2 * r))
    m = compute_metrics_from_curve(EquityCurve.from_pairs(list(zip(epochs, port)), Frequency.DAILY_CALENDAR),
                                   EquityCurve.from_pairs(list(zip(epochs, bench)), Frequency.DAILY_CALENDAR))
    assert m["comparison"]["correlation"] == pytest.approx(1.0, abs=1e-6)
    short = compute_metrics_from_curve(
        EquityCurve.from_pairs(list(zip(epochs[:10], port[:10])), Frequency.DAILY_CALENDAR),
        EquityCurve.from_pairs(list(zip(epochs[:10], bench[:10])), Frequency.DAILY_CALENDAR))
    assert short["comparison"]["correlation"] is None


# ── Fetching ─────────────────────────────────────────────────────────────


def calendar_frame(epochs):
    return counts([(e, 2000) for e in epochs])


def index_frame(rows, name="NIFTY 50", currency="INR"):
    return pl.DataFrame({"date": [iso(e) for e, _ in rows], "date_epoch": [e for e, _ in rows],
                         "close": [c for _, c in rows], "name": [name] * len(rows),
                         "currency": [currency] * len(rows)},
                        schema={"date": pl.Utf8, "date_epoch": pl.Int64, "close": pl.Float64,
                                "name": pl.Utf8, "currency": pl.Utf8})


INDEX_WINDOW = re.compile(r"dateEpoch >= (-?\d+) AND p\.dateEpoch <= (-?\d+)")
# Every table a benchmark may read: fmp's indices, splits and profile, and the providers' price tables.
ALLOWED = {"fmp.index_prices_daily", "fmp.index_list", "fmp.splits_calendar", "fmp.profile",
           "nse.nse_charting_day", "nse.nse_bhavcopy_historical", "fmp.stock_eod"}


def answering(index=None, calendar=None, splits=None, fail=False):
    """An answer(sql, format) for stub_queries, by the table the SQL reads."""
    def answer(sql, fmt):
        if fail:
            raise CetaResearchError("https://example.invalid/secret failed")
        tables = provenance.tables(sql)
        if "fmp.index_prices_daily" in tables:
            lo, hi = map(int, INDEX_WINDOW.search(sql).groups())
            frame = index if index is not None else index_frame([])
            return parquet_bytes(frame.filter(pl.col("date_epoch").is_between(lo, hi)))
        if "fmp.splits_calendar" in tables:
            return parquet_bytes(splits if splits is not None else pl.DataFrame(
                schema={"symbol": pl.Utf8, "ex_epoch": pl.Int64, "ex_date": pl.Utf8, "num": pl.Float64,
                        "den": pl.Float64}))
        return parquet_bytes(calendar if calendar is not None else calendar_frame([]))
    return answer


NO_TICKS = pl.DataFrame()


def fetch_read(ref, provider="nse_charting", exchanges=("NSE",), data_provider=None, ticks=NO_TICKS):
    """The benchmark ref names for a run on day(0) to day(30), read at every day."""
    bm = B.Benchmark.fetch(ref, provider, data_provider, ticks, list(exchanges), day(0), day(30))
    return bm.read(every_day(0, 30), CAPITAL)


def test_an_index_benchmark_reads_only_the_allowed_tables(monkeypatch):
    sessions = weekdays(0, 30)
    sent = stub_queries(monkeypatch, answering(index=index_frame(closes(sessions)),
                                               calendar=calendar_frame(sessions)))
    values, meta = fetch_read("INDEX:NSEI")
    assert values is not None
    assert meta["ref"] == "INDEX:NSEI" and meta["name"] == "NIFTY 50" and meta["kind"] == "index"
    assert meta["currency"] == "INR" and meta["table"] == "fmp.index_prices_daily"
    assert meta["base_date"] == "2024-01-01" and meta["filled_sessions"] == 0 and meta["reason"] is None
    assert meta["dividends"] == B.DIVIDENDS["index"]
    read = {t for sql in sent for t in provenance.tables(sql)}
    assert read <= ALLOWED and "fmp.index_prices_daily" in read
    assert not any(";" in sql for sql in sent)


def test_an_index_in_another_currency_gives_no_benchmark_and_names_both(monkeypatch):
    sessions = weekdays(0, 30)
    stub_queries(monkeypatch, answering(index=index_frame(closes(sessions), name="S&P 500", currency="USD"),
                                        calendar=calendar_frame(sessions)))
    values, meta = fetch_read("INDEX:GSPC")
    assert values is None
    assert meta["reason"] == B.CURRENCY.format(benchmark="USD", run="INR")


def test_an_index_with_no_rows_gives_no_benchmark(monkeypatch):
    stub_queries(monkeypatch, answering(calendar=calendar_frame(weekdays(0, 30))))
    values, meta = fetch_read("INDEX:NOPE")
    assert values is None and meta["reason"] == B.NO_DATA


def test_a_failed_read_gives_no_benchmark_and_no_error_text(monkeypatch):
    stub_queries(monkeypatch, answering(fail=True))
    values, meta = fetch_read("INDEX:NSEI")
    assert values is None and meta["reason"] == B.FETCH_FAILED


@pytest.mark.parametrize("ref, exchanges, provider, reason", [
    ("BSE:TCS", ["NSE"], "nse_charting", B.OTHER_EXCHANGE),
    ("INDEX:NSEI", ["NSE", "BSE"], "nse_charting", B.ONE_EXCHANGE),
    ("INDEX:NSEI", ["NSE"], "parquet", B.NO_CLOCK),
    ("INDEX:NSEI", ["JPX"], "cr", B.NO_CURRENCY),
])
def test_a_benchmark_the_run_cant_compare_gives_no_benchmark(monkeypatch, ref, exchanges, provider, reason):
    sent = stub_queries(monkeypatch, answering(index=index_frame(closes(weekdays(0, 30))),
                                               calendar=calendar_frame(weekdays(0, 30))))
    values, meta = fetch_read(ref, provider, exchanges)
    assert values is None and meta["reason"] == reason
    if reason != B.NO_CURRENCY:
        assert sent == []


def test_no_reference_no_benchmark(monkeypatch):
    sent = stub_queries(monkeypatch, answering())
    assert B.Benchmark.fetch("", "nse_charting", None, NO_TICKS, ["NSE"], day(0), day(30)) is None
    assert sent == []


class OneSymbolProvider:
    """A run's data provider holding NIFTYBEES with a raw 10:1 split on day(14), and a second symbol."""

    def __init__(self, epochs):
        self.epochs = epochs
        self.asked = []

    def fetch_ohlcv(self, exchanges, symbols=None, start_epoch=None, end_epoch=None, prefetch_days=400):
        self.asked.append((tuple(exchanges), tuple(symbols or ())))
        rows = []
        for sym in ("NIFTYBEES", "OTHER"):
            for e in self.epochs:
                c = 200.0 if e < day(14) else 20.0
                rows.append({"date_epoch": e, "open": c, "high": c, "low": c, "close": c, "average_price": c,
                             "volume": 1000.0, "symbol": sym, "instrument": f"NSE:{sym}", "exchange": "NSE"})
        return pl.DataFrame(rows)


def test_a_symbol_benchmark_comes_from_the_runs_provider_split_adjusted(monkeypatch):
    sessions = weekdays(0, 30)
    splits = pl.DataFrame({"symbol": ["NIFTYBEES"], "ex_epoch": [day(14)], "ex_date": [iso(day(14))],
                           "num": [10.0], "den": [1.0]})
    sent = stub_queries(monkeypatch, answering(calendar=calendar_frame(sessions), splits=splits))
    provider = OneSymbolProvider(sessions)
    values, meta = fetch_read("NSE:NIFTYBEES", data_provider=provider)
    assert provider.asked == [(("NSE",), ("NIFTYBEES",))], "the run's own fetch didn't hold it"
    assert values == [CAPITAL] * 31  # the split no longer reads as a -90% day
    assert meta["kind"] == "symbol" and meta["table"] == "nse.nse_charting_day" and meta["currency"] == "INR"
    assert meta["dividends"] == B.DIVIDENDS["symbol"] and "demerger" in meta["dividends"]
    assert {t for sql in sent for t in provenance.tables(sql)} <= ALLOWED


def test_a_symbol_the_runs_own_fetch_holds_is_read_from_it(monkeypatch):
    sessions = weekdays(0, 30)
    stub_queries(monkeypatch, answering(calendar=calendar_frame(sessions)))
    provider = OneSymbolProvider(sessions)
    values, meta = fetch_read("NSE:OTHER", data_provider=provider, ticks=provider.fetch_ohlcv(["NSE"]))
    assert len(provider.asked) == 1, "no second fetch"
    assert meta["reason"] is None and values[0] == CAPITAL


def test_tick_data_without_instruments_is_not_read_as_the_benchmark(monkeypatch):
    sessions = weekdays(0, 30)
    stub_queries(monkeypatch, answering(calendar=calendar_frame(sessions)))
    provider = OneSymbolProvider(sessions)
    ticks = provider.fetch_ohlcv(["NSE"]).drop("instrument")
    fetch_read("NSE:NIFTYBEES", data_provider=provider, ticks=ticks)
    assert provider.asked[1:] == [(("NSE",), ("NIFTYBEES",))], "the run's rows were taken for the benchmark"


def test_a_filtered_runs_suspended_symbol_leaves_the_sessions_whole(monkeypatch):
    """The calendar counts the provider's whole exchange, so a run on one symbol that halts keeps every session."""
    sessions = weekdays(0, 30)
    stub_queries(monkeypatch, answering(index=index_frame(closes(sessions)), calendar=calendar_frame(sessions)))
    halted = OneSymbolProvider([s for s in sessions if not day(8) <= s <= day(19)]).fetch_ohlcv(["NSE"])
    values, meta = fetch_read("INDEX:NSEI", ticks=halted)
    assert meta["reason"] is None and meta["filled_sessions"] == 0
    assert len(set(values[8:20])) == len([s for s in sessions if day(8) <= s <= day(19)])


class StampedProvider:
    """A run's provider holding NIFTYBEES at the given stamps, cut to the asked window as the real ones are."""

    def __init__(self, closes_by_stamp):
        self.closes = closes_by_stamp

    def fetch_ohlcv(self, exchanges, symbols=None, start_epoch=None, end_epoch=None, prefetch_days=400):
        rows = [{"date_epoch": e, "open": c, "high": c, "low": c, "close": c, "average_price": c, "volume": 1000.0,
                 "symbol": "NIFTYBEES", "instrument": "NSE:NIFTYBEES", "exchange": "NSE"}
                for e, c in sorted(self.closes.items()) if start_epoch - prefetch_days * DAY <= e <= end_epoch]
        return pl.DataFrame(rows)


@pytest.mark.parametrize("kind", ["index", "symbol"])
@pytest.mark.parametrize("provider", ["nse_charting", "cr", "bhavcopy"])
def test_each_provider_reads_the_benchmark_in_its_own_clock(monkeypatch, provider, kind):
    """A run on day(0) to day(30). The trade sessions are the weekdays to day(31), the session a bhavcopy run's last
    day carries, less a holiday on day(10) that the index still files a bar for."""
    clock = B.CLOCK[provider]
    by_trade_date = {t: 100.0 + i for i, t in enumerate(weekdays(0, 31))}
    sessions = [t for t in by_trade_date if t != day(10)]
    sent = stub_queries(monkeypatch, answering(index=index_frame(sorted(by_trade_date.items())),
                                               calendar=calendar_frame([t + clock for t in sessions])))
    legs = StampedProvider({t + clock: by_trade_date[t] for t in sessions})
    values, meta = fetch_read("INDEX:NSEI" if kind == "index" else "NSE:NIFTYBEES", provider, data_provider=legs)

    bars = [(t + clock, by_trade_date[t]) for t in sessions]
    close_at = lambda p: [c for e, c in bars if e <= p][-1]  # noqa: E731
    points = every_day(0, 30)
    assert values == pytest.approx([CAPITAL * close_at(p) / close_at(points[0]) for p in points])
    assert meta["reason"] is None and meta["filled_sessions"] == 0
    assert meta["base_date"] == ("2024-01-02" if provider == "bhavcopy" else "2024-01-01")
    assert {t for sql in sent for t in provenance.tables(sql)} <= ALLOWED


def test_the_cr_calendar_counts_a_floored_stamp_on_its_own_day(monkeypatch):
    floored = [d - 400 for d in weekdays(0, 10)]
    stub_queries(monkeypatch, answering(calendar=calendar_frame(floored)))
    assert B.fetch_sessions("cr", "NSE", day(0), day(10)) == weekdays(0, 10)


def test_the_cr_provider_puts_each_bar_at_its_days_midnight_once(monkeypatch):
    rows = pl.DataFrame({"date_epoch": [day(0), day(1) - 400, day(1), day(2) - 600],
                         "open": [1.0, 2.0, 2.0, 3.0], "high": [1.0, 2.0, 2.0, 3.0], "low": [1.0, 2.0, 2.0, 3.0],
                         "close": [1.0, 2.0, 2.0, 3.0], "average_price": [1.0, 2.0, 2.0, 3.0],
                         "volume": [1.0, 1.0, 1.0, 1.0], "symbol": ["TCS.NS"] * 4})
    stub_queries(monkeypatch, lambda sql, fmt: parquet_bytes(rows))
    df = CRDataProvider(format="parquet").fetch_ohlcv(["NSE"], ["TCS"], start_epoch=day(0), end_epoch=day(5),
                                                       prefetch_days=0)
    assert df["date_epoch"].to_list() == [day(0), day(1), day(2)]
    assert df["close"].to_list() == [1.0, 2.0, 3.0]


# ── US runs on the cr provider ───────────────────────────────────────────


@pytest.mark.parametrize("provider, exchange, want", [
    ("cr", "US", True),
    ("cr", "NASDAQ", True),
    ("cr", "NYSE", True),
    ("cr", "AMEX", True),
    ("cr", "NSE", True),
    ("cr", "UNKNOWN", False),
    ("parquet", "US", False),
])
def test_has_calendar_supports_cr_us_exchanges(provider, exchange, want):
    assert B.has_calendar(provider, exchange) is want


def test_cr_us_calendar_joins_profile_and_normalizes_stamps(monkeypatch):
    floored = [d - 400 for d in weekdays(0, 10)]
    bounds = re.compile(r"e\.dateEpoch >= (-?\d+) AND e\.dateEpoch <= (-?\d+)")

    def bounded_calendar(sql, fmt):
        lo, hi = map(int, bounds.search(sql).groups())
        return parquet_bytes(calendar_frame(floored).filter(pl.col("epoch").is_between(lo, hi)))

    sent = stub_queries(monkeypatch, bounded_calendar)
    assert B.fetch_sessions("cr", "US", day(0), day(10)) == weekdays(0, 10)
    assert len(sent) == 1
    assert "p.exchange IN ('AMEX', 'NASDAQ', 'NYSE')" in sent[0]
    assert f"e.dateEpoch >= {day(0) - DAY} AND e.dateEpoch <= {day(10) + DAY}" in sent[0]
    assert "symbol LIKE '%'" not in sent[0]
    assert set(provenance.tables(sent[0])) == {"fmp.stock_eod", "fmp.profile"}
    assert set(provenance.tables(sent[0])) <= ALLOWED


@pytest.mark.parametrize("exchange", ["NASDAQ", "NYSE", "AMEX"])
def test_cr_single_us_exchange_calendar_filters_only_that_exchange(monkeypatch, exchange):
    sessions = weekdays(0, 10)
    sent = stub_queries(monkeypatch, answering(calendar=calendar_frame(sessions)))
    assert B.fetch_sessions("cr", exchange, day(0), day(10)) == sessions
    assert len(sent) == 1
    assert f"p.exchange IN ('{exchange}')" in sent[0]
    assert "symbol LIKE '%'" not in sent[0]
    assert set(provenance.tables(sent[0])) <= ALLOWED


def _us_eod_rows(symbol, epochs, start=100.0):
    return pl.DataFrame({
        "date_epoch": epochs,
        "open": [start + i for i in range(len(epochs))],
        "high": [start + i for i in range(len(epochs))],
        "low": [start + i for i in range(len(epochs))],
        "close": [start + i for i in range(len(epochs))],
        "average_price": [start + i for i in range(len(epochs))],
        "volume": [1000.0] * len(epochs),
        "symbol": [symbol] * len(epochs),
    })


def _us_stub(calendar, eod_by_symbol=None, index=None):
    base = answering(index=index, calendar=calendar)

    def answer(sql, fmt):
        tables = provenance.tables(sql)
        if eod_by_symbol and tables == ["fmp.stock_eod"] and "GROUP BY" not in sql:
            for sym, frame in eod_by_symbol.items():
                if f"'{sym}'" in sql:
                    return parquet_bytes(frame)
            return parquet_bytes(pl.DataFrame())
        return base(sql, fmt)

    return answer


@pytest.mark.parametrize("exchange, ref, sym", [
    ("US", "US:SPY", "SPY"),
    ("NASDAQ", "NASDAQ:QQQ", "QQQ"),
])
def test_cr_us_symbol_benchmark_fetches_via_provider(monkeypatch, exchange, ref, sym):
    sessions = weekdays(0, 30)
    other_ticks = _us_eod_rows("OTHER", sessions, start=500.0).with_columns(
        pl.lit("US").alias("exchange"),
        pl.lit("US:OTHER").alias("instrument"),
    )
    sent = stub_queries(monkeypatch, _us_stub(calendar_frame(sessions), {sym: _us_eod_rows(sym, sessions)}))
    provider = CRDataProvider(format="parquet")
    values, meta = fetch_read(ref, provider="cr", exchanges=(exchange,), data_provider=provider, ticks=other_ticks)
    assert values is not None
    assert values[0] == CAPITAL
    assert values[-1] == pytest.approx(CAPITAL * (100.0 + len(sessions) - 1) / 100.0)
    assert meta["ref"] == ref and meta["kind"] == "symbol" and meta["table"] == "fmp.stock_eod"
    assert meta["currency"] == "USD" and meta["filled_sessions"] == 0 and meta["reason"] is None
    assert {t for sql in sent for t in provenance.tables(sql)} <= ALLOWED


@pytest.mark.parametrize("exchange, ref, sym", [
    ("US", "US:SPY", "SPY"),
    ("NASDAQ", "NASDAQ:QQQ", "QQQ"),
])
def test_cr_us_symbol_benchmark_reuses_tick_data_without_refetch(monkeypatch, exchange, ref, sym):
    """CRDataProvider stamps all US symbols as US:<symbol>, including on NASDAQ/NYSE/AMEX runs."""
    sessions = weekdays(0, 30)
    target = _us_eod_rows(sym, sessions, start=100.0).with_columns(
        pl.lit("US").alias("exchange"),
        pl.lit(f"US:{sym}").alias("instrument"),
    )
    distractor = _us_eod_rows("OTHER", sessions, start=500.0).with_columns(
        pl.lit(500.0).alias("close"),
        pl.lit("US").alias("exchange"),
        pl.lit("US:OTHER").alias("instrument"),
    )
    ticks = pl.concat([distractor, target])

    class MustNotFetch:
        def fetch_ohlcv(self, **kw):
            raise AssertionError("benchmark symbol was already in tick data")

    sent = stub_queries(monkeypatch, answering(calendar=calendar_frame(sessions)))
    values, meta = fetch_read(ref, provider="cr", exchanges=(exchange,), data_provider=MustNotFetch(), ticks=ticks)
    assert values is not None and values[0] == CAPITAL
    assert values[-1] == pytest.approx(CAPITAL * (100.0 + len(sessions) - 1) / 100.0)
    assert meta["currency"] == "USD" and meta["filled_sessions"] == 0 and meta["reason"] is None
    assert {t for sql in sent for t in provenance.tables(sql)} <= ALLOWED


@pytest.mark.parametrize("exchange", ["US", "NASDAQ"])
def test_cr_us_usd_index_benchmark_aligns_to_us_sessions(monkeypatch, exchange):
    holiday = day(10)
    all_days = weekdays(0, 30)
    sessions = [d for d in all_days if d != holiday]
    rows = [(d, 999.0 if d == holiday else 100.0 + i) for i, d in enumerate(all_days)]
    sent = stub_queries(monkeypatch, answering(
        index=index_frame(rows, name="NASDAQ Composite", currency="USD"),
        calendar=calendar_frame(sessions),
    ))
    values, meta = fetch_read("INDEX:IXIC", provider="cr", exchanges=(exchange,))
    assert values is not None
    assert values[0] == CAPITAL
    assert values[10] == values[9]  # US holiday bar from index is dropped
    assert meta["ref"] == "INDEX:IXIC" and meta["name"] == "NASDAQ Composite"
    assert meta["currency"] == "USD" and meta["filled_sessions"] == 0 and meta["reason"] is None
    read = {t for sql in sent for t in provenance.tables(sql)}
    assert read <= ALLOWED and "fmp.profile" in read


def test_cr_us_rejects_non_usd_index(monkeypatch):
    sessions = weekdays(0, 30)
    stub_queries(monkeypatch, answering(
        index=index_frame(closes(sessions), name="NIFTY 50", currency="INR"),
        calendar=calendar_frame(sessions),
    ))
    values, meta = fetch_read("INDEX:NSEI", provider="cr", exchanges=("US",))
    assert values is None
    assert meta["reason"] == B.CURRENCY.format(benchmark="INR", run="USD")


def test_us_cr_pipeline_run_produces_benchmark_and_comparison(monkeypatch):
    cfg = yaml.safe_load(MINIMAL_CONFIG)
    cfg["static"]["data_provider"] = "cr"
    cfg["static"]["benchmark"] = "US:SPY"
    cfg["scanner"]["instruments"] = [[{"exchange": "US", "symbols": []}]]

    us_ticks = make_deterministic_data().with_columns(
        pl.lit("US").alias("exchange"),
        (pl.lit("US:") + pl.col("symbol")).alias("instrument"),
    )
    epochs = us_ticks["date_epoch"].unique().sort().to_list()
    spy_ticks = _us_eod_rows("SPY", epochs, start=400.0).with_columns(
        pl.lit("US").alias("exchange"),
        pl.lit("US:SPY").alias("instrument"),
    )

    class FakeUSProvider:
        def fetch_ohlcv(self, exchanges, symbols=None, **kw):
            if symbols == ["SPY"]:
                return spy_ticks
            return us_ticks

    sent = stub_queries(monkeypatch, answering(calendar=calendar_frame(epochs)))
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(cfg, f)
    try:
        out = run_pipeline(f.name, data_provider=FakeUSProvider())._to_dict()
    finally:
        os.unlink(f.name)

    meta = out["meta"]["benchmark"]
    assert meta["ref"] == "US:SPY" and meta["currency"] == "USD"
    assert meta["risk_free_rate"] == out["provenance"]["config"]["static"]["risk_free_rate"] == 0.02
    assert meta["table"] == "fmp.stock_eod" and meta["reason"] is None
    top = out["detailed"][0]
    assert top["benchmark"] is not None and top["comparison"]["beta"] is not None
    assert all("benchmark" in p for p in top["equity_curve"])
    assert top["equity_curve"][0]["benchmark"] == pytest.approx(CAPITAL)
    assert top["equity_curve"][-1]["benchmark"] == pytest.approx(CAPITAL * (400.0 + len(epochs) - 1) / 400.0)
    assert any("p.exchange IN ('AMEX', 'NASDAQ', 'NYSE')" in sql for sql in sent)
    assert {t for sql in sent for t in provenance.tables(sql)} <= ALLOWED


# ── A pipeline run ───────────────────────────────────────────────────────


def run_minimal(monkeypatch, benchmark=None, index=None, **static):
    cfg = yaml.safe_load(MINIMAL_CONFIG)
    cfg["static"].update(data_provider="nse_charting", **static)
    if benchmark is None:
        del cfg["static"]["benchmark"]
    else:
        cfg["static"]["benchmark"] = benchmark
    cfg["simulation"]["max_positions"] = [3, 5]
    epochs = make_deterministic_data()["date_epoch"].unique().sort().to_list()
    sent = stub_queries(monkeypatch, answering(index=index, calendar=calendar_frame(epochs)))
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(cfg, f)
    try:
        return run_pipeline(f.name, data_provider=FakeProvider())._to_dict(), sent
    finally:
        os.unlink(f.name)


@pytest.mark.parametrize("static, rate", [
    ({}, 0.065), ({"risk_free_rate": 0}, 0), ({"risk_free_rate": -0.01}, -0.01),
])
def test_each_config_uses_the_reported_rate_for_its_metrics(monkeypatch, static, rate):
    out, _ = run_minimal(monkeypatch, "NSE:SYM0", **static)
    meta = out["meta"]["benchmark"]
    assert meta["ref"] == "NSE:SYM0" and meta["reason"] is None
    assert meta["risk_free_rate"] == out["provenance"]["config"]["static"]["risk_free_rate"] == rate
    assert out["provenance"]["config"]["static"]["benchmark"] == "NSE:SYM0"
    assert len(out["detailed"]) == 2
    for row in out["detailed"]:
        summary, benchmark, comparison = row["summary"], row["benchmark"], row["comparison"]
        assert all("benchmark" in p for p in row["equity_curve"])
        excess = summary["cagr"] - rate
        assert comparison["alpha"] == pytest.approx(excess - comparison["beta"] * (benchmark["cagr"] - rate))
        frequency = Frequency[row["equity_curve_frequency"]]
        periods = frequency.periods_per_year
        for field, metrics in (("value", summary), ("benchmark", benchmark)):
            volatility = metrics["annualized_volatility"]
            assert metrics["sharpe_ratio"] == pytest.approx((metrics["cagr"] - rate) / volatility)

            # Published equity points are rounded to cents.
            points = [(p["epoch"], p[field]) for p in row["equity_curve"]]
            returns = EquityCurve.from_pairs(points, frequency).period_returns()
            arithmetic = sum(returns) * periods / len(returns)
            assert metrics["sharpe_ratio_arithmetic"] == pytest.approx((arithmetic - rate) / volatility, rel=1e-5)
            downside = sum(min(r - rate / periods, 0) ** 2 for r in returns)
            deviation = (periods * downside / (len(returns) - 1)) ** 0.5
            assert metrics["sortino_ratio"] == pytest.approx((metrics["cagr"] - rate) / deviation, rel=1e-5)


def test_restoring_the_previous_rate_changes_ratios_without_changing_trades(monkeypatch):
    current, _ = run_minimal(monkeypatch, "NSE:SYM0")
    previous, _ = run_minimal(monkeypatch, "NSE:SYM0", risk_free_rate=0.02)
    assert previous["meta"]["benchmark"]["risk_free_rate"] == 0.02
    for new, old in zip(current["detailed"], previous["detailed"], strict=True):
        assert new["trades"] == old["trades"]
        assert new["equity_curve"] == old["equity_curve"]
        assert new["summary"]["sharpe_ratio"] < old["summary"]["sharpe_ratio"]


def test_default_nse_index_tracks_each_equity_point_across_a_sweep(monkeypatch):
    epochs = sorted(set(make_deterministic_data()["date_epoch"]))
    # The index skips one session, then falls. The missing point must keep the previous close.
    rows = [(e, 200.0 + i if i < 10 else 180.0 + i) for i, e in enumerate(epochs) if i != 9]
    out, sent = run_minimal(monkeypatch, index=index_frame(rows))
    assert len(sent) == 2 and "'^NSEI'" in sent[0]
    meta = out["meta"]["benchmark"]
    assert meta["ref"] == out["provenance"]["config"]["static"]["benchmark"] == "INDEX:NSEI"
    assert meta["risk_free_rate"] == 0.065
    assert meta["base_date"] == iso(epochs[0]) and meta["filled_sessions"] == 1 and meta["reason"] is None
    expected = dict(rows)
    expected[epochs[9]] = expected[epochs[8]]
    assert len(out["detailed"]) == 2
    for row in out["detailed"]:
        curve = row["equity_curve"]
        assert [p["epoch"] for p in curve] == epochs
        assert [p["benchmark"] for p in curve] == [CAPITAL * expected[e] / 200 for e in epochs]
        assert row["benchmark"]["cagr"] > 0 and row["comparison"]["beta"] is not None


def test_missing_default_index_reports_a_reason_unless_explicitly_disabled(monkeypatch):
    out, sent = run_minimal(monkeypatch)
    assert len(sent) == 1 and out["meta"]["benchmark"]["reason"] == B.NO_DATA
    assert out["meta"]["benchmark"]["risk_free_rate"] == 0.065
    assert out["provenance"]["warnings"] == [{"code": "benchmark_unreadable", "count": 1}]
    for row in out["detailed"]:
        assert row["benchmark"] is None and row["comparison"] is None
        assert all("benchmark" not in p for p in row["equity_curve"])

    out, sent = run_minimal(monkeypatch, "")
    assert "benchmark" not in out["meta"]
    assert out["detailed"][0]["benchmark"] is None and out["detailed"][0]["comparison"] is None
    for summary in out["all_configs"]:
        assert summary["sharpe_ratio"] == pytest.approx((summary["cagr"] - 0.065) / summary["annualized_volatility"])
    assert sent == []
