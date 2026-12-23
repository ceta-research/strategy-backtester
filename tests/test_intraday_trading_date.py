"""The 1-minute readers give the same trades whichever clock a bar's dateEpoch holds.

A legacy row stores the exchange's wall clock as if it were UTC and has no trading_date or exchange_tz.
A new row stores true UTC with both set. Each test builds one set of local bars in either form, or half
and half, and runs the real SQL on an in-memory DuckDB, or the real loaders on small parquet files.
"""

import functools
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import polars as pl
import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "prod_runner"), os.path.join(ROOT, "strategies", "pair_trading")]

import intraday_breakout_prod as prod
import us_gap_fade_prod as gap_fade
from engine import intraday_breakout_pipeline as breakout
from engine.intraday_pipeline import run_intraday_pipeline
from engine.intraday_sql_builder import (
    bar_minute_sql, build_orb_signal_sql, build_rvol_atr_sql, build_vwap_mr_signal_sql, trading_date_sql,
)

# US clocks move between the two traded days: 09:30 is 14:30Z on the 7th and 13:30Z on the 10th.
WARMUP, DAY1, DAY2 = "2025-03-06", "2025-03-07", "2025-03-10"
DAYS = (WARMUP, DAY1, DAY2)
FORMS = ("legacy", "utc", "mixed")
SESSION_ZONES = ("UTC", "Asia/Kolkata", "America/Los_Angeles", "Pacific/Honolulu", "Pacific/Kiritimati")

# exchange: symbol suffix, zone, first bar. Entries come at bar 5. 00:00Z is 11:00 in Sydney: bar 4 on ASX,
# before the entry, and bar 6 on CXA, after it.
MARKETS = {
    "NSE": (".NS", "Asia/Kolkata", "09:15"),
    "NYSE": ("", "America/New_York", "09:30"),
    "ASX": (".AX", "Australia/Sydney", "10:57"),
    "CXA": (".XA", "Australia/Sydney", "10:55"),
}
UP = [100, 100, 100, 100, 103, 104, 105, 106]  # closes above the first bars' high at bar 5
DIP = [100, 100, 100, 100, 95, 96, 97, 98]     # closes under VWAP at bar 5

OLD_DATE = "to_timestamp(m.dateEpoch)::DATE"
MINUTE_SCHEMA = {"symbol": pl.String, "dateEpoch": pl.UInt32, "open": pl.Float64, "high": pl.Float64,
                 "low": pl.Float64, "close": pl.Float64, "volume": pl.Int64, "exchange": pl.String,
                 "trading_date": pl.String, "exchange_tz": pl.String}


def bar(symbol, exchange, local, close, volume, utc):
    """One 1-minute row for the local wall-clock time, stored true UTC or in the legacy form."""
    zone = MARKETS[exchange][1]
    clock = local.replace(tzinfo=ZoneInfo(zone) if utc else timezone.utc)
    return {"symbol": symbol, "dateEpoch": int(clock.timestamp()), "open": float(close), "high": close + 0.1,
            "low": close - 0.1, "close": float(close), "volume": volume, "exchange": exchange,
            "trading_date": f"{local:%Y-%m-%d}" if utc else None, "exchange_tz": zone if utc else None}


def is_utc(form, day):
    return form == "utc" or (form == "mixed" and day == DAY2)


def minute_rows(form, exchange):
    suffix, _, start = MARKETS[exchange]
    rows = []
    for d, day in enumerate((DAY1, DAY2)):
        first = datetime.fromisoformat(f"{day}T{start}")
        for name, closes in (("UP", UP), ("DIP", DIP)):
            rows += [bar(name + suffix, exchange, first + timedelta(minutes=i), close,
                         1000 * (d + 1) + 100 * i * i, is_utc(form, day))
                     for i, close in enumerate(closes)]
    return rows


def eod_rows(exchange):
    suffix = MARKETS[exchange][0]
    return [(name + suffix, day, 100.0, 104.0, 95.0, 101.0, 10_000) for name in ("UP", "DIP") for day in DAYS]


