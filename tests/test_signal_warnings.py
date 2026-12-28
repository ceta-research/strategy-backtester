"""The warnings the generators, the simulation and the benchmark give (ALARM_AUDIT.md names each failure)."""

import json

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from engine import benchmark as B
from engine import pipeline, simulator
from engine.errors import DataFetchError
from engine.signals import earnings_dip, factor_composite, forced_selling_dip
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


def with_index(closes_by_day, crashes=None):
    df = synth.bars(crashes)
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
    assert build_regime_filter(synth.bars(), "", 20) is None
    assert build_regime_filter(synth.bars(), INDEX, 0) is None
    assert current.warnings == {}


@pytest.mark.parametrize("bars", [synth.bars(), with_index({50: 10.0}), with_index({101: None, 102: 0.0, 103: float("nan")})],
                         ids=["absent", "prefetch only", "no usable close"])
def test_a_missing_instrument_stops_the_run_and_names_it(bars, current):
    with pytest.raises(DataFetchError, match=INDEX):
        build_regime_filter(bars, INDEX, 20, start_epoch=day(100))
    assert current.warnings == {"regime_instrument_missing": 1}


def test_a_falling_market_is_a_valid_reading_for_entries_and_exits(current):
    df = with_index(FALLING)
    assert build_regime_filter(df, INDEX, 20, start_epoch=day(100)) == set()
    assert build_regime_filter(df, INDEX, 20, exit_only=True) == {day(i) for i in range(19)}
    assert current.warnings == {}


def test_a_bad_close_costs_only_its_own_session(current):
    holed = {**RISING, 50: None, 300: None, 320: float("inf"), 350: -1.0}
    del holed[400]
    bullish = build_regime_filter(with_index(holed), INDEX, 20, start_epoch=day(100))
    assert {day(i) for i in range(100, N_DAYS)} - bullish == {day(i) for i in (300, 320, 350, 400)}
    assert current.warnings == {"regime_sessions_missing": 4}


def test_a_warm_up_that_is_too_short_is_counted(current):
    build_regime_filter(with_index(RISING), INDEX, 20, start_epoch=day(0))
    assert current.warnings == {"regime_sessions_missing": 19}


def test_a_thin_day_the_regime_instrument_has_no_bar_on_is_not_counted(current):
    holed = {i: c for i, c in RISING.items() if i != 400}
    df = with_index(holed).filter((pl.col("date_epoch") != day(400)) | (pl.col("symbol") == "S0"))
    build_regime_filter(df, INDEX, 20, start_epoch=day(100))
    assert current.warnings == {}


def test_only_a_disabled_external_regime_defers_to_the_internal_one(current):
    assert combine_regimes({1, 2}, {2, 3}) == {2}
    assert combine_regimes(None, {2, 3}) == {2, 3}
    assert combine_regimes(set(), {2, 3}) == set()
    assert combine_regimes({1}, {2}) == set()
    assert current.warnings == {}


HOSTED = ["eod_breakout", "eod_technical", "momentum_cascade", "quality_dip_tiered"]
INTERNAL = ["eod_breakout", "eod_technical", "quality_dip_tiered"]
DIP = {("S6", 680): 0.8}


@pytest.mark.parametrize("strategy", HOSTED)
def test_each_hosted_strategy_with_a_regime_reports_it(strategy, monkeypatch):
    with pytest.raises(DataFetchError, match=INDEX):
        generate(strategy, synth.bars(), monkeypatch, REGIME)
    holed = {i: c for i, c in RISING.items() if i != 600}
    assert generate(strategy, with_index(holed), monkeypatch, REGIME)[1] == {"regime_sessions_missing": 1}


