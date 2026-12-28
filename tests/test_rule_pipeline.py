"""Rule documents run end to end through run.main(), hosted, on fixture prices: no API, no network."""

import json
import math

import polars as pl
import pytest

from engine import benchmark, data_provider, hosted, strategy_rule
from engine.calendar import get_calendar
from engine.config_loader import ConfigError
from engine.signals.base import DataFetchError
from lib import backtest_result, provenance
from lib.backtest_result import BacktestResult
from lib.cr_client import CetaResearchError
from tests.api_stub import stub_queries
from tests.rule_bars import (DAY, DELETE, cash_rule, edited, epoch, frame, guide_request, momentum, request, rotation,
                             tripled_after)
from tests.test_benchmark import closes, index_frame
from tests.test_hosted import last_stderr_line, run_main

HASH = "sha256:" + "a" * 64
STOCKS = [f"S{i:02d}" for i in range(14)]
SECTORS = rotation()["universe"]["symbols"]


def wave(i, k, drift, size=0.04):
    return 100 * math.exp(drift * i + size * math.sin(i / (6 + k) + k))


def bars(prices, days, volume=2_000_000.0):
    """{symbol: closes} to rows that open 0.3% above the close before."""
    return {s: [(at, (v[i - 1] if i else v[i]) * 1.003, v[i], volume) for i, at in enumerate(days)]
            for s, v in prices.items()}


def nse_market():
    """Fourteen stocks, an illiquid and a cheap one that rise fastest, and an index that turns down in 2025."""
    days = get_calendar("NSE").trading_day_epochs(epoch("2023-06-01"), epoch("2025-12-31"))
    n, turn = len(days), days.index(epoch("2025-03-03"))
    prices = {s: [wave(i, k, 0.0002 * k) for i in range(n)] for k, s in enumerate(STOCKS)}
    prices["NIFTYBEES"] = [100 * math.exp(0.001 * min(i, turn) - 0.002 * max(i - turn, 0)) for i in range(n)]
    prices["GOLDBEES"] = [wave(i, 3, 0.0004, 0.01) for i in range(n)]
    out = bars(prices, days)
    out["PENNY"] = [(at, p / 1000, p / 1000, 1e12) for i, at in enumerate(days) for p in [wave(i, 1, 0.004)]]
    out["THIN"] = [(at, p, p, 10.0) for i, at in enumerate(days) for p in [wave(i, 2, 0.004)]]
    return frame(out)


def us_market():
    days = get_calendar("NYSE").trading_day_epochs(epoch("2023-06-01"), epoch("2025-12-31"))
    n, fall = len(days), days.index(epoch("2025-03-03"))
    prices = {s: [wave(i, k, 0.0003) for i in range(n)] for k, s in enumerate(SECTORS)}
    prices["QQQ"] = [wave(i, 4, 0.0008, 0.06) for i in range(n)]
    prices["TLT"] = [wave(i, 7, 0.0001) for i in range(n)]
    prices["SPY"] = [100 * math.exp(0.0008 * i - (0.3 if i >= fall else 0) * min((i - fall) / 20, 1)) for i in range(n)]
    return frame(bars(prices, days), exchange="US")


@pytest.fixture
def market(monkeypatch):
    """serve(frame) answers every provider's fetch from frame, windowed as the real ones are; returns the calls."""
    monkeypatch.setenv("CR_API_KEY", "test-only")
    calls = []

    def serve(df, listed=None):
        """listed: the symbols a fetch of a whole exchange returns; all of them when None."""
        def fetch(self, exchanges, symbols=None, start_epoch=None, end_epoch=None, prefetch_days=400,
                  drop_bad_bars=True):
            calls.append({"provider": type(self).__name__, "exchanges": exchanges, "prefetch_days": prefetch_days,
                          "symbols": sorted(symbols) if symbols else None})
            keep = symbols if symbols else listed
            got = df.filter((pl.col("date_epoch") >= start_epoch - prefetch_days * DAY)
                            & (pl.col("date_epoch") <= end_epoch))
            got = got if keep is None else got.filter(pl.col("symbol").is_in(list(keep)))
            return data_provider.remove_price_oscillations(got, verbose=False) if drop_bad_bars else got
        for cls in (data_provider.CRDataProvider, data_provider.NseChartingDataProvider,
                    data_provider.NseChartingRepairedProvider):
            monkeypatch.setattr(cls, "fetch_ohlcv", fetch)
        # The exchange's bars per day, which benchmark.fetch_sessions reads.
        counts = df.group_by("date_epoch", maintain_order=True).len(name="n").rename({"date_epoch": "epoch"})

        def index(symbol, lo, hi, client=None):
            currency = get_calendar(df["exchange"][0]).currency
            return index_frame(closes(range(lo, hi + 1, DAY)), name=symbol, currency=currency)

        monkeypatch.setattr(benchmark, "fetch_index", index)
        monkeypatch.setattr(benchmark, "_query", lambda sql, client: counts)
        return calls
    return serve


