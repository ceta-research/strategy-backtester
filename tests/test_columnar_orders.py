"""Sweep storage must stay bounded without changing which trades reach the simulator."""

import math
from concurrent.futures import ThreadPoolExecutor, wait

import polars as pl
from polars.testing import assert_frame_equal
import pytest

from engine import order_generator, scanner, simulator, utils
from engine.signals import base
from tests import synth
from tests.synth import day


@pytest.mark.parametrize("strategy", [
    "eod_breakout", "momentum_cascade", "quality_dip_tiered",
    "low_pe", "factor_composite", "trending_value",
])
def test_catalog_orders_match_across_batch_boundaries(strategy, monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    cfg = synth.default_config(strategy)
    bars = synth.bars({("S3", 680): 0.8})
    expected = synth.generate(cfg, bars)
    assert expected.height > 1

    batch_size = min(17, expected.height // 2)
    monkeypatch.setattr(base.OrderBuffer, "BATCH_SIZE", batch_size)
    flush = base.OrderBuffer._flush
    batches = []

    def observe(buffer):
        if buffer._columns:
            batches.append(len(buffer._columns["instrument"]))
        flush(buffer)

    monkeypatch.setattr(base.OrderBuffer, "_flush", observe)
    actual = synth.generate(cfg, bars)
    assert len(batches) >= 2 and max(batches) == batch_size
    assert sum(batches) == expected.height
    assert_frame_equal(actual, expected, check_exact=True)


def test_batches_release_rows_and_preserve_late_non_null_values(monkeypatch):
    monkeypatch.setattr(base.OrderBuffer, "BATCH_SIZE", 2)
    orders = base.OrderBuffer()
    for i, volume in enumerate([None, None, 2.5, None, 0.0]):
        orders.append({"instrument": "A", "entry_epoch": day(i), "exit_volume": volume})
        if i % 2:
            assert not orders._columns
    result = orders.finish()
    assert result["exit_volume"].to_list() == [None, None, 2.5, None, 0.0]
    assert result["entry_epoch"].to_list() == [day(i) for i in range(5)]
    assert result.n_chunks() == 3


def test_exit_columns_preserve_null_nan_and_duplicate_epoch_lookup():
    bars = pl.DataFrame({
        "instrument": ["A"] * 4, "date_epoch": [day(4), day(1), day(1), day(3)],
        "open": [None, 1.0, 1.0, float("nan")], "close": [4.0, 1.0, 1.0, 3.0],
    })
    values = base.instrument_bars(bars)["A"]
    assert isinstance(values["closes"], memoryview)
    assert list(values["closes"]) == [1, 1, 3, 4]
    assert math.isnan(values["opens"][2]) and values["opens"][3] is None
    assert base.epoch_index(values["epochs"], day(1)) == 0
    with pytest.raises(ValueError):
        base.epoch_index(values["epochs"], day(2))


def test_scanner_combines_duplicate_and_overlapping_passes_without_boxing_uids(monkeypatch):
    df = pl.DataFrame({"uid": ["a", "b", "c", "a"]})
    passed = {2: pl.Series(["a", "a"]), 10: {"a", "b"}, 1: {"b"}}
    original = pl.Series.to_list

    def checked(series):
        assert series.name != "uid"
        return original(series)

    monkeypatch.setattr(pl.Series, "to_list", checked)
    assert list(scanner.create_scanner_signals(df, passed)["scanner_config_ids"]) == ["10,2", "1,10", None, "10,2"]


def test_shared_config_masks_select_in_frame_order_without_losing_tiers():
    orders = pl.DataFrame({
        "scanner_config_ids": ["1,2", "2", "2", "12"],
        "entry_config_ids": ["10,1_t2", "1_t1", "1_t2", "1"],
        "exit_config_ids": ["1,11", "11", "1", "1"],
    })
    scan, entry, exit_ = utils.config_masks(orders)
    assert all(mask.dtype == pl.Boolean for masks in (scan, entry, exit_) for mask in masks.values())
    assert orders.filter(scan[2], entry[1], exit_[1])["entry_config_ids"].to_list() == ["10,1_t2", "1_t2"]
    assert orders.filter(scan[2], entry.get(3, False), exit_[1]).is_empty()


def test_technical_worker_shares_signals_and_separates_same_day_fills():
    bars = pl.DataFrame({
        "date_epoch": [day(i) for i in range(3)], "close": [100.0, 90.0, 80.0],
        "next_epoch": [day(1), day(2), None], "next_open": [100.0, 88.0, None],
        "next_volume": [5.0, 7.0, None],
    })
    util = order_generator.OrderGenerationUtil(bars)
    signal = pl.DataFrame({
        "instrument": ["A"], "can_enter": [True], "scanner_config_ids": ["1,2"],
        "next_epoch": [day(0)], "next_open": [101.0], "next_volume": [5.0],
    })
    for config_id in [1, 2]:
        util.update_config_order_map(signal, config_id)
    entries = util._entries()
    assert entries["entry_config_ids"].to_list() == ["1,2"]
    context = {"total_exit_configs": 3,
               "exit_config_input": {"trailing_stop_pct": [5, 6, 15], "min_hold_time_days": [0]}}
    _, orders, dropped = order_generator.generate_exit_attributes_for_instrument("A", entries, bars, context)
    assert dropped == 0
    assert orders.select("exit_epoch", "exit_price", "exit_volume", "exit_config_ids",
                         "exit_at_close", "exit_reason").rows() == [
        (day(2), 88.0, 7.0, "1,2", False, "trailing_stop"),
        (day(2), 80.0, None, "3", True, "end_of_data"),
    ]
    assert orders["entry_config_ids"].to_list() == ["1,2", "1,2"]


def test_technical_pool_limits_pending_instruments_and_sorts_worker_frames(monkeypatch):
    # Use completed and pending futures without starting child processes in this unit test.
    pending = []

    def collect(futures, return_when):
        pending.append(len(futures))
        return wait(futures, return_when=return_when)

    monkeypatch.setattr(order_generator, "wait", collect)
    monkeypatch.setattr(order_generator, "ProcessPoolExecutor",
                        lambda max_workers, **kwargs: ThreadPoolExecutor(max_workers))
    bars = base.add_next_day_values(synth.bars(n_days=4)).reverse().with_columns(
        pl.lit("1").alias("scanner_config_ids"), (pl.col("date_epoch") == day(0)).alias("can_enter"),
    )
    util = order_generator.OrderGenerationUtil(bars)
    util.update_config_order_map(bars, 1)
    util.generate_exit_attributes({
        "multiprocessing_workers": 1, "total_exit_configs": 1,
        "exit_config_input": {"trailing_stop_pct": [15], "min_hold_time_days": [0]},
    })
    assert pending and max(pending) == 2
    assert all(isinstance(frame, pl.DataFrame) for frame in util.order_config_mapping.values())
    assert util.generate_order_df().select("instrument", "entry_epoch", "exit_epoch").rows() == [
        (f"NSE:{symbol}", day(1), day(2)) for symbol in synth.SYMBOLS
    ]


def test_stats_share_columns_and_fill_observed_rows_including_nulls():
    df = pl.DataFrame({
        "instrument": ["A", "A", "B", "A", "A"],
        "date_epoch": [day(4), day(0), day(2), day(2), day(2)],
        "close": [0.0, 10.0, 5.0, 15.0, None],
        "volume": [4.0, 1.0, None, 2.0, 3.0], "average_price": [10.0] * 5,
    })
    stats = utils.create_epoch_wise_instrument_stats(df)
    assert stats[day(1)].instruments is stats[day(3)].instruments
    assert stats[day(1)] == {"A": {"close": 10.0, "avg_txn": 10.0}}
    assert stats[day(2)]["B"] == {"close": 5.0, "avg_txn": None}
    assert stats[day(3)] == {"A": {"close": None, "avg_txn": 20.0}}
    assert stats[day(4)] == {"A": {"close": 0.0, "avg_txn": 25.0}}
    assert stats[day(3)].get("B") is None
    assert utils.create_epoch_wise_instrument_stats(df.clear()) == {}


def test_stats_roll_over_observations_before_filling_calendar_gaps():
    bars = pl.DataFrame({
        "instrument": ["A"] * 31, "date_epoch": [day(i * 2) for i in range(31)],
        "close": list(range(31)), "volume": list(range(1, 32)), "average_price": [2.0] * 31,
    })
    stats = utils.create_epoch_wise_instrument_stats(bars)
    assert stats[day(59)]["A"] == {"close": 29, "avg_txn": 31.0}
    assert stats[day(60)]["A"] == {"close": 30, "avg_txn": 33.0}
    assert day(61) not in stats
    # The 30 extra calendar days only need indices into the original value columns.
    dates, rows, closes, turnover = stats[day(0)].instruments["A"]
    assert len(dates) == len(rows) == 61
    assert len(closes) == len(turnover) == 31


def test_only_real_sessions_seed_calendar_fills():
    class Calendar:
        def trading_day_epochs(self, start, end, clock_shift):
            assert clock_shift == -100
            return [day(i) for i in (1, 2, 4, 5)]

    df = pl.DataFrame({
        "instrument": ["A"] * 4, "date_epoch": [day(i) for i in (0, 2, 3, 5)],
        "close": [1, 2, 3, 4], "volume": [1] * 4, "average_price": [2] * 4,
    })
    stats = utils.create_epoch_wise_instrument_stats(df, calendar=Calendar(), clock_shift=-100)
    assert not isinstance(stats[day(2)], dict)
    assert day(1) not in stats
    assert stats[day(3)]["A"]["close"] == 3
    assert stats[day(4)]["A"]["close"] == 2


def test_simulation_reads_entries_one_session_at_a_time_in_rank_order(monkeypatch):
    orders = pl.DataFrame({
        "instrument": ["NSE:C", "NSE:B", "NSE:A"],
        "entry_epoch": [day(2), day(0), day(0)], "exit_epoch": [day(3), day(1), day(1)],
        "entry_price": [100.0] * 3, "exit_price": [110.0] * 3,
    })
    context = {"start_epoch": day(0), "end_epoch": day(3), "start_margin": 100000}
    config = {"max_positions": 1, "max_positions_per_instrument": 1, "order_value": {"type": "fixed", "value": 5000}}
    original = pl.DataFrame.iter_rows

    def checked(frame, *args, **kwargs):
        if "instrument" in frame.columns:
            assert frame["entry_epoch"].n_unique() == 1
        return original(frame, *args, **kwargs)

    def reject_all_orders(frame):
        pytest.fail("the simulator materialized every order as a dictionary")

    monkeypatch.setattr(pl.DataFrame, "to_dicts", reject_all_orders)
    monkeypatch.setattr(pl.DataFrame, "iter_rows", checked)
    _, _, _, _, trades = simulator.process(context, orders, {}, {}, config, "test")
    assert [trade["instrument"] for trade in trades] == ["NSE:B", "NSE:C"]


def test_technical_scanner_batches_share_the_full_date_grid(monkeypatch):
    context = {
        "scanner_config_input": {
            "instruments": [[{"exchange": "NSE", "symbols": []}]],
            "price_threshold": [50, 130],
            "avg_day_transaction_threshold": [{"period": 2, "threshold": 100}],
            "n_day_gain_threshold": [{"n": 3, "threshold": -999}],
        },
        "static_config": {"start_epoch": day(0)},
    }
    bars = synth.bars(n_days=10).filter(
        ~((pl.col("symbol").is_in(["S2", "S3"])) & (pl.col("date_epoch") < day(4))),
        ~((pl.col("symbol") == "S5") & (pl.col("date_epoch") == day(7))),
    ).reverse()
    expected = scanner.process(context, bars)
    monkeypatch.setattr(scanner, "_SCAN_BATCH_SIZE", 2)
    original = scanner._scan_batch
    sizes = []

    def observe(ctx, grid):
        sizes.append(grid.height)
        return original(ctx, grid)

    monkeypatch.setattr(scanner, "_scan_batch", observe)
    actual = scanner.process(context, bars)
    assert sizes == [20, 20, 20, 10]
    assert_frame_equal(actual, expected, check_exact=True)
