"""sort_orders with a rank cache gives the frames it gives without one, and builds each tick rank frame once.

The tick-based rank frames (top_gainer, top_average_txn, top_dipper without dip_pct) depend on the run's tick
data, the sort type and the window only, so a sweep builds each once per run instead of once per combination.
"""

import os
import sys

import polars as pl
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import ranking  # noqa: E402
from engine.config_loader import build_config  # noqa: E402
from engine.utils import create_epoch_wise_instrument_stats  # noqa: E402
from tests import synth  # noqa: E402

SORTS = [("top_gainer", "top_gainer"), ("top_average_txn", "top_gainer"), ("top_gainer", "top_average_txn"),
         ("top_dipper", "top_gainer"), ("top_performer", "top_gainer"), ("top_performer", "top_average_txn")]


@pytest.fixture(scope="module")
def run_inputs():
    cfg = synth.default_config("eod_breakout")
    s = build_config(cfg)["static_config"]
    ticks = synth.Provider(synth.bars()).fetch_ohlcv(["NSE"], None, s["start_epoch"], s["end_epoch"], s["prefetch_days"])
    orders = synth.generate(cfg, synth.bars())
    assert orders.height > 20 and "dip_pct" not in orders.columns
    return ticks, orders, create_epoch_wise_instrument_stats(ticks)


def sim(order_sort, default_sort, window, nulls_last=True):
    return {"order_sorting_type": order_sort, "default_sorting_type": default_sort,
            "order_ranking_window_days": window, "ranking_nulls_last": nulls_last}


@pytest.mark.parametrize("order_sort,default_sort", SORTS)
def test_a_cached_sort_equals_an_uncached_one(run_inputs, order_sort, default_sort):
    ticks, orders, stats = run_inputs
    cache = {}
    for window in (10, 30, 10):
        for nulls_last in (True, False):
            for subset in (orders, orders.head(orders.height // 2), orders.tail(7)):
                cfg = sim(order_sort, default_sort, window, nulls_last)
                want = ranking.sort_orders(subset, cfg, ticks, stats)
                got = ranking.sort_orders(subset, cfg, ticks, stats, rank_cache=cache)
                assert got.equals(want, null_equal=True)


def test_dip_pct_orders_need_no_tick_frame(run_inputs):
    ticks, orders, stats = run_inputs
    with_dip = orders.with_columns((pl.col("entry_price") / 1000).alias("dip_pct"))
    cache = {}
    got = ranking.sort_orders(with_dip, sim("top_dipper", "top_gainer", 30), ticks, stats, rank_cache=cache)
    want = ranking.sort_orders(with_dip, sim("top_dipper", "top_gainer", 30), ticks, stats)
    assert got.equals(want, null_equal=True)
    assert len(cache) == 1  # the gainer frame default_sorting_type asks for; dip_pct ranks need none


def test_each_kind_and_window_is_built_once(run_inputs, monkeypatch):
    ticks, orders, stats = run_inputs
    built = []
    for name in ("gainer_ranks", "avg_txn_ranks", "dip_ranks"):
        original = getattr(ranking, name)

        def counting(df_tick_data, window, _name=name, _original=original):
            built.append((_name, window))
            return _original(df_tick_data, window)
        monkeypatch.setattr(ranking, name, counting)
    cache = {}
    for _ in range(3):
        for order_sort, default_sort in SORTS:
            for window in (10, 30):
                ranking.sort_orders(orders, sim(order_sort, default_sort, window), ticks, stats, rank_cache=cache)
    assert sorted(built) == sorted(set(built))
    assert set(built) == {(n, w) for n in ("gainer_ranks", "avg_txn_ranks", "dip_ranks") for w in (10, 30)}


def test_the_rank_key_names_what_the_frames_depend_on():
    a = ranking.rank_key(sim("top_gainer", "top_gainer", 30))
    assert a == ranking.rank_key({**sim("top_gainer", "top_gainer", 30), "max_positions": 5, "ranking_nulls_last": False})
    assert a != ranking.rank_key(sim("top_gainer", "top_gainer", 10))
    assert a != ranking.rank_key(sim("top_average_txn", "top_gainer", 30))
    assert a != ranking.rank_key(sim("top_gainer", "top_average_txn", 30))