@pytest.fixture
def run_rule(tmp_path, monkeypatch):
    """Run a request through the platform wrapper's steps and return its result, which must exist."""
    monkeypatch.setattr(backtest_result, "CATALOG_PATH", str(tmp_path / "catalog.jsonl"))

    def run(cfg, name="run", is_hosted=True):
        folder = tmp_path / name
        folder.mkdir()
        code, out = run_main(folder, monkeypatch, cfg, is_hosted)
        assert code == 0
        return json.loads(out.read_text())
    return run


def refused(cfg):
    with pytest.raises(ConfigError) as e:
        hosted.check(cfg)
    return e.value.field


NSE_RUN = request(momentum(), "2024-07-01", "2025-12-31", {"top_n": 3}, start_margin=5_000_000)
NSE_RUN["revision"] = {"id": "7f0c2a7e-1c1d-4f53-9d8e-0a6f1f0f2b11", "source_hash": HASH}
US_RUN = request(rotation(), "2024-09-02", "2025-12-31", start_margin=100_000)


def detail(result):
    assert result["total_configs"] == 1
    return result["detailed"][0]


# --- the two example rules -----------------------------------------------------------------------

@pytest.mark.parametrize("cfg,prices", [(NSE_RUN, nse_market), (US_RUN, us_market)], ids=["nse", "nyse"])
def test_an_example_rule_gives_the_same_traced_result_twice(cfg, prices, market, run_rule):
    market(prices())
    first, second = run_rule(cfg, "one"), run_rule(cfg, "two")
    assert provenance.outputs(first) == provenance.outputs(second)
    ids = {node["id"] for _, node in strategy_rule.nodes(cfg["rule"])}
    trades = detail(first)["trades"]
    assert len(trades) > 20
    for t in trades:
        legs = [t["rule"]["entry"]] + ([t["rule"]["exit"]] if t["exit_reason"] == "rebalance" else [])
        assert (t["rule"]["exit"] is None) == (t["exit_reason"] == "end_of_sim")
        for at in legs:
            assert at["nodes"] and set(at["nodes"]) <= ids
        assert t["rule"]["entry"]["rebalance_date"] <= t["entry_date"]


@pytest.mark.parametrize("cfg,prices", [(NSE_RUN, nse_market), (US_RUN, us_market)], ids=["nse", "nyse"])
def test_the_final_value_is_the_start_plus_every_trades_pnl(cfg, prices, market, run_rule):
    market(prices())
    got = detail(run_rule(cfg))
    trades = got["trades"]
    assert "end_of_sim" in {t["exit_reason"] for t in trades}
    net = sum(t["net_pnl"] for t in trades)
    assert got["summary"]["final_value"] == pytest.approx(
        cfg["static"]["start_margin"] + net, abs=0.005 * len(trades) + 0.01)


def test_the_momentum_example_switches_and_fills_at_the_next_open(market, run_rule):
    market(nse_market())
    result = run_rule(NSE_RUN)
    trades = detail(result)["trades"]
    held = {t["symbol"]: t["rule"]["entry"]["nodes"] for t in trades}
    assert held["NSE:GOLDBEES"] == ["market_trend", "defensive", "gold"]
    assert held["NSE:S13"] == ["market_trend", "top_momentum"]
    assert not {"NSE:PENNY", "NSE:THIN", "NSE:NIFTYBEES"} & set(held)
    cal = get_calendar("NSE")
    for t in trades:
        decided = t["rule"]["entry"]["rebalance_date"]
        assert cal.next_trading_day(decided).isoformat() == t["entry_date"]
        assert cal.next_trading_day(decided).month != int(decided[5:7])
    by_day = {}
    for t in trades:
        by_day.setdefault(t["entry_date"], set()).add(t["symbol"])
    assert max(map(len, by_day.values())) <= 3
    left = [t for t in trades if t["rule"]["exit"] and t["rule"]["exit"]["nodes"] == ["market_trend"]]
    assert left  # the switch to gold sold the stocks


def test_the_rotation_example_decides_and_fills_at_the_same_close(market, run_rule):
    df = us_market()
    market(df)
    trades = detail(run_rule(US_RUN))["trades"]
    closes = {(s, at): c for s, at, c in df.select("instrument", "date_epoch", "close").rows()}
    for t in trades:
        assert t["rule"]["entry"]["rebalance_date"] == t["entry_date"]
        assert t["entry_price"] == pytest.approx(closes[t["symbol"], t["entry_epoch"]], abs=1e-4)
    nodes = {tuple(t["rule"]["entry"]["nodes"]) for t in trades}
    assert {("risk_check", "risk_on", "calm_sectors"), ("risk_check", "risk_on", "core", "market"),
            ("risk_check", "risk_off", "bonds")} <= nodes


@pytest.mark.parametrize("cfg,prices", [(NSE_RUN, nse_market), (US_RUN, us_market)], ids=["next_open", "close"])
def test_later_prices_change_nothing_decided_before_them(cfg, prices, market, run_rule):
    """Every bar after the cut is tripled. What was bought up to it, and the account's value, must not move."""
    df, cut = prices(), epoch("2025-02-28")
    seen = []
    for name, data in (("calm", df), ("shocked", tripled_after(df, cut))):
        market(data)
        got = detail(run_rule(cfg, name))
        lots = [(t["symbol"], t["entry_epoch"], t["entry_price"], t["rule"]["entry"]) for t in got["trades"]
                if t["entry_epoch"] <= cut]
        seen.append((sorted(set(map(repr, lots))), [p for p in got["equity_curve"] if p["epoch"] <= cut]))
    assert seen[0] == seen[1] and len(seen[0][0]) > 5


