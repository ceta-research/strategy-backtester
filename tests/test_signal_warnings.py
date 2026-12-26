"""The warnings the generators, the simulation and the benchmark give (ALARM_AUDIT.md names each failure)."""

import json

import polars as pl
import pytest

from engine import benchmark as B
from engine import pipeline
from engine.signals import factor_composite
from engine.signals.base import build_regime_filter, combine_regimes
from lib import provenance
from tests import synth
from tests.api_stub import stub_queries
from tests.synth import N_DAYS, day
from tests.test_benchmark import CAPITAL, answering, calendar_frame, closes, index_frame, weekdays
from tests.test_benchmark import day as bday

INDEX = "NSE:NIFTYBEES"
REGIME = {"regime_instrument": [INDEX], "regime_sma_period": [20]}


@pytest.fixture(autouse=True)
def current():
    run = provenance.Run({}, "P")
    yield run
    provenance._current = None


def index_bars(closes_by_day):
    """The regime instrument's bars: {day index: close}."""
    return pl.DataFrame([{"date_epoch": day(i), "open": c, "high": c, "low": c, "close": c, "average_price": c,
                          "volume": 1.0, "symbol": "NIFTYBEES", "instrument": INDEX, "exchange": "NSE"}
                         for i, c in closes_by_day.items()], schema_overrides={"close": pl.Float64})


def with_index(closes_by_day):
    df = synth.bars()
    return pl.concat([df, index_bars(closes_by_day).select(df.columns)], how="vertical_relaxed").sort(
        ["instrument", "date_epoch"])


RISING = {i: 100.0 + i for i in range(N_DAYS)}
FALLING = {i: 5000.0 - i for i in range(N_DAYS)}


def generate(strategy, df, monkeypatch, entry=None, exit=None):
    """The strategy's orders on df and the warnings its generator gave."""
    synth.serve_fundamentals(monkeypatch)
    cfg = synth.default_config(strategy)
    cfg["entry"].update(entry or {})
    cfg["exit"].update(exit or {})
    provenance._current.warnings.clear()
    orders = synth.generate(cfg, df)
    return orders, dict(provenance._current.warnings)


# --- the regime filter ---------------------------------------------------------------------------

def test_a_regime_with_every_average_says_nothing(current):
    assert len(build_regime_filter(with_index(RISING), INDEX, 20, start_epoch=day(100))) == N_DAYS - 19
    assert current.warnings == {}


def test_no_regime_asked_for_says_nothing(current):
    assert build_regime_filter(synth.bars(), "", 20) == build_regime_filter(synth.bars(), INDEX, 0) == set()
    assert current.warnings == {}


def test_a_missing_regime_instrument_and_one_never_bullish_are_told_apart(current):
    assert build_regime_filter(synth.bars(), INDEX, 20, start_epoch=day(100)) == set()
    assert current.warnings == {"regime_instrument_missing": 1}
    current.warnings.clear()
    assert build_regime_filter(with_index(FALLING), INDEX, 20, start_epoch=day(100)) == set()
    assert current.warnings == {"regime_filter_dropped": 1}
    current.warnings.clear()
    assert build_regime_filter(with_index(FALLING), INDEX, 20, exit_only=True) == set()
    assert current.warnings == {}


def test_sessions_with_no_average_are_counted_from_the_start_date(current):
    holed = {**RISING, 50: None, 300: None}  # each empties the average for 20 sessions
    del holed[400]                           # and a missing bar for one
    build_regime_filter(with_index(holed), INDEX, 20, start_epoch=day(100))
    assert current.warnings == {"regime_sessions_missing": 21}


def test_a_warm_up_that_is_too_short_is_counted(current):
    build_regime_filter(with_index(RISING), INDEX, 20, start_epoch=day(0))
    assert current.warnings == {"regime_sessions_missing": 19}


