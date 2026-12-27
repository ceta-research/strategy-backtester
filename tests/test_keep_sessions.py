"""A run reads only its exchange's trading days: run_checks.keep_sessions, and run_pipeline's use of it."""

import json

import polars as pl
import pytest

from engine import benchmark, pipeline, run_checks
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.data_provider import (BhavcopyDataProvider, CRDataProvider, NseChartingDataProvider,
                                  NseChartingRepairedProvider, resolve_provider)
from engine.errors import DataFetchError
from lib import provenance
from tests import synth
from tests.api_stub import parquet_bytes, stub_queries
from tests.rule_bars import epoch, weekdays
from tests.test_hosted import (fail_queries, last_stderr_line, run_main, stub_http,  # noqa: F401
                               synthetic_config)
from tests.test_run_checks import SYMBOLS, bars

WEEKS = weekdays("2024-03-04", 40)  # a year no calendar of ours covers, so only the counts can tell
SUNDAY = epoch("2024-03-17")
FEW = SYMBOLS[:2]
STRATEGIES = ("eod_breakout", "eod_technical", "factor_composite", "low_pe", "momentum_cascade",
              "quality_dip_tiered", "trending_value")


@pytest.fixture(autouse=True)
def no_current_run():
    provenance._current = None
    yield
    provenance._current = None


def stacked(*frames):
    return pl.concat(frames).sort(["instrument", "date_epoch"])


def keep(df, provider="nse_charting", data_provider=None, symbols=(), start=WEEKS[0], end=WEEKS[-1]):
    return run_checks.keep_sessions(df, provider, data_provider or synth.Provider(df), symbols, start, end)


# --- the whole exchange's bars -------------------------------------------------------------------

def test_a_day_with_a_few_stray_bars_goes_and_every_other_row_stays_in_place(capsys):
    df = stacked(bars(WEEKS), bars([SUNDAY], FEW)).sample(fraction=1.0, shuffle=True, seed=7)
    kept = keep(df)
    assert kept.equals(df.filter(pl.col("date_epoch") != SUNDAY)) and kept.schema == df.schema
    assert "left out 1 thin days (2 bars)" in capsys.readouterr().out


def test_bars_with_no_thin_day_come_back_as_they_are(capsys):
    df = bars(WEEKS)
    assert keep(df) is df
    assert capsys.readouterr().out == ""


def test_a_weekend_session_half_the_stocks_trade_is_kept():
    df = stacked(bars(WEEKS), bars([SUNDAY], SYMBOLS[:5]))  # half is enough
    assert keep(df) is df


def test_a_stray_day_at_either_edge_of_the_window_goes():
    before, after = epoch("2024-03-03"), WEEKS[-1] + 2 * DAY
    kept = keep(stacked(bars([before, after], FEW), bars(WEEKS)))
    assert sorted(kept["date_epoch"].unique()) == WEEKS


@pytest.mark.parametrize("edge", ["start", "end"])
def test_a_cluster_of_stray_days_at_either_edge_goes(edge):
    # Christmas and New Year closed, each with a stray bar: 6 of the 11 days that set the usual count at the edge.
    closed = [epoch(d) for d in ("2023-12-23", "2023-12-24", "2023-12-25", "2023-12-30", "2023-12-31", "2024-01-01")]
    around = weekdays("2023-11-01", 43) if edge == "end" else weekdays("2023-12-26", 43)
    days = [d for d in around if d not in closed]
    kept = keep(stacked(bars(days), bars(closed, FEW)))
    assert sorted(kept["date_epoch"].unique()) == days


def test_days_that_go_one_at_a_time_all_go():
    # Each pass leaves the next low day short of its neighbours, over a thousand times in a row.
    n = [10] * 20 + ([2] * 10 + [10]) * 110
    days = pl.DataFrame({"epoch": range(len(n)), "n": n})
    assert benchmark.sessions(days) == [i for i, count in enumerate(n) if count == 10]