def test_the_result_says_what_ran(market, run_rule):
    market(nse_market())
    result = run_rule(NSE_RUN)
    values = {"lookback_days": 126, "top_n": 3, "min_turnover": 50000000}
    meta = result["meta"]["rule"]
    assert {k: meta[k] for k in ("name", "schema_version", "parameters", "revision_id", "source_hash")} == {
        "name": "NSE momentum with a trend switch", "schema_version": 1, "parameters": values,
        "revision_id": NSE_RUN["revision"]["id"], "source_hash": HASH}
    # July 2024 to December 2025 ends 18 months; the last one's decision has no next open to fill at.
    assert meta["rebalances"] == {"due": 18, "made": 17, "undecided": []}
    assert result["all_configs"][0]["param_values"] == {"parameters": values}
    assert result["meta"]["strategy_name"] == "strategy_rule"
    assert result["meta"]["capital"] == 5_000_000 and result["meta"]["exchange"] == "NSE"
    assert result["provenance"]["config"]["rule"] == momentum()
    assert set(detail(result)) >= {"summary", "equity_curve", "trades", "monthly_returns", "yearly_returns", "costs"}
    curve = detail(result)["equity_curve"]
    assert curve[0]["value"] == 5_000_000 and curve[-1]["date"] == "2025-12-31"


def test_a_lasting_fall_in_coverage_costs_a_rule_run_only_the_days_until_the_usual_count_follows():
    counts = pl.DataFrame({"epoch": range(240), "n": [2000] * 40 + [900] * 200})
    assert benchmark.sessions(counts, centered=False) == [*range(40), *range(50, 240)]


def test_a_day_the_provider_mostly_missed_is_judged_by_the_days_before_it():
    """Later coverage can't turn an earlier day into a session, or back."""
    counts = pl.DataFrame({"epoch": range(21), "n": [100] * 10 + [40] + [40] * 10})
    better = counts.with_columns(pl.when(pl.col("epoch") > 10).then(100).otherwise(pl.col("n")).alias("n"))
    for later in (counts, better):
        assert 10 not in benchmark.sessions(later, centered=False)
    assert 10 in benchmark.sessions(counts)  # the benchmark's own reading looks both ways


def test_a_run_without_a_revision_says_so(market, run_rule):
    market(us_market())
    meta = run_rule(US_RUN)["meta"]["rule"]
    assert (meta["revision_id"], meta["source_hash"], meta["parameters"]) == (None, None, {})


def test_a_local_run_works_the_same(market, run_rule):
    market(us_market())
    assert provenance.outputs(run_rule(US_RUN, "local", is_hosted=False)) == provenance.outputs(run_rule(US_RUN))


def test_the_curve_starts_before_the_first_sessions_costs(market, run_rule):
    market(us_market())
    rule = cash_rule(universe={"exchange": "NYSE", "symbols": ["SPY"]}, allocation={"asset": {"id": "spy", "symbol": "SPY"}})
    curve = detail(run_rule(request(rule, "2025-01-02", "2025-01-10", start_margin=100_000)))["equity_curve"]
    assert [p["date"] for p in curve[:2]] == ["2025-01-01", "2025-01-02"]
    assert curve[0]["value"] == 100_000 > curve[1]["value"]


def test_the_point_before_the_first_session_opens_no_month_or_year(market, run_rule):
    """NSE traded on 1 January 2025, so the curve starts on 31 December, outside the range asked for."""
    market(nse_market())
    rule = cash_rule(allocation={"asset": {"id": "gold", "symbol": "GOLDBEES"}})
    got = detail(run_rule(request(rule, "2025-01-01", "2025-01-31", start_margin=100_000)))
    curve = got["equity_curve"]
    assert [p["date"] for p in curve[:2]] == ["2024-12-31", "2025-01-01"]
    total = pytest.approx(curve[-1]["value"] / 100_000 - 1, abs=1e-6)  # the first session's costs included
    assert got["monthly_returns"] == {"2025": {"1": total}}
    assert [(y["year"], y["return"]) for y in got["yearly_returns"]] == [(2025, total)]


def test_an_all_cash_rule_gives_a_flat_result(market, run_rule):
    market(nse_market())
    got = detail(run_rule(request(cash_rule(), "2025-01-01", "2025-06-30")))
    assert got["trades"] == [] and {p["value"] for p in got["equity_curve"]} == {1_000_000}


def test_a_profile_sets_the_costs(market, run_rule):
    market(us_market())
    plain = run_rule(US_RUN, "plain")
    cfg = request(rotation(), "2024-09-02", "2025-12-31", start_margin=100_000, execution_profile="stress_v1")
    stressed = run_rule(cfg, "stressed")
    assert "execution_profile" not in plain["meta"]
    assert stressed["meta"]["execution_profile"]["name"] == "stress_v1" and stressed["meta"]["slippage_bps"] == 10
    assert stressed["detailed"][0]["trades"] != plain["detailed"][0]["trades"]
    assert all(t["fills"].keys() == {"entry", "exit"} for t in stressed["detailed"][0]["trades"])
    assert not any("fills" in t for t in plain["detailed"][0]["trades"])