class DuckClient:
    """Stands in for CetaResearch: runs the SQL it is given on the rows it was built with."""

    def __init__(self, rows, eod=()):
        self.con = pytest.importorskip("duckdb").connect()
        self.con.execute("SET threads = 1")
        self.con.execute("CREATE SCHEMA fmp")
        self.con.execute("CREATE TABLE fmp.stock_eod (symbol VARCHAR, date VARCHAR, open DOUBLE, high DOUBLE, "
                         "low DOUBLE, close DOUBLE, volume BIGINT)")
        self.con.execute("CREATE TABLE fmp.stock_prices_minute (symbol VARCHAR, dateEpoch UINTEGER, open DOUBLE, "
                         "high DOUBLE, low DOUBLE, close DOUBLE, volume BIGINT, exchange VARCHAR, "
                         "trading_date VARCHAR, exchange_tz VARCHAR)")
        if eod:
            self.con.executemany("INSERT INTO fmp.stock_eod VALUES (?, ?, ?, ?, ?, ?, ?)", eod)
        if rows:
            self.con.executemany(f"INSERT INTO fmp.stock_prices_minute VALUES ({', '.join('?' * 10)})",
                                 [tuple(r.values()) for r in rows])
        self.in_zone("UTC")

    def in_zone(self, zone):
        self.con.execute(f"SET TimeZone = '{zone}'")
        return self

    def query(self, sql, **_):
        cur = self.con.execute(sql)
        names = [c[0] for c in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


@functools.lru_cache(maxsize=None)
def database(form, exchange):
    return DuckClient(minute_rows(form, exchange), eod_rows(exchange))


def client(form, exchange, zone="UTC"):
    return database(form, exchange).in_zone(zone)


def signal_cfg(exchange):
    return {"start_date": WARMUP, "end_date": DAY2, "min_volume": 5000, "min_price": 10, "min_range_pct": 0.01,
            "or_window": 3, "max_entry_bar": 8, "warmup_bars": 3, "dip_pct": 0.01,
            "symbol_filter": f"symbol LIKE '%{MARKETS[exchange][0]}'", "exchange_filter": f"m.exchange = '{exchange}'"}


def rvol_sql(exchange):
    suffix = MARKETS[exchange][0]
    return build_rvol_atr_sql([f"UP{suffix}", f"DIP{suffix}"], DAY1, DAY2, exchange_filter=f"m.exchange = '{exchange}'")


# builder, and how many times its SQL dates a bar
QUERIES = {
    "orb": (lambda ex: build_orb_signal_sql(signal_cfg(ex)), 3),
    "vwap": (lambda ex: build_vwap_mr_signal_sql(signal_cfg(ex)), 5),
    "rvol": (rvol_sql, 3),
}


@functools.lru_cache(maxsize=None)
def query(name, form, exchange, zone="UTC"):
    return client(form, exchange, zone).query(QUERIES[name][0](exchange))


@pytest.mark.parametrize("exchange", MARKETS)
@pytest.mark.parametrize("name", QUERIES)
class TestSignalQueries:

    def test_legacy_rows_give_what_the_old_sql_gave(self, name, exchange):
        sql = QUERIES[name][0](exchange)
        assert OLD_DATE not in sql
        assert sql.count(trading_date_sql()) == QUERIES[name][1]
        old = client("legacy", exchange).query(sql.replace(trading_date_sql(), OLD_DATE))
        assert old
        assert query(name, "legacy", exchange) == old

    @pytest.mark.parametrize("form", ("utc", "mixed"))
    def test_the_other_forms_give_the_same_rows(self, name, exchange, form):
        assert query(name, form, exchange) == query(name, "legacy", exchange)

    @pytest.mark.parametrize("form", FORMS)
    @pytest.mark.parametrize("zone", SESSION_ZONES[1:])
    def test_the_session_time_zone_changes_nothing(self, name, exchange, form, zone):
        assert query(name, form, exchange, zone) == query(name, "legacy", exchange)


@pytest.mark.parametrize("exchange", MARKETS)
class TestNoBars:

    @pytest.mark.parametrize("name", ("orb", "vwap"))
    def test_no_entries(self, name, exchange):
        assert DuckClient([], eod_rows(exchange)).query(QUERIES[name][0](exchange)) == []

    def test_daily_rows_stay_with_no_rvol(self, exchange):
        rows = DuckClient([], eod_rows(exchange)).query(rvol_sql(exchange))
        found = {(r["symbol"], str(r["trade_date"]), r["rvol"]) for r in rows}
        suffix = MARKETS[exchange][0]
        assert found == {(symbol + suffix, day, None) for symbol in ("UP", "DIP") for day in (DAY1, DAY2)}


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("exchange", MARKETS)
class TestStatedResults:

    @pytest.mark.parametrize("name, symbol, price", (("orb", "UP", 103.0), ("vwap", "DIP", 95.0)))
    def test_entries(self, name, symbol, price, exchange, form):
        rows = query(name, form, exchange)
        entries = {(r["symbol"], str(r["trade_date"]), r["entry_bar"], r["entry_price"]) for r in rows}
        assert entries == {(symbol + MARKETS[exchange][0], day, 5, price) for day in (DAY1, DAY2)}
        assert [r["bar_num"] for r in rows] == [5, 6, 7, 8] * 2

    def test_rvol(self, exchange, form):
        # Volume over the first five bars: 5 * 1000 + 100 * (0 + 1 + 4 + 9 + 16), then 5 * 2000 + the same.
        rows = query("rvol", form, exchange)
        assert {(str(r["trade_date"]), r["rvol"]) for r in rows} == {(DAY1, None), (DAY2, 13000 / 8000)}


@pytest.mark.parametrize("zone", SESSION_ZONES)
@pytest.mark.parametrize("exchange", MARKETS)
def test_local_minute_of_a_bar(exchange, zone):
    start = datetime.fromisoformat(f"{DAY1}T{MARKETS[exchange][2]}")
    first = start.hour * 60 + start.minute
    sql = f"SELECT DISTINCT {bar_minute_sql()} AS minute FROM fmp.stock_prices_minute m ORDER BY 1"
    for form in FORMS:
        rows = client(form, exchange, zone).query(sql)
        assert [r["minute"] for r in rows] == list(range(first, first + len(UP))), form


class TestIntradayPipeline:

    CONFIG = {
        "static": {"strategy_name": "orb", "start_date": WARMUP, "end_date": DAY2, "initial_capital": 500_000},
        "scanner": {"min_volume": 5000, "min_price": 10, "min_range_pct": 0.01},
        "entry": {"or_window": 3, "max_entry_bar": 8},
        "exit": {"target_pct": 0.015, "stop_pct": 0.01, "max_hold_bars": 60},
        "simulation": {"max_positions": 5, "order_value": 50_000, "eod_buffer_bars": 0},
    }

    def run(self, tmp_path, form, exchange):
        config = {**self.CONFIG, "static": {**self.CONFIG["static"], "exchange": exchange}}
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(config))
        with patch("engine.intraday_pipeline.CetaResearch", return_value=client(form, exchange)):
            sweep = run_intraday_pipeline(str(path))
        (_, result), = sweep.configs
        return result.to_dict()

    @pytest.mark.parametrize("exchange", ("NSE", "NYSE"))
    def test_same_trades_and_summary(self, tmp_path, exchange):
        legacy = self.run(tmp_path, "legacy", exchange)
        assert len(legacy["trades"]) == 2
        for form in ("utc", "mixed"):
            result = self.run(tmp_path, form, exchange)
            assert result["trades"] == legacy["trades"]
            assert result["summary"] == legacy["summary"]