def test_a_weekday_holiday_with_stray_bars_goes():
    df = bars(WEEKS).filter((pl.col("date_epoch") != WEEKS[12]) | pl.col("symbol").is_in(FEW))
    assert sorted(keep(df)["date_epoch"].unique()) == [d for d in WEEKS if d != WEEKS[12]]


# Sunday 26 January 2025 is no session, Saturday 1 February is one; the calendar covers the year.
SATURDAY, CLOSED = epoch("2025-02-01"), epoch("2025-01-26")
COVERED = sorted([*weekdays("2025-01-13", 15), SATURDAY])


@pytest.mark.parametrize("provider,build,shift", [
    ("nse_charting", NseChartingDataProvider, 0), ("nse_charting_repaired", NseChartingRepairedProvider, 0),
    ("bhavcopy", BhavcopyDataProvider, -DAY), ("cr", CRDataProvider, 0), ("parquet", CRDataProvider, 0)])
def test_a_day_the_calendar_closes_goes_whatever_it_holds(provider, build, shift, monkeypatch):
    fail_queries(monkeypatch)
    df = bars([d + shift for d in sorted([*COVERED, CLOSED])])
    assert sorted(keep(df, provider, build())["date_epoch"].unique()) == [d + shift for d in COVERED]


def test_a_local_providers_bars_are_judged_by_their_counts_alone():
    df = bars([d - DAY for d in COVERED])  # stamped a day early, whatever name the run gives the provider
    assert keep(df) is df


@pytest.mark.parametrize("close", [None, 0.0, float("nan")])
def test_a_day_whose_closes_are_no_price_goes(close):
    bad = pl.col("date_epoch") == WEEKS[20]
    df = bars(WEEKS).with_columns(pl.when(bad).then(pl.lit(close, pl.Float64)).otherwise(pl.col("close")).alias("close"))
    assert sorted(keep(df)["date_epoch"].unique()) == [d for d in WEEKS if d != WEEKS[20]]


def test_empty_columns_a_session_does_not_need_cost_no_day():
    df = bars(WEEKS).with_columns(pl.lit(None, pl.String).alias("note"), pl.lit(None, pl.Float64).alias("volume"))
    assert keep(df) is df


def test_each_exchange_is_judged_by_its_own_bars():
    holiday = WEEKS[10]
    london = stacked(bars([d for d in WEEKS if d != holiday], exchange="LSE"), bars([holiday], FEW, "LSE"))
    df = stacked(london, bars(WEEKS)).sample(fraction=1.0, shuffle=True, seed=3)
    kept = keep(df, "cr")
    assert kept.equals(df.filter((pl.col("date_epoch") != holiday) | (pl.col("exchange") == "NSE")))


# --- listed symbols: the frame can't tell ---------------------------------------------------------

def counts(days):
    """The exchange's bars a day, as the session query returns them."""
    return pl.DataFrame({"epoch": list(days), "n": list(days.values())}, schema={"epoch": pl.Int64, "n": pl.Int64})


@pytest.mark.parametrize("provider,build,exchange,table", [
    ("cr", CRDataProvider, "NSE", "fmp.stock_eod"),
    ("cr", CRDataProvider, "US", "fmp.profile"),
    ("nse_charting", NseChartingDataProvider, "NSE", "nse.nse_charting_day"),
    ("nse_charting_repaired", NseChartingRepairedProvider, "NSE", "nse.nse_charting_day"),
    ("bhavcopy", BhavcopyDataProvider, "NSE", "nse.nse_bhavcopy_historical"),
])
def test_listed_symbols_take_the_whole_exchanges_trading_days(provider, build, exchange, table, monkeypatch):
    shift = benchmark.CLOCK[provider]
    days = [d + shift for d in WEEKS]
    sent = stub_queries(monkeypatch, lambda sql, fmt: parquet_bytes(
        counts({**dict.fromkeys(days, 2000), SUNDAY + shift: 30})))
    halted = days[10]
    df = stacked(bars([d for d in days if d != halted], ["S0", "S1", "S2"], exchange),
                 bars([halted], ["S1"], exchange), bars([SUNDAY + shift], ["S0", "S1", "S2"], exchange))
    kept = keep(df, provider, build(), ["S0", "S1", "S2"], days[0], days[-1])
    assert kept.equals(df.filter(pl.col("date_epoch") != SUNDAY + shift))
    assert len(sent) == 1 and table in sent[0]
    assert str(days[0] - DAY) in sent[0] and str(days[-1] + DAY) in sent[0]