def test_a_benchmark_is_read_on_the_curves_dates(market, run_rule, monkeypatch):
    market(nse_market())
    monkeypatch.setattr(benchmark, "fetch_splits", lambda exchange, symbol: pl.DataFrame())
    cfg = edited(NSE_RUN, "static.benchmark", "NSE:NIFTYBEES")
    result = run_rule(cfg)
    meta = result["meta"]["benchmark"]
    assert meta["ref"] == result["provenance"]["config"]["static"]["benchmark"] == "NSE:NIFTYBEES"
    assert meta["reason"] is None
    assert all("benchmark" in p for p in detail(result)["equity_curve"])


def test_an_empty_benchmark_skips_the_index_for_a_rule(market, run_rule, monkeypatch):
    market(nse_market())
    monkeypatch.setattr(benchmark, "fetch_index", lambda *args, **kw: pytest.fail("unexpected index fetch"))
    result = run_rule(edited(NSE_RUN, "static.benchmark", ""))
    assert result["provenance"]["config"]["static"]["benchmark"] == ""
    assert "benchmark" not in result["meta"]
    assert all("benchmark" not in p for p in detail(result)["equity_curve"])


# --- what is fetched -----------------------------------------------------------------------------

def test_a_rule_with_symbols_fetches_them_and_the_ones_it_names(market, run_rule):
    calls = market(us_market())
    run_rule(US_RUN)
    assert [(c["provider"], c["exchanges"], c["symbols"]) for c in calls] == [
        ("CRDataProvider", ["NYSE"], sorted({*SECTORS, "SPY", "QQQ", "TLT"}))]


def test_a_us_rule_over_an_exchange_also_fetches_the_names_listed_elsewhere(market, run_rule):
    calls = market(us_market(), listed=SECTORS)
    rule = edited(rotation(), "universe.symbols", DELETE)
    trades = detail(run_rule(request(rule, "2024-09-02", "2025-12-31", start_margin=100_000)))["trades"]
    assert [c["symbols"] for c in calls] == [None, ["QQQ", "SPY", "TLT"]]
    assert {"US:QQQ", "US:TLT"} <= {t["symbol"] for t in trades}
    picked = {t["symbol"] for t in trades if "calm_sectors" in t["rule"]["entry"]["nodes"]}
    assert picked <= {f"US:{s}" for s in SECTORS}  # a name fetched for a condition isn't in the universe


def test_a_name_outside_the_symbols_list_is_never_selected(market, run_rule):
    market(us_market())
    trades = detail(run_rule(US_RUN))["trades"]
    picked = {t["symbol"] for t in trades if "calm_sectors" in t["rule"]["entry"]["nodes"]}
    assert picked and picked <= {f"US:{s}" for s in SECTORS}


@pytest.mark.parametrize("static,provider", [
    ({}, "NseChartingRepairedProvider"), ({"data_provider": "nse_charting"}, "NseChartingDataProvider"),
    ({"data_provider": "cr"}, "CRDataProvider")])
def test_an_nse_rule_reads_repaired_prices_unless_told(static, provider, market, run_rule):
    calls = market(nse_market())
    run_rule(request(momentum(), "2025-01-01", "2025-06-30", **static))
    assert [(c["provider"], c["symbols"]) for c in calls] == [(provider, None)]


def test_the_history_reaches_back_for_the_longest_lookback(market, run_rule):
    calls = market(nse_market())
    run_rule(request(momentum(), "2024-07-01", "2025-06-30", {"lookback_days": 252}))
    assert calls[0]["prefetch_days"] >= 253 * 365 / 240


def test_a_bar_on_a_closed_day_is_not_a_session(market, run_rule):
    df = us_market()
    stray = df.filter(pl.col("date_epoch") == epoch("2025-04-17")).with_columns(
        pl.lit(epoch("2025-04-18")).cast(pl.Int64).alias("date_epoch"))  # Good Friday, a full row of bars
    market(df)
    clean = run_rule(US_RUN, "clean")
    market(pl.concat([df, stray]))
    assert provenance.outputs(run_rule(US_RUN, "stray")) == provenance.outputs(clean)


def test_a_spike_on_a_closed_day_never_costs_the_next_session_its_fill(market, run_rule):
    """Beside Good Friday's 210, Monday's 100 looks like the bad bar. The rule and its benchmark hold the same symbol."""
    days = get_calendar("NYSE").trading_day_epochs(epoch("2025-04-01"), epoch("2025-04-30"))
    after = days.index(epoch("2025-04-22"))
    steady = {"XLB": [(at, 100, 100 if i < after else 110) for i, at in enumerate(days)]}
    rule = cash_rule(universe={"exchange": "NYSE", "symbols": ["XLB"]}, allocation={"asset": {"id": "a", "symbol": "XLB"}})
    cfg = request(rule, "2025-04-21", "2025-04-30", benchmark="NYSE:XLB")
    market(frame(steady, exchange="US"))
    clean = detail(run_rule(cfg, "clean"))
    market(frame({"XLB": sorted([*steady["XLB"], (epoch("2025-04-18"), 210, 210)])}, exchange="US"))
    spiked = detail(run_rule(cfg, "spiked"))
    assert spiked["trades"] == clean["trades"] and clean["trades"][0]["entry_date"] == "2025-04-21"
    assert [p["value"] for p in spiked["equity_curve"]] == [p["value"] for p in clean["equity_curve"]]