@pytest.mark.parametrize("strategy", HOSTED + [
    "earnings_dip", "enhanced_breakout", "forced_selling_dip", "index_breakout",
    "momentum_dip_quality", "momentum_rebalance", "momentum_top_gainers", "quality_dip_buy",
])
def test_only_the_unfiltered_config_trades_in_a_falling_market(strategy, monkeypatch):
    # The same sweep must produce candidates and keep every one out of the filtered arm.
    cfg = synth.default_config(strategy if strategy in HOSTED else "momentum_cascade")
    if strategy not in HOSTED:
        cfg["static"]["strategy_type"] = strategy
        cfg["entry"], cfg["exit"] = {}, {}
    if strategy in ("earnings_dip", "forced_selling_dip", "momentum_dip_quality"):
        cfg["entry"].update(roe_threshold=[0], pe_threshold=[0])
    if strategy == "momentum_dip_quality":
        cfg["entry"]["momentum_percentile"] = [1.0]
    if strategy == "quality_dip_buy":
        cfg["entry"]["consecutive_positive_years"] = [2]
    if strategy == "forced_selling_dip":
        cfg["entry"]["volume_multiplier"] = [0]
        monkeypatch.setattr(forced_selling_dip, "_fetch_sector_map", lambda *_: {})
    if strategy == "earnings_dip":
        monkeypatch.setattr(earnings_dip, "_fetch_earnings_surprises",
                            lambda *_: {"S6": [{"epoch": day(670), "surprise_pct": 20}]})
    cfg["entry"].update(regime_instrument=["", INDEX], regime_sma_period=[20])
    orders = synth.generate(cfg, with_index(FALLING, DIP))
    assert not orders.is_empty()
    expected = {"1_t1", "1_t2"} if strategy == "quality_dip_tiered" else {"1"}
    assert set(orders["entry_config_ids"]) == expected


@pytest.mark.parametrize("strategy", INTERNAL)
def test_an_internal_regime_with_no_bullish_day_blocks_every_entry(strategy, monkeypatch):
    never = {"regime_instrument": [""], "regime_sma_period": [0], "internal_regime_sma_period": [50],
             "internal_regime_threshold": [1]}
    if strategy == "eod_breakout":
        never["internal_regime_exit_threshold"] = [0]
    orders, warnings = generate(strategy, synth.bars(DIP), monkeypatch, never)
    assert orders.is_empty() and warnings == {}


@pytest.mark.parametrize("strategy", INTERNAL)
def test_a_missing_reading_cant_force_a_sale_but_a_bearish_one_can(strategy, monkeypatch):
    entry = {**REGIME, "force_exit_on_regime_flip": [True], "internal_regime_sma_period": [0]}
    gap = 684
    holed = {i: c for i, c in RISING.items() if i != gap}
    # A real bearish close two days later fills at the following open.
    holed[gap + 2] = 100.0
    orders, warnings = generate(strategy, with_index(holed, DIP), monkeypatch, entry)
    held = orders.filter(pl.col("entry_epoch") <= day(gap - 3), pl.col("exit_epoch") > day(gap))
    assert held.height and held["exit_epoch"].min() == day(gap + 3)
    assert warnings == {"regime_sessions_missing": 1}


@pytest.mark.parametrize("strategy", INTERNAL)
def test_disjoint_regimes_block_entries_even_with_flip_counting(strategy, monkeypatch):
    # Both regimes have bullish days in the run, but never on the same day.
    prices = {i: 110.0 if i == 680 else 100.0 for i in range(N_DAYS)}
    entry = {**REGIME, "internal_regime_sma_period": [20]}
    if strategy == "eod_breakout":
        entry.update(internal_regime_exit_threshold=[0], entry_flip_skip_threshold=[1])
    monkeypatch.setattr(f"engine.signals.{strategy}.compute_internal_regime_epochs", lambda *a, **kw: {day(681)})
    orders, warnings = generate(strategy, with_index(prices, DIP), monkeypatch, entry)
    assert orders.is_empty() and warnings == {}


def test_an_unready_average_doesnt_allow_entries_or_force_exits(current):
    df = with_index(RISING)
    assert build_regime_filter(df, INDEX, N_DAYS + 1, start_epoch=day(700)) == set()
    assert current.warnings == {"regime_sessions_missing": N_DAYS - 700}
    assert build_regime_filter(df, INDEX, N_DAYS + 1, exit_only=True) == set(df["date_epoch"])


def test_a_gap_doesnt_count_as_two_flips(monkeypatch):
    holed = {i: c for i, c in RISING.items() if i != 390}
    entry = {**REGIME, "internal_regime_sma_period": [0], "entry_flip_skip_threshold": [1]}
    orders, _ = generate("eod_breakout", with_index(holed), monkeypatch, entry)
    assert day(391) not in orders["entry_epoch"]
    assert day(392) in orders["entry_epoch"]


