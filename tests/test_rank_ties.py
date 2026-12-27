"""Position limits must pick the same instruments regardless of input order."""

import polars as pl
import pytest

from engine.intraday_simulator_v2 import _rank_entries
from engine.ranking import sort_orders, sort_orders_by_top_performer
from engine.signals import factor_composite, low_pe, trending_value
from tests import synth


@pytest.mark.parametrize("nulls_last", [True, False])
@pytest.mark.parametrize("mode, supplied_dip", [
    ("top_gainer", False),
    ("top_average_txn", False),
    ("top_dipper", False),
    ("top_dipper", True),
])
def test_order_ties_across_input_orders(mode, supplied_dip, nulls_last):
    # A and M tie on all measures. B and Y first trade on the entry day.
    ticks = pl.DataFrame([
        (inst, day, close, close, 1)
        for inst in "ZMYAB"
        for day, close in enumerate([100, 100, 90 if inst == "Z" else 110, 100])
        if inst not in "BY" or day == 3
    ], schema=["instrument", "date_epoch", "close", "average_price", "volume"], orient="row")
    orders = ticks.select("instrument", entry_epoch="date_epoch")
    # With more orders than bars the inner join needn't follow the sorted tick frame.
    orders = pl.concat([orders.with_columns(entry_config_ids=pl.lit(tier)) for tier in ("1_t1", "1_t2")])
    if supplied_dip:
        orders = orders.with_columns(dip_pct=pl.col("instrument").replace_strict(
            {"Z": 0.1, "A": 0.0, "M": 0.0}, default=None))
    config = {"order_sorting_type": mode, "order_ranking_window_days": 2, "ranking_nulls_last": nulls_last}
    if supplied_dip:
        # Supplied dips rank the orders themselves, so each tier counts.
        ranked = [("Z", 1.5), ("A", 4.5), ("M", 4.5)]
    elif mode == "top_dipper":
        ranked = [("Z", 1.0), ("A", 2.5), ("M", 2.5)]
    else:
        ranked = [("A", 1.5), ("M", 1.5), ("Z", 3.0)]
    new = [("B", None), ("Y", None)]
    expected = ranked + new if nulls_last else new + ranked
    reference = sort_orders(orders, config, ticks)
    assert reference["entry_epoch"].is_sorted()
    for frame in (orders.reverse(), orders.sample(fraction=1, shuffle=True, seed=7)):
        result = sort_orders(frame, config, ticks)
        assert result.equals(reference)
    last_day = reference.filter(pl.col("entry_epoch") == 3)
    assert last_day.select("instrument", "rank", "entry_config_ids").rows() == [
        (inst, rank, tier) for inst, rank in expected for tier in ("1_t1", "1_t2")
    ]


def test_performance_ties_use_previous_rank_before_instrument():
    orders = pl.DataFrame([
        {"instrument": inst, "entry_epoch": synth.day(i), "exit_epoch": synth.day(i + 1),
         "entry_price": 100.0, "exit_price": 110.0, "rank": rank}
        for i in (0, 2) for inst, rank in [("C", 1.5), ("A", 3.0), ("B", 1.5)]
    ])
    for frame in (orders, orders.reverse()):
        result = sort_orders_by_top_performer(frame, {}, 30)
        # No history on the first date, identical realized profits on the second.
        assert result["rank"].to_list() == [None] * 3 + [2.0] * 3
        assert result["instrument"].to_list() == ["B", "C", "A"] * 2


def test_factor_cut_keeps_the_same_instrument_at_the_boundary(monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    cfg = synth.default_config("factor_composite")
    cfg["static"]["end_epoch"] = synth.day(410)
    cfg["entry"]["top_n_stocks"] = [2]
    bars = synth.bars(n_days=411)
    for tied in (["NSE:S2", "NSE:S1"], ["NSE:S1", "NSE:S2"]):
        scores = {"NSE:S0": 0.0, **dict.fromkeys(tied, 1.0), "NSE:S6": 2.0}
        monkeypatch.setattr(factor_composite, "compute_composite_scores", lambda *args: scores)
        assert synth.generate(cfg, bars)["instrument"].to_list() == ["NSE:S1", "NSE:S6"]


def test_growth_ties_follow_instrument_after_higher_growth():
    data = pl.DataFrame([
        (inst, year, synth.day(year * 365), income, income)
        for inst in "BAZ" for year, income in enumerate([100, 150 if inst == "Z" else 110])
    ], schema=["instrument", "fiscal_year", "period_epoch", "net_income", "revenue"], orient="row")
    for frame in (data, data.reverse()):
        ranked = trending_value.growth_rank(frame, synth.day(500), set("ABZ"), 1, {}, lag_days=120)
        assert ranked == ["Z", "A", "B"]


@pytest.fixture
def reverse_ties(monkeypatch):
    """Exercise a legal unstable sort even on small frames already ordered by instrument."""
    sort = pl.DataFrame.sort

    def sort_reversed(frame, *args, **kwargs):
        if not kwargs.get("maintain_order"):
            frame = frame.reverse()
        return sort(frame, *args, **kwargs)

    monkeypatch.setattr(pl.DataFrame, "sort", sort_reversed)


def test_low_pe_tie_at_max_stocks(reverse_ties):
    data = pl.DataFrame({
        "instrument": ["B", "Z", "A"], "pe_ratio": [5, 4, 5], "period_epoch": synth.day(0),
        "roe": 0.2, "de_ratio": 0.5, "market_cap": 2e10,
    })
    selected = low_pe.screen_at_date(data, synth.day(200), set("ABZ"), 0, 10, 0, 1, 0, 2, lag_days=120)
    assert selected == ["Z", "A"]


@pytest.mark.parametrize("strategy, entry", [
    ("momentum_dip", {"top_n": [1], "rsi_threshold": [90]}),
    ("momentum_dip_quality", {"consecutive_positive_years": [1], "roe_threshold": [0], "pe_threshold": [0]}),
    ("momentum_rebalance", {"num_positions": [1]}),
    ("momentum_top_gainers", {}),
    ("enhanced_breakout", {"consecutive_positive_years": [1]}),
])
def test_momentum_tie_at_last_slot(strategy, entry, reverse_ties):
    # S1 and S2 have the same momentum. S0 sorts first alphabetically but trails both.
    bars = synth.bars({("S0", 360): 0.85, ("S1", 370): 0.9}, n_days=380)
    twin = bars.filter(pl.col("symbol") == "S1").with_columns(
        symbol=pl.lit("S2"), instrument=pl.lit("NSE:S2"))
    bars = pl.concat([twin, bars.filter(pl.col("symbol").is_in(["S0", "S1"]))])
    cfg = {
        "static": {"strategy_type": strategy, "start_epoch": synth.day(365), "end_epoch": synth.day(379)},
        "entry": entry,
    }
    assert set(synth.generate(cfg, bars)["instrument"]) == {"NSE:S1"}


@pytest.mark.parametrize("mode", ["signal_strength", "top_performer", "rvol"])
def test_intraday_ties_follow_symbol(mode):
    entries = [
        {"symbol": "B", "signal_strength": 1, "rvol": None},
        {"symbol": "Z", "signal_strength": 2, "rvol": 3},
        {"symbol": "A", "signal_strength": 1, "rvol": 0},
    ]
    for rows in (entries, entries[::-1]):
        ranked = _rank_entries(rows, mode, {"A": 1, "B": 1, "Z": 1})
        assert [row["symbol"] for row in ranked] == ["Z", "A", "B"]