@pytest.mark.parametrize("close", [None, 0.0])
def test_a_bar_with_no_close_inside_a_lookback_counts_as_no_bar(close, market, run_rule):
    df = us_market()
    hit = pl.col("symbol").is_in(["SPY", "XLB", "XLK"]) & (pl.col("date_epoch") == epoch("2025-05-06"))
    market(df.filter(~hit))
    gone = run_rule(US_RUN, "gone")
    market(df.with_columns(pl.when(hit).then(pl.lit(close, pl.Float64)).otherwise(pl.col("close")).alias("close")))
    assert provenance.outputs(run_rule(US_RUN, "blank")) == provenance.outputs(gone)


@pytest.mark.parametrize("exchange,listed,index", [
    ("NSE", "NSE", "NSEI"), ("BSE", "BSE", "BSESN"), ("LSE", "LSE", "FTSE"),
    ("NYSE", "US", "GSPC"), ("NASDAQ", "US", "IXIC")])
def test_a_rule_runs_on_every_exchange(exchange, listed, index, market, run_rule):
    days = get_calendar(exchange).trading_day_epochs(epoch("2025-01-02"), epoch("2025-05-30"))
    prices = {s: [wave(i, k, 0.001 * k) for i in range(len(days))] for k, s in enumerate(["AAA", "BBB", "CCC"])}
    market(frame(bars(prices, days), exchange=listed))
    rule = cash_rule(universe={"exchange": exchange}, allocation={"asset": {"id": "a", "symbol": "BBB"}},
                     rebalance={"frequency": "monthly", "on": "last_trading_day", "execution": "next_open"})
    result = run_rule(request(rule, "2025-02-03", "2025-05-30"))
    assert {t["symbol"] for t in detail(result)["trades"]} == {f"{listed}:BBB"}
    assert result["meta"]["rule"]["rebalances"] == {"due": 4, "made": 3, "undecided": []}
    meta = result["meta"]["benchmark"]
    assert meta["ref"] == result["provenance"]["config"]["static"]["benchmark"] == f"INDEX:{index}"
    assert meta["name"] == index  # The fixture names each index after the symbol it was asked for.
    assert meta["currency"] == get_calendar(exchange).currency and meta["reason"] is None
    curve = detail(result)["equity_curve"]
    assert curve[0]["benchmark"] == result["meta"]["capital"]
    assert all(p["benchmark"] > curve[0]["benchmark"] for p in curve[1:])


@pytest.mark.parametrize("next_close,bought", [(250, "XLB"), (100, None)], ids=["it holds", "it reverts"])
def test_a_later_close_that_proves_a_bar_bad_never_changes_the_choice(next_close, bought, market, run_rule):
    """XLB jumps to 250 on 6 May. Only 7 May's close shows whether that bar was bad, so on 6 May the rule picks
    XLB either way. A bar that proves bad is no price to buy at, so nothing is bought, and never XLK instead."""
    days = get_calendar("NYSE").trading_day_epochs(epoch("2025-01-02"), epoch("2025-05-07"))
    calm = {s: [100 + 0.01 * k * i for i in range(len(days))] for k, s in enumerate(["XLB", "XLK"])}
    calm["XLB"][-2:] = 250, next_close
    market(frame(bars(calm, days), exchange="US"))
    rule = cash_rule(universe={"exchange": "NYSE", "symbols": ["XLB", "XLK"]},
                     signals={"gain": {"indicator": "total_return", "lookback": 5}},
                     allocation={"select": {"id": "top", "rank_by": "gain", "order": "descending", "count": 1,
                                            "weighting": "equal"}})
    trades = detail(run_rule(request(rule, "2025-05-06", "2025-05-07")))["trades"]  # nothing is held before
    chosen = [t["symbol"] for t in trades if t["rule"]["entry"]["rebalance_date"] == "2025-05-06"]
    assert chosen == ([f"US:{bought}"] if bought else [])


def test_a_day_one_listed_symbol_misses_is_still_a_session(market, run_rule):
    """The exchange was open on Tuesday 6 May, so Monday's order for the suspended XLB is dropped, not moved."""
    df = us_market()
    market(df.filter((pl.col("symbol") != "XLB") | (pl.col("date_epoch") != epoch("2025-05-06"))))
    rule = cash_rule(universe={"exchange": "NYSE", "symbols": ["XLB"]}, allocation={"asset": {"id": "xlb", "symbol": "XLB"}},
                     rebalance={"frequency": "daily", "execution": "next_open"})
    got = detail(run_rule(request(rule, "2025-05-05", "2025-05-09")))
    assert "2025-05-06" in {p["date"] for p in got["equity_curve"]}
    first = got["trades"][0]
    assert (first["rule"]["entry"]["rebalance_date"], first["entry_date"]) == ("2025-05-06", "2025-05-07")


