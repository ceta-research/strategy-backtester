"""Tests for charting_repairs.SPLITS_SQL: the query itself, run in sqlite3 on small calendar and profile tables."""

import sqlite3
from datetime import datetime, timezone

import polars as pl
import pytest

from engine import benchmark
from engine import charting_repairs as R
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from tests.api_stub import parquet_bytes, stub_queries

SCHEMA = {"symbol": pl.Utf8, "ex_epoch": pl.Int64, "ex_date": pl.Utf8, "num": pl.Float64, "den": pl.Float64}
EX_DATE = "2021-07-26"
EX = int(datetime.fromisoformat(EX_DATE).replace(tzinfo=timezone.utc).timestamp())


def run_sql(sql, calendar, profile=()):
    """sql's answer as a frame. calendar rows are (listing, num, den), on EX_DATE unless a day
    offset follows; profile rows (listing, isin)."""
    db = sqlite3.connect(":memory:")
    db.execute("ATTACH ':memory:' AS fmp")
    db.execute("CREATE TABLE fmp.splits_calendar (symbol TEXT, dateEpoch INTEGER, date TEXT, numerator REAL, denominator REAL)")
    db.execute("CREATE TABLE fmp.profile (symbol TEXT, isin TEXT)")
    db.executemany("INSERT INTO fmp.splits_calendar VALUES (?, ?, ?, ?, ?)",
                   [(listing, EX + DAY * sum(later), EX_DATE, num, den) for listing, num, den, *later in calendar])
    db.executemany("INSERT INTO fmp.profile VALUES (?, ?)", profile)
    rows = db.execute(sql).fetchall()
    db.close()
    return pl.DataFrame(rows, schema=SCHEMA, orient="row")


def ratios(calendar, profile=()):
    """What the query lists, as sorted (symbol, num, den)."""
    return sorted(run_sql(R.SPLITS_SQL, calendar, profile).select("symbol", "num", "den").rows())


# A Bombay row needs its own profile: without one nothing says whose it is.
AAA = [("AAA.NS", "INE000A01018"), ("AAA.BO", "INE000A01018")]


def falling_to(share, symbol="AAA"):
    """Twenty bars around EX: 100 before it, share of that from it on."""
    closes = [100.0] * 10 + [100.0 * share] * 10
    return pl.DataFrame([{"symbol": symbol, "date_epoch": EX + (d - 10) * DAY, "open": c, "high": c, "low": c, "close": c,
                          "average_price": c, "volume": 1000.0} for d, c in enumerate(closes)])


def repaired(share, calendar):
    df, info = R.repair(falling_to(share), run_sql(R.SPLITS_SQL, calendar, AAA))
    return df.sort("date_epoch")["close"].to_list(), info["events"]["raw_ratio"].to_list()


def test_a_listed_row_keeps_every_ratio_but_an_empty_one():
    calendar = [("AAA.NS", 2.0, 1.0), ("M&M.NS", 11.0, 10.0), ("CCC-D.NS", 1.0, 10.0),
                ("ZERO.NS", 0.0, 1.0), ("ZERO.NS", 2.0, 0.0), ("BELOW.NS", -2.0, 1.0), ("SAME.NS", 1.0, 1.0),
                ("NONE.NS", None, 1.0), ("AAPL", 4.0, 1.0), ("VOD.L", 2.0, 1.0)]
    assert ratios(calendar) == [("AAA", 2.0, 1.0), ("CCC-D", 1.0, 10.0), ("M&M", 11.0, 10.0)]


def test_a_bombay_row_counts_from_three_for_two_up():
    calendar = [("AAA.BO", 3.0, 2.0), ("AAA.BO", 10.0, 1.0), ("AAA.BO", 1.4, 1.0), ("AAA.BO", 5.0, 4.0),
                ("AAA.BO", 1.0, 5.0), ("AAA.BO", 2.0, 0.0), ("AAA.BO", -1.0, -2.0)]
    assert ratios(calendar, AAA) == [("AAA", 3.0, 2.0), ("AAA", 10.0, 1.0)]


def test_a_bombay_row_of_another_company_with_the_ticker_is_left_out():
    """A company whose split changed its ISIN is still the same one, and a ticker with no NSE profile has no rival."""
    profile = [("AAA.NS", "INE985W01018"), ("AAA.BO", "INE146E01015"), ("BBB.NS", "INE484C01022"),
               ("BBB.BO", "INE484C01139"), ("CCC.BO", "INE887D01024")]
    calendar = [("AAA.NS", 2.0, 1.0), ("AAA.BO", 10.0, 1.0), ("BBB.BO", 5.0, 1.0), ("CCC.BO", 5.0, 1.0),
                ("NOPROFILE.BO", 5.0, 1.0)]
    assert ratios(calendar, profile) == [("AAA", 2.0, 1.0), ("BBB", 5.0, 1.0), ("CCC", 5.0, 1.0)]


def test_an_old_tickers_rows_reach_the_new_one():
    """The split changed the ISIN after its ninth character; the old ticker keeps its own rows."""
    profile = [("OLD.NS", "INE484C01022"), ("OLD.BO", "INE484C01022"), ("NEW.NS", "INE484C01139")]
    calendar = [("OLD.NS", 11.0, 10.0), ("OLD.BO", 5.0, 1.0), ("OLD.BO", 1.2, 1.0)]
    assert ratios(calendar, profile) == [("NEW", 5.0, 1.0), ("NEW", 11.0, 10.0), ("OLD", 5.0, 1.0), ("OLD", 11.0, 10.0)]