def test_a_thin_day_the_regime_instrument_has_no_bar_on_is_not_counted(current):
    holed = {i: c for i, c in RISING.items() if i != 400}
    df = with_index(holed).filter((pl.col("date_epoch") != day(400)) | (pl.col("symbol") == "S0"))
    build_regime_filter(df, INDEX, 20, start_epoch=day(100))
    assert current.warnings == {}


def test_combining_regimes_keeps_the_rule_and_says_when_nothing_is_left(current):
    assert combine_regimes({1, 2}, {2, 3}) == {2}
    assert combine_regimes(set(), {2, 3}) == {2, 3}
    assert current.warnings == {}
    assert combine_regimes({1}, {2}) == set() == combine_regimes(set(), set())
    assert current.warnings == {"regime_filter_dropped": 2}


@pytest.mark.parametrize("strategy", ["eod_breakout", "eod_technical", "momentum_cascade", "quality_dip_tiered"])
def test_each_hosted_strategy_with_a_regime_reports_it(strategy, monkeypatch):
    assert generate(strategy, synth.bars(), monkeypatch, REGIME)[1] == {"regime_instrument_missing": 1}
    holed = {i: c for i, c in RISING.items() if i != 600}
    assert generate(strategy, with_index(holed), monkeypatch, REGIME)[1] == {"regime_sessions_missing": 1}


@pytest.mark.parametrize("strategy", ["eod_breakout", "eod_technical", "quality_dip_tiered"])
def test_an_internal_regime_with_no_bullish_day_is_reported(strategy, monkeypatch):
    never = {"regime_instrument": [""], "regime_sma_period": [0], "internal_regime_sma_period": [50],
             "internal_regime_threshold": [1]}
    if strategy == "eod_breakout":
        never["internal_regime_exit_threshold"] = [0]
    assert generate(strategy, synth.bars(), monkeypatch, never)[1] == {"regime_filter_dropped": 1}


@pytest.mark.parametrize("forced,df,want", [
    (True, with_index(FALLING), {"exit_regime_empty": 1}),
    (True, synth.bars(), {"regime_instrument_missing": 1, "exit_regime_empty": 1}),
    (True, with_index(RISING), {}),
    (False, with_index(FALLING), {}),
    (False, synth.bars(), {}),
], ids=["never bullish", "missing", "bullish", "not used", "missing, not used"])
def test_the_exit_regime_is_reported_only_when_it_forces_exits(forced, df, want, monkeypatch):
    got = generate("eod_breakout", df, monkeypatch, {"force_exit_on_regime_flip": [forced], "exit_regime_instrument": [INDEX],
                                                     "exit_regime_sma_period": [20]})
    assert got[1] == want


# --- fundamentals --------------------------------------------------------------------------------

@pytest.mark.parametrize("strategy", ["factor_composite", "low_pe", "trending_value"])
def test_fundamentals_no_screen_could_use_are_reported_once(strategy, monkeypatch):
    def run(first_period):
        cfg = synth.default_config(strategy)
        cfg["exit"]["exit_fill"] = ["next_open", "close"]  # two configs, one report
        cfg["simulation"]["exit_before_entry"] = [True]  # rows that fill both ways must set it
        synth.serve_fundamentals(monkeypatch, synth.fundamentals([first_period]))
        provenance._current.warnings.clear()
        orders = synth.generate(cfg, synth.bars())
        return orders, dict(provenance._current.warnings)
    assert run(day(-275))[1] == {}
    orders, warned = run(day(2 * N_DAYS))
    assert warned == {"fundamentals_uncovered": 1}
    assert (orders.height > 0) == (strategy == "factor_composite")


@pytest.mark.parametrize("strategy", ["factor_composite", "low_pe"])
def test_fundamentals_only_the_last_date_could_use_are_reported(strategy, monkeypatch):
    # Neither strategy picks on its last rebalance date. 120 days before 1 Dec 2020 is after every earlier one's.
    last = {"factor_composite": day(700), "low_pe": day(639)}[strategy]
    synth.serve_fundamentals(monkeypatch, synth.fundamentals([last - 120 * 86400]))
    synth.generate(synth.default_config(strategy), synth.bars())
    assert provenance._current.warnings == {"fundamentals_uncovered": 1}


