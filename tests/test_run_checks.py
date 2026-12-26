"""What engine/run_checks.py says about a run's prices: symbols, start, end, gaps and thin days."""

import polars as pl
import pytest

from engine import run_checks
from engine.benchmark import MAX_GAP
from engine.calendar import get_calendar
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from lib import provenance

START, END = 1735689600, 1767139200  # 2025-01-01, 2025-12-31 UTC: a year the NSE holiday list covers
SESSIONS = get_calendar("NSE").trading_day_epochs(START, END)
SYMBOLS = [f"S{i}" for i in range(10)]


@pytest.fixture(autouse=True)
def current():
    run = provenance.Run({}, "P")
    yield run
    provenance._current = None


def bars(epochs, symbols=SYMBOLS, exchange="NSE"):
    return pl.DataFrame([{"date_epoch": e, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "average_price": 1.0,
                          "volume": 1.0, "symbol": s, "instrument": f"{exchange}:{s}", "exchange": exchange}
                         for e in epochs for s in symbols])


def found(df, symbols=(), provider="nse_charting", exchange="NSE", start=START, end=END, now=END + 400 * DAY):
    provenance._current.warnings.clear()
    run_checks.check_prices(df, provider, [exchange], symbols, start, end, now=now)
    return dict(provenance._current.warnings)


def test_a_whole_year_of_prices_says_nothing():
    assert found(bars(SESSIONS), SYMBOLS) == {}


def test_listed_symbols_with_no_bar_in_the_window_are_counted():
    before = bars([START - 5 * DAY], ["OLD"])
    assert found(pl.concat([before, bars(SESSIONS)]), [*SYMBOLS, "OLD", "NOPE"]) == {"symbols_missing": 2}


@pytest.mark.parametrize("close", [None, 0.0, float("nan")])
def test_a_listed_symbol_whose_closes_are_no_price_is_missing(close):
    unpriced = bars(SESSIONS, ["S0"]).with_columns(pl.lit(close, pl.Float64).alias("close"))
    assert found(pl.concat([unpriced, bars(SESSIONS, SYMBOLS[1:])]), SYMBOLS) == {"symbols_missing": 1}


@pytest.mark.parametrize("cut,code", [
    (lambda n: SESSIONS[n:], "prices_start_late"),
    (lambda n: SESSIONS[:-n], "prices_end_early"),
    (lambda n: SESSIONS[:100] + SESSIONS[100 + n:], "prices_have_gaps"),
])
def test_more_than_the_benchmarks_gap_is_said_and_no_less(cut, code):
    assert found(bars(cut(MAX_GAP))) == {}
    assert found(bars(cut(MAX_GAP + 1))) == {code: MAX_GAP + 1}


def test_two_long_gaps_add_up_and_a_short_one_stays_out():
    days = [e for i, e in enumerate(SESSIONS) if not (50 <= i < 57 or 100 <= i < 108 or 150 <= i < 153)]
    assert found(bars(days)) == {"prices_have_gaps": 15}


def test_no_bar_in_the_window_is_one_late_start():
    assert found(bars([START - 9 * DAY])) == {"prices_start_late": len(SESSIONS)}


def test_an_end_date_still_to_come_is_no_early_end():
    today = SESSIONS[150]
    assert found(bars(SESSIONS[:150]), now=today) == {}


def test_bhavcopys_clock_files_each_session_a_day_earlier():
    assert found(bars([e - DAY for e in SESSIONS]), provider="bhavcopy", start=START - DAY, end=END - DAY) == {}


def test_an_exchange_with_no_calendar_counts_weekdays_and_allows_a_long_holiday():
    weekdays = [e for e in range(START, END + 1, DAY) if (e // DAY + 3) % 7 < 5]
    holed = lambda n: bars(weekdays[:100] + weekdays[100 + n:], exchange="JPX")  # noqa: E731
    assert found(holed(2 * MAX_GAP), provider="cr", exchange="JPX") == {}
    assert found(holed(2 * MAX_GAP + 1), provider="cr", exchange="JPX") == {"prices_have_gaps": 2 * MAX_GAP + 1}


def test_a_window_from_long_ago_is_no_error():
    assert "prices_start_late" in found(bars(SESSIONS), start=-62_135_596_800)


def without_close(df, epochs):
    return df.with_columns(pl.when(pl.col("date_epoch").is_in(epochs)).then(None).otherwise(pl.col("close"))
                           .alias("close"))


def test_thin_days_count_from_the_start_date_on():
    stray = bars([START - 2 * DAY, 1737849600], ["S0", "S1"])  # 2025-01-26, a Sunday
    df = pl.concat([bars([START - i * DAY for i in range(3, 40)]), stray, bars(SESSIONS)])
    assert found(df) == {"thin_session": 1}


def test_a_day_with_few_complete_bars_is_thin():
    assert found(without_close(bars(SESSIONS), [SESSIONS[60]])) == {"thin_session": 1}


@pytest.mark.parametrize("symbols", [SYMBOLS, ["S0"]])
def test_a_stretch_with_no_close_at_all_is_thin_and_a_gap(symbols):
    df = without_close(bars(SESSIONS, symbols), SESSIONS[60:90])
    assert found(df) == {"prices_have_gaps": 30, "thin_session": 30}


def test_one_of_two_symbols_missing_is_not_thin():
    df = pl.concat([bars(SESSIONS, ["S0"]), bars(SESSIONS[::2], ["S1"])])
    assert found(df) == {}