def test_a_symbol_of_another_exchange_never_mixes_with_the_rules_own(market, run_rule):
    """Asked for XLB and XLB.NS, the provider returns both under the bare name XLB. On 8 May only the second trades."""
    every = us_market()
    df = every.filter((pl.col("symbol") != "XLB") | (pl.col("date_epoch") != epoch("2025-05-08")))
    indian = every.filter(pl.col("symbol") == "XLB").with_columns(
        [(pl.col(c) * 80).alias(c) for c in ("open", "high", "low", "close", "average_price")]
        + [pl.lit("NSE:XLB").alias("instrument"), pl.lit("NSE").alias("exchange")])
    rule = cash_rule(universe={"exchange": "NYSE", "symbols": ["XLB", "XLB.NS"]},
                     allocation={"asset": {"id": "xlb", "symbol": "XLB"}})
    cfg = request(rule, "2025-05-01", "2025-05-14")
    market(df)
    alone = run_rule(cfg, "alone")
    market(pl.concat([df, indian]))
    assert detail(run_rule(cfg, "both"))["equity_curve"] == detail(alone)["equity_curve"]


def test_a_day_most_symbols_miss_is_no_session_whatever_follows(market, run_rule):
    """Coverage falls for good on 2 June. A window that looked ahead would call that day normal."""
    kept = pl.col("symbol").is_in(["SPY", "QQQ", "TLT", "XLP"])
    market(us_market().filter(kept | (pl.col("date_epoch") < epoch("2025-06-02"))))
    result = run_rule(edited(US_RUN, "static.benchmark", "NYSE:SPY"))
    dates = {p["date"] for p in detail(result)["equity_curve"]}
    assert "2025-05-30" in dates and "2025-06-02" not in dates
    assert result["meta"]["benchmark"]["reason"] is None  # SPY itself never missed a day


def test_a_benchmark_reads_the_same_whether_or_not_the_rule_names_it(market, run_rule):
    """The curve starts on Sunday, so the base is the last bar before it: a stray one on Good Friday, 18 April.
    SPY's price on 7 May is bad, and the benchmark leaves it out either way."""
    bad = (pl.col("symbol") == "SPY") & (pl.col("date_epoch") == epoch("2025-05-07"))
    df = us_market().with_columns(pl.when(bad).then(pl.col("close") * 3).otherwise(pl.col("close")).alias("close"))
    stray = df.filter(pl.col("date_epoch") == epoch("2025-04-17")).with_columns(
        pl.lit(epoch("2025-04-18")).cast(pl.Int64).alias("date_epoch"), pl.col("close") * 1.1)
    market(pl.concat([df, stray]))
    values = []
    for symbols in (["XLB"], ["SPY", "XLB"]):
        rule = cash_rule(universe={"exchange": "NYSE", "symbols": symbols}, allocation={"asset": {"id": "a", "symbol": "XLB"}})
        result = run_rule(request(rule, "2025-04-21", "2025-05-30", benchmark="NYSE:SPY"), str(len(symbols)))
        values.append([p["benchmark"] for p in detail(result)["equity_curve"]])
    assert values[0] == values[1]


# --- warnings ------------------------------------------------------------------------------------

def warned(result):
    return {w["code"]: w["count"] for w in result["provenance"]["warnings"]}


@pytest.mark.parametrize("cfg,prices", [(NSE_RUN, nse_market), (US_RUN, us_market)], ids=["nse", "nyse"])
def test_a_rule_on_whole_prices_warns_of_nothing(cfg, prices, market, run_rule):
    market(prices())
    assert warned(run_rule(cfg)) == {}


def test_a_listed_symbol_with_no_prices_is_counted(market, run_rule):
    market(us_market().filter(pl.col("symbol") != SECTORS[0]))
    assert warned(run_rule(US_RUN)) == {"symbols_missing": 1}


def test_a_listed_symbol_whose_bars_hold_no_price_is_counted(market, run_rule):
    no_price = [pl.when(pl.col("symbol") == SECTORS[0]).then(None).otherwise(pl.col(c)).alias(c)
                for c in ("open", "high", "low", "close", "average_price")]
    market(us_market().with_columns(no_price))
    assert warned(run_rule(US_RUN)) == {"symbols_missing": 1}


def test_a_stretch_with_no_prices_is_counted(market, run_rule):
    hole = pl.col("date_epoch").is_between(epoch("2025-06-02"), epoch("2025-06-13"))
    market(us_market().filter(~hole))
    assert warned(run_rule(US_RUN)) == {"prices_have_gaps": 10}


def test_a_stray_day_that_is_no_session_is_not_a_thin_one(market, run_rule):
    df = us_market()
    stray = df.filter(pl.col("symbol").is_in(["QQQ", "SPY"]) & (pl.col("date_epoch") == epoch("2025-04-17")))
    market(pl.concat([df, stray.with_columns(pl.lit(epoch("2025-04-19")).cast(pl.Int64).alias("date_epoch"))]))
    assert warned(run_rule(US_RUN)) == {}


def test_a_session_whose_closes_are_missing_is_a_thin_one(market, run_rule):
    at = pl.col("date_epoch") == epoch("2025-06-04")
    market(us_market().with_columns(pl.when(at).then(None).otherwise(pl.col("close")).alias("close")))
    assert warned(run_rule(US_RUN)) == {"thin_session": 1}