def test_fundamentals_of_a_stock_factor_composite_cant_rank_dont_count(monkeypatch):
    """It ranks the stocks with a momentum score, so S6, with none, covers nobody."""
    scores = factor_composite.compute_momentum_scores
    monkeypatch.setattr(factor_composite, "compute_momentum_scores",
                        lambda *a: {k: v for k, v in scores(*a).items() if k != "NSE:S6"})
    synth.serve_fundamentals(monkeypatch, synth.fundamentals().filter(pl.col("symbol") == "S6.NS"))
    assert synth.generate(synth.default_config("factor_composite"), synth.bars()).height > 0
    assert provenance._current.warnings == {"fundamentals_uncovered": 1}


def test_a_low_pe_rebalance_with_too_few_stocks_runs_no_screen(monkeypatch):
    synth.serve_fundamentals(monkeypatch, synth.fundamentals([day(2 * N_DAYS)]))
    cfg = synth.default_config("low_pe")
    cfg["entry"]["min_stocks"] = [len(synth.SYMBOLS) + 1]
    synth.generate(cfg, synth.bars())
    assert provenance._current.warnings == {}


@pytest.mark.parametrize("strategy", ["factor_composite", "low_pe", "trending_value"])
def test_a_scanner_that_passes_nothing_is_not_a_fundamentals_problem(strategy, monkeypatch):
    synth.serve_fundamentals(monkeypatch, synth.fundamentals([day(2 * N_DAYS)]))
    cfg = synth.default_config(strategy)
    cfg["scanner"]["price_threshold"] = [1e9]
    synth.generate(cfg, synth.bars())
    assert provenance._current.warnings == {}


# --- positions -----------------------------------------------------------------------------------

def without_close(df, days, symbols=synth.SYMBOLS):
    gone = pl.col("date_epoch").is_in([day(d) for d in days]) & pl.col("symbol").is_in(symbols)
    return df.with_columns(pl.when(gone).then(None).otherwise(pl.col("close")).alias("close"))


@pytest.mark.parametrize("strategy,days,crashes", [
    ("eod_breakout", [N_DAYS - 2], None),
    ("momentum_cascade", [N_DAYS - 2], None),
    ("quality_dip_tiered", [N_DAYS - 2], {("S3", 680): 0.8}),
])
def test_a_position_with_no_close_to_end_on_is_counted(strategy, days, crashes, monkeypatch):
    df = synth.bars(crashes)
    whole, said = generate(strategy, df, monkeypatch)
    left, lost = generate(strategy, without_close(df, days), monkeypatch)
    assert "position_dropped" not in said and left.height < whole.height
    assert lost["position_dropped"] == whole.height - left.height


@pytest.mark.parametrize("copies", [1, 2])
def test_eod_technical_counts_each_entry_and_exit_config_it_loses(copies, monkeypatch):
    """Entry configs that share a signal, and exit configs that share an exit, share one order row."""
    df = synth.bars({("S2", N_DAYS - 20): 0.95})
    entry = {"direction_score": [{"n_day_ma": 3, "score": 0.54}] * copies}
    exit = {"trailing_stop_pct": [1, 90, 95], "min_hold_time_days": [0]}
    whole, said = generate("eod_technical", df, monkeypatch, entry, exit)
    entries = whole.filter(pl.col("entry_epoch") < day(N_DAYS - 2)).select("instrument", "entry_epoch").unique().height
    left, lost = generate("eod_technical", without_close(df, [N_DAYS - 2, N_DAYS - 1]), monkeypatch, entry, exit)
    kept = left["exit_config_ids"].str.split(",").list.len().sum()
    assert "position_dropped" not in said and 0 < kept < 3 * entries
    assert lost["position_dropped"] == copies * (3 * entries - kept)


def test_trending_value_counts_a_holding_it_sells_on_a_day_with_no_close(monkeypatch):
    _, said = generate("trending_value", without_close(synth.bars(), [547], ["S6"]), monkeypatch)  # 1 Jul 2020
    assert said == {"position_dropped": 1}