def nse_day(day, utc):
    """Bars at the edges of the session, one minute outside each, and a breakout above 101 at 09:20."""
    minutes = {554: 90, 555: 100, 560: 103, 600: 105, 925: 104, 930: 104, 931: 200}
    midnight = datetime.fromisoformat(day)
    return [bar("UP.NS", "NSE", midnight + timedelta(minutes=m), close, 1000, utc) for m, close in minutes.items()]


def nse_rows(form):
    return [row for day in (DAY1, DAY2) for row in nse_day(day, is_utc(form, day))]


IN_SESSION = [555, 560, 600, 925, 930]


@pytest.mark.parametrize("zone", SESSION_ZONES)
@pytest.mark.parametrize("form", FORMS)
class TestBreakoutFetch:

    def fetch(self, form, zone):
        signals = {0: ["NSE:UP"]}
        return breakout.fetch_minute_bars_batch(DuckClient(nse_rows(form)).in_zone(zone), signals, DAY1, DAY2)

    def test_days_and_minutes(self, form, zone):
        days = self.fetch(form, zone)
        assert sorted(days) == [DAY1, DAY2]
        for df in days.values():
            assert df["bar_minute"].to_list() == IN_SESSION
            assert df["close"].to_list() == [100, 103, 105, 104, 104]

    def test_the_day_trades_the_same(self, form, zone):
        config = {"target_pct": 1.5, "stop_pct": 5, "max_positions": 1}
        for df in self.fetch(form, zone).values():
            trades, _ = breakout.simulate_intraday_day(df, ["NSE:UP"], {"NSE:UP": 101.0}, config, 100_000)
            assert [(t["entry_price"], t["exit_type"]) for t in trades] == [(101.0, "target")]


def frame(rows, *drop, **casts):
    return pl.DataFrame(rows, schema=MINUTE_SCHEMA).drop(drop).cast(casts)


def write(folder, **frames):
    folder.mkdir(parents=True, exist_ok=True)
    for name, df in frames.items():
        df.write_parquet(folder / f"{name}.parquet")