# --- runs with no result -------------------------------------------------------------------------

def no_result(cfg, tmp_path, monkeypatch, capsys, kind="NoResultError"):
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 1 and not out.exists()
    line = last_stderr_line(capsys)
    assert line.startswith(f"{kind}: ")
    return line


@pytest.mark.parametrize("last", ["2020-01-01", "2024-08-23"], ids=["never", "six sessions too old"])
def test_a_named_symbol_with_no_prices_ends_the_run(last, market, tmp_path, monkeypatch, capsys):
    market(us_market().filter((pl.col("symbol") != "TLT") | (pl.col("date_epoch") <= epoch(last))))
    assert "TLT" in no_result(US_RUN, tmp_path, monkeypatch, capsys)


def test_a_named_symbol_with_only_a_closed_days_bar_ends_the_run(market, tmp_path, monkeypatch, capsys):
    df = us_market()
    stray = df.filter((pl.col("symbol") == "TLT") & (pl.col("date_epoch") == epoch("2025-04-17"))).with_columns(
        pl.lit(epoch("2025-04-18")).cast(pl.Int64).alias("date_epoch"))
    market(pl.concat([df.filter(pl.col("symbol") != "TLT"), stray]))
    assert "TLT" in no_result(request(rotation(), "2025-04-14", "2025-05-30"), tmp_path, monkeypatch, capsys)


def test_a_mistyped_name_on_a_whole_nse_rule_ends_the_run_after_one_fetch(market, tmp_path, monkeypatch, capsys):
    calls = market(nse_market())
    rule = cash_rule(allocation={"asset": {"id": "gold", "symbol": "GOLDBEE"}})
    assert "GOLDBEE" in no_result(request(rule, "2025-01-01", "2025-06-30"), tmp_path, monkeypatch, capsys)
    assert len(calls) == 1


def test_no_prices_at_all_ends_the_run(market, tmp_path, monkeypatch, capsys):
    market(us_market().clear())
    assert "no price data" in no_result(US_RUN, tmp_path, monkeypatch, capsys)


def test_a_failed_fetch_ends_the_run_with_its_reason(market, tmp_path, monkeypatch, capsys):
    market(nse_market())

    def broken(self, **kw):
        raise DataFetchError("the split calendar query returned no rows")
    monkeypatch.setattr(data_provider.NseChartingRepairedProvider, "fetch_ohlcv", broken)
    assert "split calendar" in no_result(NSE_RUN, tmp_path, monkeypatch, capsys, "DataFetchError")


def test_a_failed_read_of_the_sessions_ends_the_run_with_its_reason(market, tmp_path, monkeypatch, capsys):
    market(nse_market())

    def broken(sql, client):
        raise CetaResearchError("Submit failed (403): forbidden")
    monkeypatch.setattr(benchmark, "_query", broken)
    assert no_result(NSE_RUN, tmp_path, monkeypatch, capsys, "DataFetchError") == (
        "DataFetchError: the session query failed (CetaResearchError: Submit failed (403): forbidden)")


def test_a_session_read_with_no_rows_is_a_failed_read_and_not_missing_prices(market, tmp_path, monkeypatch, capsys):
    market(us_market())
    monkeypatch.setattr(benchmark, "_query", lambda sql, client: pl.DataFrame())
    code, _ = run_main(tmp_path, monkeypatch, US_RUN)
    err = capsys.readouterr().err
    assert code == 1 and err.strip().splitlines()[-1] == "DataFetchError: the session query returned no sessions"
    assert "RunWarnings" not in err


@pytest.mark.parametrize("read", ["prices", "sessions"])
def test_a_local_run_raises_a_failed_read(read, market, tmp_path, monkeypatch):
    market(us_market())

    def broken(*args, **kw):
        raise DataFetchError("no answer")
    if read == "prices":
        monkeypatch.setattr(data_provider.CRDataProvider, "fetch_ohlcv", broken)
    else:
        monkeypatch.setattr(benchmark, "_query", broken)
    with pytest.raises(DataFetchError, match="no answer"):
        run_main(tmp_path, monkeypatch, US_RUN, is_hosted=False)


def test_a_local_run_with_no_prices_still_exits_0(market, tmp_path, monkeypatch):
    market(us_market().clear())
    code, out = run_main(tmp_path, monkeypatch, US_RUN, is_hosted=False)
    assert code == 0 and not out.exists()


def test_a_window_with_no_rebalance_ends_the_run(market, tmp_path, monkeypatch, capsys):
    market(nse_market())
    cfg = request(momentum(), "2025-03-03", "2025-03-20")
    assert "rebalance" in no_result(cfg, tmp_path, monkeypatch, capsys)


def test_a_rule_that_never_has_its_history_ends_the_run(market, tmp_path, monkeypatch, capsys):
    market(nse_market().filter(pl.col("date_epoch") >= epoch("2025-01-01")))
    cfg = request(momentum(), "2025-01-01", "2025-06-30")
    assert "history" in no_result(cfg, tmp_path, monkeypatch, capsys)