# --- the simulation and the benchmark ------------------------------------------------------------

def pipeline_warnings(tmp_path, monkeypatch, simulate=None, bars=None, symbols=(), **static):
    """The warnings in the result of eod_breakout on the synthetic bars, two simulation configs."""
    cfg = synth.default_config("eod_breakout")
    cfg["static"].update({"data_provider": "nse_charting", **static})
    cfg["simulation"]["max_positions"] = [3, 5]
    cfg["scanner"]["instruments"] = [[{"exchange": "NSE", "symbols": list(symbols)}]]
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    if simulate:
        monkeypatch.setattr(pipeline.simulator, "process", simulate)
    sweep = pipeline.run_pipeline(str(path), data_provider=synth.Provider(synth.bars() if bars is None else bars))
    assert len(sweep.configs) == 2
    return {w["code"]: w["count"] for w in sweep.provenance.to_dict()["warnings"]}


def test_a_run_checks_the_prices_it_got(tmp_path, monkeypatch):
    holed = synth.bars().filter(~pl.col("date_epoch").is_between(day(600), day(629)))
    assert "prices_have_gaps" in pipeline_warnings(tmp_path, monkeypatch, bars=holed)


def test_a_run_counts_the_listed_symbols_it_got_no_prices_for(tmp_path, monkeypatch):
    listed = [*synth.SYMBOLS, "NOPE", "GONE"]
    assert pipeline_warnings(tmp_path, monkeypatch, symbols=listed) == {"symbols_missing": 2}


def test_orders_placed_without_their_liquidity_cap_are_counted_over_the_sweep(tmp_path, monkeypatch):
    real, runs = pipeline.simulator.process, []

    def simulate(*args):
        log, ids, snapshot, positions, trades = real(*args)
        runs.append(1)
        assert "missing_avg_txn_events" not in snapshot
        if len(runs) == 2:
            snapshot["missing_avg_txn_events"] = [{}, {}, {}]
        return log, ids, snapshot, positions, trades
    assert pipeline_warnings(tmp_path, monkeypatch, simulate) == {"liquidity_cap_skipped": 3}


def test_an_unreadable_benchmark_is_reported_once_for_a_sweep(tmp_path, monkeypatch):
    stub_queries(monkeypatch, answering(fail=True))
    assert pipeline_warnings(tmp_path, monkeypatch, benchmark="INDEX:NSEI") == {"benchmark_unreadable": 1}


def read_twice(ref="INDEX:NSEI"):
    bm = B.Benchmark.fetch(ref, "nse_charting", None, pl.DataFrame(), ["NSE"], bday(0), bday(30))
    for _ in range(2):
        bm.read([bday(i) for i in range(31)], CAPITAL)
    return dict(provenance._current.warnings)


@pytest.mark.parametrize("index,want", [
    (index_frame([]), {"benchmark_unreadable": 1}),
    (index_frame(closes(weekdays(0, 30)), currency="?"), {"benchmark_unreadable": 1}),
    (index_frame(closes(weekdays(3, 30))), {"benchmark_unreadable": 1}),
    (index_frame(closes(weekdays(0, 7))), {"benchmark_unreadable": 1}),
    (index_frame(closes(weekdays(0, 30)), currency="USD"), {}),
    (index_frame(closes(weekdays(0, 30))), {}),
], ids=["no rows", "no currency", "late", "gap", "another currency", "good"])
def test_a_benchmark_is_reported_only_when_its_data_is_the_reason(index, want, monkeypatch):
    stub_queries(monkeypatch, answering(index=index, calendar=calendar_frame(weekdays(0, 30))))
    assert read_twice() == want


def test_a_benchmark_with_no_sessions_is_reported(monkeypatch):
    stub_queries(monkeypatch, answering(index=index_frame(closes(weekdays(0, 30)))))
    assert read_twice()["benchmark_sessions_empty"] == 1