@pytest.mark.parametrize("old, new", [
    ("INE484C01022", "INE485C01022"),  # another company
    ("INE484C01022", "INE484C04026"),  # another kind of paper of the same company
    ("INF204KB16S6", "INF204KB11T5"),  # two funds of one house
    (None, None), ("", ""), ("INE484C01", "INE484C01")])
def test_two_tickers_without_a_shared_share_stay_apart(old, new):
    assert ratios([("OLD.NS", 2.0, 1.0)], [("OLD.NS", old), ("NEW.NS", new)]) == [("OLD", 2.0, 1.0)]


def test_a_fund_is_known_by_its_whole_isin():
    profile = [("OLDFUND.BO", "INF204KB16S6"), ("NEWFUND.NS", "INF204KB16S6"), ("OTHER.NS", "INF204KB11T5")]
    assert ratios([("OLDFUND.BO", 10.0, 1.0)], profile) == [("NEWFUND", 10.0, 1.0), ("OLDFUND", 10.0, 1.0)]


def test_without_profiles_only_the_nse_rows_come():
    assert ratios([("AAA.NS", 2.0, 1.0), ("AAA.BO", 10.0, 1.0)]) == [("AAA", 2.0, 1.0)]


def test_a_ticker_only_bombay_lists_gets_no_rows_of_another():
    profile = [("OLD.NS", "INE484C01022"), ("ONLYBO.BO", "INE484C01022")]
    assert ratios([("OLD.NS", 2.0, 1.0)], profile) == [("OLD", 2.0, 1.0)]


def test_repeated_calendar_and_profile_rows_list_a_split_once():
    profile = [("OLD.NS", "INE484C01022"), ("NEW.NS", "INE484C01022")] * 2
    assert ratios([("OLD.NS", 2.0, 1.0), ("OLD.BO", 2.0, 1.0)] * 2, profile) == [("NEW", 2.0, 1.0), ("OLD", 2.0, 1.0)]


def test_the_same_ratio_on_two_dates_is_two_splits():
    assert ratios([("AAA.NS", 2.0, 1.0), ("AAA.NS", 2.0, 1.0, 400)]) == [("AAA", 2.0, 1.0)] * 2


@pytest.mark.parametrize("share", [0.25, 0.5])
def test_of_two_ratios_for_a_day_the_one_the_price_shows_is_applied_once(share):
    """A split and a bonus on one day: one exchange's row holds a leg, the other's the whole."""
    closes, applied = repaired(share, [("AAA.NS", 2.0, 1.0), ("AAA.BO", 4.0, 1.0)])
    assert applied == [share] and closes == pytest.approx([100.0 * share] * 20)


def test_a_bombay_row_for_a_split_already_adjusted_does_nothing():
    assert repaired(0.97, [("AAA.BO", 5.0, 1.0)]) == ([100.0] * 10 + [97.0] * 10, [])


def test_a_benchmark_reads_its_own_symbols_rows(monkeypatch):
    profile = [("OLD.NS", "INE484C01022"), ("NEW.NS", "INE484C01139"), ("NEW.BO", "INE484C01139")]
    calendar = [("OLD.NS", 5.0, 1.0), ("NEW.BO", 3.0, 1.0), ("OTHER.NS", 2.0, 1.0)]
    sent = stub_queries(monkeypatch, lambda sql, format: parquet_bytes(run_sql(sql, calendar, profile)))
    assert sorted(benchmark.fetch_splits("NSE", "NEW").select("symbol", "num").rows()) == [("NEW", 3.0), ("NEW", 5.0)]
    assert benchmark.fetch_splits("US", "NEW").is_empty() and len(sent) == 1


def test_a_split_leaves_an_older_company_with_the_ticker_as_it_was():
    """Two histories over a year apart are two instruments: the split adjusts its own, prices and volume."""
    older = falling_to(1.0).with_columns(pl.col("date_epoch") - 500 * DAY, pl.lit(7.0).alias("close"))
    df, _ = R.repair(pl.concat([older, falling_to(0.1)]), run_sql(R.SPLITS_SQL, [("AAA.NS", 10.0, 1.0)]))
    by = {s: df.filter(pl.col("symbol") == s).sort("date_epoch") for s in ("AAA~0", "AAA")}
    assert by["AAA~0"]["close"].to_list() == [7.0] * 20 and by["AAA~0"]["volume"].to_list() == [1000.0] * 20
    assert by["AAA"]["close"].to_list() == pytest.approx([10.0] * 20)
    assert by["AAA"]["volume"].to_list() == pytest.approx([10000.0] * 10 + [1000.0] * 10)


def test_a_change_of_level_between_two_companies_is_no_split():
    older = pl.concat([falling_to(1.0).with_columns(pl.col("date_epoch") - n * DAY) for n in (440, 420, 400)])
    newer = falling_to(1.0).filter(pl.col("date_epoch") >= EX).with_columns(pl.lit(10.0).alias("close"))
    df, info = R.repair(pl.concat([older, newer]), run_sql(R.SPLITS_SQL, [("AAA.NS", 10.0, 1.0)]))
    assert info["events"].is_empty() and df["volume"].to_list() == [1000.0] * 70