def test_rebalances_that_could_not_be_decided_are_listed(market, run_rule):
    market(nse_market().filter(pl.col("date_epoch") >= epoch("2024-06-03")))
    # 200 sessions of the index are there from the end of March 2025 on.
    counts = run_rule(request(momentum(), "2025-01-01", "2025-06-30"))["meta"]["rule"]["rebalances"]
    assert counts == {"due": 6, "made": 3, "undecided": ["2025-01-31", "2025-02-28"]}


def test_a_named_symbols_last_bar_counts_for_five_sessions(market, run_rule):
    df = us_market()
    rule = cash_rule(universe={"exchange": "NYSE", "symbols": ["XLB"]}, signals={"price": {"indicator": "close"}},
                     allocation={"if": {"id": "a", "condition": {"compare": {
                         "left": {"signal": "price", "symbol": "SPY"}, "op": "gt", "right": {"value": 0}}},
                         "then": {"asset": {"id": "xlb", "symbol": "XLB"}}, "else": {"cash": {"id": "none"}}}})
    gone = (pl.col("symbol") == "SPY") & (pl.col("date_epoch") > epoch("2025-05-02"))
    market(df.filter(~gone))
    counts = run_rule(request(rule, "2025-05-01", "2025-05-14"))["meta"]["rule"]["rebalances"]
    assert counts == {"due": 10, "made": 7, "undecided": ["2025-05-12", "2025-05-13", "2025-05-14"]}


# --- what is refused, before any fetch -----------------------------------------------------------

@pytest.mark.parametrize("path,value,field", [
    ("rule.rebalance.execution", "open", "rule.rebalance.execution"),
    ("rule.universe.exchange", "XNSE", "rule.universe.exchange"),
    ("rule", None, "rule"),
    ("parameters", {"top_n": 31}, "parameters.top_n"),
    ("parameters", {"nope": 1}, "parameters.nope"),
    ("parameters", None, "parameters"),
    ("scanner", {}, "scanner"),
    ("Bad Section", {}, "<unknown key>"),
    ("static.start_epoch", 1.5, "static.start_epoch"),
    ("static.start_epoch", True, "static.start_epoch"),
    ("static.start_epoch", epoch("2026-01-01"), "static.start_epoch"),
    ("static.start_epoch", 1736726400000, "static.start_epoch"),  # milliseconds
    ("static.start_epoch", -1, "static.start_epoch"),
    ("static.end_epoch", 1736726400000, "static.end_epoch"),
    ("static.end_epoch", "x", "static.end_epoch"),
    ("static.end_epoch", float("inf"), "static.end_epoch"),
    ("static.start_margin", 0, "static.start_margin"),
    ("static.start_margin", float("nan"), "static.start_margin"),
    ("static.data_provider", "bhavcopy", "static.data_provider"),
    ("static.data_provider", ["cr"], "static.data_provider"),
    ("static.benchmark", "x; DROP", "static.benchmark"),
    ("static.execution_profile", "free", "static.execution_profile"),
    ("static.execution_profile", [], "static.execution_profile"),
    ("static.slippage_rate", 0, "static.slippage_rate"),
    ("static.prefetch_days", 1, "static.prefetch_days"),
    ("revision", {"id": "a"}, "revision.source_hash"),
    ("revision", {"id": "a b", "source_hash": HASH}, "revision.id"),
    ("revision", {"id": "", "source_hash": HASH}, "revision.id"),
    ("revision", {"id": "a", "source_hash": "a" * 64}, "revision.source_hash"),
    ("revision", {"id": "a", "source_hash": HASH, "x": 1}, "revision.x"),
    ("revision", None, "revision"),
])
def test_a_bad_request_is_refused_before_any_fetch(path, value, field, tmp_path, monkeypatch, capsys):
    sent = stub_queries(monkeypatch, lambda sql, fmt: b"")
    cfg = edited(NSE_RUN, path, value)
    assert refused(cfg) == field
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 2 and not out.exists() and sent == []
    assert last_stderr_line(capsys).startswith(f"ConfigError: {field}: ")


@pytest.mark.parametrize("path,field", [("static.start_epoch", "static.start_epoch"),
                                        ("static.end_epoch", "static.end_epoch"), ("rule", "rule")])
def test_a_missing_part_is_refused(path, field):
    assert refused(edited(NSE_RUN, path, DELETE)) == field


def test_the_guides_example_request_is_accepted():
    hosted.check(guide_request("STRATEGY_RULES.md"))


def test_an_nse_provider_needs_an_nse_rule():
    assert refused(edited(US_RUN, "static.data_provider", "nse_charting")) == "static.data_provider"


def test_a_local_run_checks_the_request_too(tmp_path, monkeypatch):
    sent = stub_queries(monkeypatch, lambda sql, fmt: b"")
    with pytest.raises(ConfigError):
        run_main(tmp_path, monkeypatch, edited(NSE_RUN, "parameters", {"top_n": 0}), is_hosted=False)
    assert sent == []


def test_a_catalog_run_still_takes_no_rule():
    assert refused({"static": {"strategy_type": "low_pe"}, "rule": momentum()}) == "rule"


def test_a_trade_without_a_rule_has_no_rule_key():
    r = BacktestResult("x", {}, "PORTFOLIO", "NSE", 1000)
    r.add_trade(0, 86400, 10, 11, 1)
    assert "rule" not in r.trades[0]