NEW_COLUMNS = ("trading_date", "exchange_tz")


class TestNseLoader:

    def load(self, folder, **frames):
        write(folder, **frames)
        with patch.object(prod, "FMP_MINUTE_PATH", str(folder)):
            return prod.load_minute_data({"UP.NS"})

    def legacy(self, tmp_path):
        """What today's files, without the new columns, load to."""
        df = self.load(tmp_path / "legacy", a=frame(nse_rows("legacy"), *NEW_COLUMNS))
        assert df["bar_minute"].to_list() == IN_SESSION * 2
        days = [(datetime.fromisoformat(d) - datetime(1970, 1, 1)).days for d in (DAY1, DAY2)]
        assert df["date_key"].to_list() == [days[0]] * 5 + [days[1]] * 5
        assert (df["bar_minute"].dtype, df["date_key"].dtype) == (pl.Int32, pl.Int32)
        return df.drop("dateEpoch")

    @pytest.mark.parametrize("dtype", (pl.String, pl.Categorical, pl.Enum([DAY1, DAY2, "Asia/Kolkata"])))
    @pytest.mark.parametrize("form", FORMS)
    def test_one_file(self, tmp_path, form, dtype):
        df = frame(nse_rows(form), trading_date=dtype, exchange_tz=dtype)
        assert self.load(tmp_path / form, a=df).drop("dateEpoch").equals(self.legacy(tmp_path))

    def test_new_columns_of_the_null_type(self, tmp_path):
        df = frame(nse_rows("legacy"), trading_date=pl.Null, exchange_tz=pl.Null)
        assert self.load(tmp_path / "null", a=df).drop("dateEpoch").equals(self.legacy(tmp_path))

    def test_a_folder_with_files_from_before_and_after(self, tmp_path):
        df = self.load(tmp_path / "both",
                       a=frame(nse_day(DAY1, utc=False), *NEW_COLUMNS),
                       b=frame(nse_day(DAY2, utc=True), exchange_tz=pl.Categorical))
        assert df.drop("dateEpoch").equals(self.legacy(tmp_path))


class TestUsLoader:

    def rows(self, utc):
        """One minute outside and inside each end of the session, on both sides of the clock change."""
        return [bar("QQQ", "NYSE", datetime.fromisoformat(day) + timedelta(minutes=m), m, 1000, utc)
                for day in (DAY1, DAY2) for m in (569, 570, 959, 960)]

    def load(self, folder, **frames):
        write(folder / "exchange=NASDAQ", **frames)
        with patch.object(gap_fade, "FMP_MINUTE_BASE", str(folder)):
            return gap_fade.load_us_minute(["QQQ"])

    def test_every_form_keeps_the_same_session(self, tmp_path):
        legacy = self.load(tmp_path / "legacy", a=frame(self.rows(utc=False), *NEW_COLUMNS))
        assert legacy["bar_minute"].to_list() == [570, 959, 570, 959]
        assert legacy["close"].to_list() == [570, 959, 570, 959]
        assert legacy["date_key"].n_unique() == 2
        assert (legacy["bar_minute"].dtype, legacy["date_key"].dtype) == (pl.Int32, pl.Int32)
        new = self.load(tmp_path / "utc", a=frame(self.rows(utc=True)))
        both = self.load(tmp_path / "both", a=frame(self.rows(utc=False)[:4], *NEW_COLUMNS),
                         b=frame(self.rows(utc=True)[4:]))
        for df in (new, both):
            assert df.schema == legacy.schema
            assert df.drop("dateEpoch").equals(legacy.drop("dateEpoch"))


def test_the_gap_fade_module_loads_from_a_plain_checkout():
    folder = os.path.join(ROOT, "strategies", "pair_trading")
    subprocess.run([sys.executable, "-c", "import us_gap_fade_prod"], cwd=folder, check=True)


def test_the_loaders_date_a_session_that_crosses_utc_midnight():
    legacy, new = (prod.add_session_clock(frame(minute_rows(form, "ASX"))) for form in ("legacy", "utc"))
    assert new["bar_minute"].to_list()[:len(UP)] == list(range(657, 657 + len(UP)))
    assert new.drop("dateEpoch").equals(legacy.drop("dateEpoch"))


def test_one_frame_can_hold_several_exchanges():
    legacy, new = (prod.add_session_clock(frame([r for ex in MARKETS for r in minute_rows(form, ex)]))
                   for form in ("legacy", "utc"))
    assert new.drop("dateEpoch").equals(legacy.drop("dateEpoch"))