def test_a_listed_symbols_bar_on_a_closed_day_goes_in_a_year_the_calendar_covers(monkeypatch):
    stub_queries(monkeypatch, lambda sql, fmt: parquet_bytes(counts(dict.fromkeys(sorted([*COVERED, CLOSED]), 2000))))
    kept = keep(bars(sorted([*COVERED, CLOSED]), ["S0"]), "cr", CRDataProvider(), ["S0"], COVERED[0], COVERED[-1])
    assert kept["date_epoch"].to_list() == COVERED


def test_listed_symbols_on_two_exchanges_each_take_their_own_trading_days(monkeypatch):
    nse_holiday, lse_holiday = WEEKS[10], WEEKS[20]

    def answer(sql, fmt):
        holiday = lse_holiday if "%.L'" in sql else nse_holiday
        return parquet_bytes(counts({**dict.fromkeys(WEEKS, 2000), holiday: 30}))
    sent = stub_queries(monkeypatch, answer)
    df = stacked(bars(WEEKS, ["S0"], "LSE"), bars(WEEKS, ["S0"]))
    kept = keep(df, "cr", CRDataProvider(), ["S0"])
    days = {ex: set(kept.filter(pl.col("exchange") == ex)["date_epoch"]) for ex in ("NSE", "LSE")}
    assert days == {"NSE": set(WEEKS) - {nse_holiday}, "LSE": set(WEEKS) - {lse_holiday}} and len(sent) == 2


def test_a_session_query_that_fails_ends_the_run(monkeypatch):
    df = bars(WEEKS, ["S0"])
    fail_queries(monkeypatch)
    with pytest.raises(DataFetchError, match=r"^the session query failed \(CetaResearchError"):
        keep(df, "cr", CRDataProvider(), ["S0"])


def test_a_session_query_with_no_rows_ends_the_run(monkeypatch):
    stub_queries(monkeypatch, lambda sql, fmt: b"")
    with pytest.raises(DataFetchError, match="^the session query returned no sessions$"):
        keep(bars(WEEKS, ["S0"]), "cr", CRDataProvider(), ["S0"])


def test_listed_symbols_from_a_local_provider_stay_as_they_are(monkeypatch):
    fail_queries(monkeypatch)
    df = bars(WEEKS, ["S0", "S1", "S2"]).filter((pl.col("date_epoch") != WEEKS[20]) | (pl.col("symbol") == "S0"))
    assert keep(df).height == df.height - 1  # the counts alone would call that day thin
    assert keep(df, symbols=["S0", "S1", "S2"]) is df


# --- a run ----------------------------------------------------------------------------------------

def run(tmp_path, cfg, df):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    return pipeline.run_pipeline(str(path), data_provider=synth.Provider(df))