@pytest.mark.parametrize("internal_period", [0, 50])
def test_a_missing_separate_exit_regime_stops_only_a_run_that_uses_it(internal_period, monkeypatch):
    entry = {"exit_regime_instrument": [INDEX], "exit_regime_sma_period": [20],
             "internal_regime_sma_period": [internal_period]}
    with pytest.raises(DataFetchError, match=INDEX):
        generate("eod_breakout", synth.bars(), monkeypatch, entry)
    unused = {**entry, "force_exit_on_regime_flip": [False]}
    assert generate("eod_breakout", synth.bars(), monkeypatch, unused)[1] == {}
    orders, warnings = generate("eod_breakout", with_index(FALLING), monkeypatch, entry)
    assert "regime_flip" in orders["exit_reason"] and warnings == {}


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


@pytest.mark.parametrize("strategy,crashes", [
    ("eod_breakout", None),
    ("momentum_cascade", None),
    ("quality_dip_tiered", {("S3", 680): 0.8}),
])
def test_tail_gaps_keep_every_position_with_a_close_since_entry(strategy, crashes, monkeypatch):
    df = synth.bars(crashes)
    whole, said = generate(strategy, df, monkeypatch)
    last = N_DAYS - 3
    orders, warnings = generate(strategy, without_close(df, [last + 1]), monkeypatch)
    # The last raw bar supplies next-open fields. The exit walk ends one bar earlier.
    priced = whole.filter(pl.col("entry_epoch") <= day(last))
    unknown = whole.height - priced.height
    assert said == {} and warnings.get("position_dropped", 0) == unknown
    keys = ["instrument", "entry_epoch", "entry_config_ids"]
    assert_frame_equal(orders.select(keys), priced.select(keys), check_row_order=False)
    closed = orders.filter(pl.col("exit_epoch") == day(last), pl.col("exit_at_close"))
    assert closed.height
    for symbol in closed["instrument"].unique():
        prices = closed.filter(pl.col("instrument") == symbol)["exit_price"]
        assert set(prices) == {synth.at(df, symbol.split(":")[1], last, "close")}


@pytest.mark.parametrize("copies", [1, 2])
def test_technical_tail_gap_keeps_all_entry_and_exit_configs(copies, monkeypatch):
    df = synth.bars({("S2", N_DAYS - 20): 0.95})
    entry = {"direction_score": [{"n_day_ma": 3, "score": 0.54}] * copies}
    exit = {"trailing_stop_pct": [1, 90, 95], "min_hold_time_days": [0]}
    whole, said = generate("eod_technical", df, monkeypatch, entry, exit)
    entries = whole.filter(pl.col("entry_epoch") < day(N_DAYS - 2)).select("instrument", "entry_epoch").unique().height
    left, lost = generate("eod_technical", without_close(df, [N_DAYS - 2, N_DAYS - 1]), monkeypatch, entry, exit)
    assert said == lost == {}
    assert set(left["entry_config_ids"]) == {",".join(str(i + 1) for i in range(copies))}
    assert left["exit_config_ids"].str.split(",").list.len().sum() == 3 * entries
    final = left.filter(pl.col("exit_reason") == "end_of_data")
    assert set(final["exit_epoch"]) == {day(N_DAYS - 3)} and final["exit_at_close"].all()


def test_trending_value_prices_a_null_rebalance_close_from_the_holding(monkeypatch):
    bars = without_close(synth.bars(), [547], ["S6"])  # 1 Jul 2020
    orders, said = generate("trending_value", bars, monkeypatch)
    sale = orders.filter(pl.col("instrument") == "NSE:S6", pl.col("exit_epoch") == day(547))
    assert sale.select("exit_price", "exit_at_close").rows() == [(synth.at(bars, "S6", 546, "close"), True)]
    assert said == {}


@pytest.mark.parametrize("screen, crash", [(456, 420), (639, 600)])
@pytest.mark.parametrize("fill, offset", [("close", 0), ("next_open", 1)])
def test_trending_value_checks_stops_even_when_only_two_stocks_pass(screen, crash, fill, offset, monkeypatch):
    bars = synth.bars({("S6", crash): 0.7})
    thin = (pl.col("date_epoch") == day(screen)) & ~pl.col("symbol").is_in(["S0", "S1"])
    bars = bars.with_columns(pl.when(thin).then(0.0).otherwise(pl.col("volume")).alias("volume"))
    cfg = synth.default_config("trending_value")
    cfg["scanner"]["avg_day_transaction_threshold"] = [{"period": 1, "threshold": 100}]
    cfg["exit"]["exit_fill"] = [fill]
    synth.serve_fundamentals(monkeypatch)
    orders = synth.generate(cfg, bars)
    sales = orders.filter(pl.col("instrument") == "NSE:S6", pl.col("entry_epoch") == day(366))
    assert sales.select("exit_epoch", "exit_at_close").rows() == [(day(crash + offset), not offset)]
    assert not orders.filter(pl.col("exit_epoch") == day(screen)).height