def trading_weeks(df):
    """The synthetic bars, which hold every calendar day, on weekdays only."""
    return df.filter((pl.col("date_epoch") // DAY + 3) % 7 < 5)


def outcome(sweep):
    return [(params, result.to_dict()) for params, result in sweep.configs]


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_stray_weekend_bars_change_nothing_in_a_run(strategy, tmp_path, monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    # With weekends removed, the first 63-day screen with 504 prior sessions
    # falls on day 748. Leave room for a dip after that screen.
    n_days = 800 if strategy == "quality_dip_tiered" else synth.N_DAYS
    whole = synth.bars({("S0", 650): 0.85, ("S3", 680): 0.8, ("S2", 500): 0.9, ("S4", 770): 0.85},
                       n_days=n_days)
    clean = trading_weeks(whole)
    # Strays at prices of their own, so a run that reads one can't come out the same.
    strays = whole.filter(~pl.col("date_epoch").is_in(clean["date_epoch"].unique().to_list()),
                          pl.col("symbol").is_in(synth.SYMBOLS[:2]))
    strays = strays.with_columns(pl.col("open", "high", "low", "close", "average_price") * 1.4)
    cfg = synth.default_config(strategy)
    cfg["static"]["data_provider"] = "nse_charting"
    cfg["static"]["end_epoch"] = synth.day(n_days - 1)
    want = run(tmp_path, cfg, clean)
    got = run(tmp_path, cfg, stacked(clean, strays.select(clean.columns)))
    assert want.configs and outcome(got) == outcome(want)
    assert "thin_session" not in {w["code"] for w in got.provenance.to_dict()["warnings"]}


def test_a_quarter_that_opens_on_a_stray_day_rebalances_on_its_first_session(tmp_path, monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    clean = trading_weeks(synth.bars())
    new_quarter = epoch("2020-07-01")  # a Wednesday, made a holiday two stocks hold a bar on
    df = clean.filter((pl.col("date_epoch") != new_quarter) | pl.col("symbol").is_in(synth.SYMBOLS[:2]))
    cfg = synth.default_config("low_pe")
    cfg["static"]["data_provider"] = "nse_charting"
    cfg["entry"]["min_stocks"] = [3]
    trades = run(tmp_path, cfg, df).configs[0][1].to_dict()["trades"]
    entries = {t["entry_epoch"] for t in trades if new_quarter <= t["entry_epoch"] < new_quarter + 30 * DAY}
    assert entries == {epoch("2020-07-03")}  # decided on the 2nd, bought at the next open


def test_a_window_with_stray_days_only_has_no_prices(tmp_path, monkeypatch, capsys, stub_http):  # noqa: F811
    stub_http.frame = bars([epoch("2025-01-25"), epoch("2025-01-26")])
    cfg = synthetic_config(start_epoch=epoch("2025-01-25"), end_epoch=epoch("2025-01-26"), prefetch_days=0)
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 1 and not out.exists()
    assert last_stderr_line(capsys) == "NoResultError: no price data for the config's instruments and dates"


@pytest.mark.parametrize("is_hosted", [True, False])
def test_a_run_whose_session_query_fails_says_so(is_hosted, tmp_path, monkeypatch, capsys, stub_http):  # noqa: F811
    cfg = synthetic_config()
    cfg["scanner"]["instruments"] = [[{"exchange": "NSE", "symbols": ["SYM1", "SYM2"]}]]

    def no_counts(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(benchmark, "fetch_sessions", no_counts)
    if not is_hosted:
        with pytest.raises(DataFetchError, match=r"^the session query failed \(RuntimeError: boom\)$"):
            run_main(tmp_path, monkeypatch, cfg, is_hosted=False)
        return
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 1 and not out.exists()
    assert last_stderr_line(capsys) == "DataFetchError: the session query failed (RuntimeError: boom)"


def test_a_run_asks_for_the_sessions_of_everything_it_fetched(tmp_path, monkeypatch, stub_http):  # noqa: F811
    asked = []

    def sessions(*args, **kwargs):
        asked.append((args, kwargs))
        return sorted(stub_http.frame["date_epoch"].unique())
    monkeypatch.setattr(benchmark, "fetch_sessions", sessions)
    cfg = synthetic_config(prefetch_days=30)
    cfg["scanner"]["instruments"] = [[{"exchange": "NSE", "symbols": ["SYM1", "SYM2"]}]]
    code, _ = run_main(tmp_path, monkeypatch, cfg)
    static = cfg["static"]
    assert [args for args, _ in asked] == [
        ("nse_charting", "NSE", static["start_epoch"] - 30 * DAY, static["end_epoch"])]
    assert code == 0


def test_the_session_query_uses_the_providers_own_key(monkeypatch):
    for name in ("CR_API_KEY", "TS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("lib.cr_client._read_dotenv_key", lambda name: None)
    keys = []

    def query(self, sql, **kw):
        keys.append(self.api_key)
        return parquet_bytes(counts(dict.fromkeys(WEEKS, 2000)))
    monkeypatch.setattr("lib.cr_client.CetaResearch.query", query)
    keep(bars(WEEKS, ["S0"]), "cr", CRDataProvider(api_key="mine"), ["S0"])
    assert keys == ["mine"]


@pytest.mark.parametrize("build,name", [
    (BhavcopyDataProvider, "bhavcopy"), (NseChartingRepairedProvider, "nse_charting_repaired"),
    (NseChartingDataProvider, "nse_charting"), (CRDataProvider, "cr")])
def test_a_provider_passed_in_keeps_its_own_clock_whatever_the_config_names(build, name):
    given = build(api_key="test-only")
    assert resolve_provider({}, given) == (name, given)
    assert resolve_provider({"data_provider": "nse_charting"}, given) == (name, given)


def test_a_local_provider_passed_in_goes_by_the_configs_name():
    given = synth.Provider(bars(WEEKS))
    assert resolve_provider({"data_provider": "bhavcopy"}, given) == ("bhavcopy", given)


def test_a_stray_bar_does_not_hide_a_symbol_benchmarks_split(monkeypatch):
    monday = SUNDAY + DAY
    split = pl.DataFrame({"symbol": ["ETF"], "ex_epoch": [monday], "ex_date": ["2024-03-18"], "num": [2.0],
                          "den": [1.0]})

    def answer(sql, fmt):
        return parquet_bytes(split if "splits_calendar" in sql else counts({**dict.fromkeys(WEEKS, 2000), SUNDAY: 30}))
    stub_queries(monkeypatch, answer)
    price = pl.when(pl.col("date_epoch") < SUNDAY).then(100.0).when(pl.col("date_epoch") == SUNDAY).then(75.0)
    df = bars(sorted([*WEEKS, SUNDAY]), ["ETF"]).with_columns(price.otherwise(50.0).alias("close"))
    got = benchmark.Benchmark.fetch("NSE:ETF", "nse_charting", synth.Provider(df), bars(WEEKS), ["NSE"],
                                    WEEKS[0], WEEKS[-1])
    assert monday in dict(got.bars) and {c for _, c in got.bars} == {50.0}


@pytest.mark.parametrize("held", [True, False])
def test_a_symbol_benchmark_leaves_its_own_stray_bars_out(held, monkeypatch):
    stub_queries(monkeypatch, lambda sql, fmt: parquet_bytes(counts({**dict.fromkeys(WEEKS, 2000), SUNDAY: 30}))
                 if "nse.nse_charting_day" in sql else b"")
    stray = bars([SUNDAY], ["ETF"]).with_columns(pl.lit(9.0).alias("close"))
    df = stacked(bars(WEEKS, ["ETF"]), stray)
    got = benchmark.Benchmark.fetch("NSE:ETF", "nse_charting", synth.Provider(df),
                                    keep(stacked(df, bars(WEEKS))) if held else bars(WEEKS), ["NSE"], SUNDAY, WEEKS[-1])
    assert got.reason is None and [e for e, _ in got.bars] == WEEKS
    assert SUNDAY not in dict(got.bars) and {c for _, c in got.bars} == {1.0}


def test_a_symbol_benchmark_keeps_its_bars_when_no_session_is_read(monkeypatch):
    stub_queries(monkeypatch, lambda sql, fmt: b"")
    provenance.Run({}, "P")
    df = bars(WEEKS, ["ETF"])
    got = benchmark.Benchmark.fetch("NSE:ETF", "nse_charting", None, df, ["NSE"], WEEKS[0], WEEKS[-1])
    assert [e for e, _ in got.bars] == WEEKS
    assert provenance._current.warnings == {"benchmark_sessions_empty": 1}