@pytest.mark.parametrize("strategy,entry_day,exit_config", [
    ("low_pe", 548, {"stop_loss_pct": [0.0, 0.1]}),
    ("factor_composite", 671, {"stop_loss_pct": [0.0, 0.3]}),
    # Keep the holding through the final rebalance so the end-of-run exit has to price it.
    ("trending_value", 366, {"min_hold_days": [365, 730]}),
])
def test_only_positions_with_no_close_since_entry_are_dropped(strategy, entry_day, exit_config, monkeypatch):
    # A 20% drop would trigger low_pe's 10% stop if it checked the entry bar.
    bars = synth.bars({("S6", entry_day): 0.8})
    whole, said = generate(strategy, bars, monkeypatch, exit=exit_config)
    position = (pl.col("instrument") == "NSE:S6") & (pl.col("entry_epoch") == day(entry_day))
    assert said == {} and whole.filter(position).height == 2

    # An entry-day close still counts, even when stops start the following day.
    last = without_close(bars, range(entry_day + 1, N_DAYS), ["S6"])
    kept, said = generate(strategy, last, monkeypatch, exit=exit_config)
    exits = kept.filter(position).select("exit_epoch", "exit_price", "exit_at_close")
    assert exits.rows() == [(day(entry_day), synth.at(bars, "S6", entry_day, "close"), True)] * 2
    assert said == {}

    left, lost = generate(strategy, without_close(last, [entry_day], ["S6"]), monkeypatch, exit=exit_config)
    assert (left["exit_epoch"] >= left["entry_epoch"]).all()
    assert_frame_equal(left, whole.filter(~position), check_row_order=False, check_exact=True)
    assert lost == {"position_dropped": 2}


def test_trending_value_cant_price_a_missing_rebalance_bar_from_before_entry(monkeypatch):
    bars = synth.bars().filter(~((pl.col("symbol") == "S6") & (pl.col("date_epoch") == day(456))))
    position = (pl.col("instrument") == "NSE:S6") & (pl.col("entry_epoch") == day(366))
    last = without_close(bars, range(367, 456), ["S6"])
    kept, said = generate("trending_value", last, monkeypatch)
    exits = kept.filter(position).select("exit_epoch", "exit_price")
    assert exits.rows() == [(day(456), synth.at(bars, "S6", 366, "close"))]
    assert said == {}

    orders, said = generate("trending_value", without_close(last, [366], ["S6"]), monkeypatch)
    assert orders.filter(position).is_empty()
    assert said == {"position_dropped": 1}


def test_trending_value_ignores_a_partial_bar_before_the_final_entry(monkeypatch):
    # S6 stops out at the last rebalance (day 639). Missing opens delay re-entry
    # until day 641, but the daily price history still has day 640's close.
    bars = synth.bars({("S6", 639): 0.7}).with_columns(
        pl.when(pl.col("date_epoch") == day(640)).then(None).otherwise(pl.col("open")).alias("open")
    )
    exit_config = {"min_hold_days": [30, 60]}
    whole, said = generate("trending_value", bars, monkeypatch, exit=exit_config)
    position = (pl.col("instrument") == "NSE:S6") & (pl.col("entry_epoch") == day(641))
    assert said == {} and whole.filter(position).height == 2

    missing = without_close(bars, range(641, N_DAYS), ["S6"])
    left, lost = generate("trending_value", missing, monkeypatch, exit=exit_config)
    assert left.filter(position).is_empty()
    assert_frame_equal(left, whole.filter(~position), check_row_order=False, check_exact=True)
    assert lost == {"position_dropped": 2}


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
        monkeypatch.setattr(simulator, "process", simulate)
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
    real, runs = simulator.process, []

    def simulate(*args):
        log, ids, snapshot, positions, trades = real(*args)
        runs.append(1)
        assert "missing_avg_txn_events" not in snapshot
        if len(runs) == 2:
            snapshot["missing_avg_txn_events"] = [{}, {}, {}]
        return log, ids, snapshot, positions, trades
    assert pipeline_warnings(tmp_path, monkeypatch, simulate, multiprocessing_workers=1) == {"liquidity_cap_skipped": 3}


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
