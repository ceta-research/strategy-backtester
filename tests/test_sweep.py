"""A sweep simulated on forked workers gives what the sequential loop gives, config for config.

engine/sweep.py forks workers that run simulator.process on each combination's orders as plain dicts, since
polars hangs in a forked child. These tests run the same synthetic sweep both ways and compare every config's
full result, and check what happens when a worker fails or dies.
"""

import contextlib
import json
import multiprocessing
import os
import signal
import sys
from concurrent.futures.process import BrokenProcessPool

import polars as pl
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import pipeline, simulator, sweep  # noqa: E402
from engine.config_loader import build_config, load_config, row_values  # noqa: E402
from engine.ranking import sort_orders  # noqa: E402
from engine.signals.base import get_signal_generator, sanitize_orders  # noqa: E402
from engine.utils import create_config_df_loc_lookup, create_epoch_wise_instrument_stats  # noqa: E402
from tests import synth  # noqa: E402
from tests.test_tradeable_exits import CRASHES  # noqa: E402  planted drops that make every strategy here trade

# Two values of an entry and an exit param per strategy; the simulation axes change the rank window, the sort
# type (top_performer reads the stats dict) and how many positions compete for capital.
AXES = {
    "eod_breakout": {"entry.n_day_high": [2, 3], "exit.trailing_stop_pct": [6, 10]},
    "momentum_cascade": {"entry.min_momentum_pct": [2, 3], "exit.trailing_stop_pct": [10, 15]},
    "quality_dip_tiered": {"entry.base_dip_threshold_pct": [4, 6], "exit.trailing_stop_pct": [8, 10]},
    "low_pe": {"entry.pe_max": [5.3, 12], "exit.stop_loss_pct": [0.05, 0.1]},
}
SIM_AXES = {"simulation.order_ranking_window_days": [10, 30],
            "simulation.order_sorting_type": ["top_gainer", "top_average_txn", "top_performer"],
            "simulation.max_positions": [2, 5]}


@contextlib.contextmanager
def deadline(seconds):
    """Fail instead of hanging: a forked worker that calls polars never returns."""
    def expire(*_):
        raise TimeoutError(f"no result in {seconds} s")
    old = signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def sweep_config(strategy):
    cfg = synth.default_config(strategy)
    axes = {**AXES[strategy], **SIM_AXES}
    if strategy == "low_pe":
        # top_performer raises on these bars, sequential or not: no order has a score yet, and the empty score
        # frame's float entry_epoch can't join the orders' integer one.
        axes["simulation.order_sorting_type"] = ["top_gainer", "top_average_txn", "top_dipper"]
    for dotted, values in axes.items():
        section, param = dotted.split(".")
        cfg[section][param] = list(values)
    return cfg


def run(cfg, tmp_path, workers, monkeypatch=None):
    """run_pipeline on cfg; with monkeypatch, also check that workers > 1 took the forked path and left nothing."""
    path = tmp_path / f"config_{workers}.json"
    path.write_text(json.dumps(cfg))
    forked = []
    if monkeypatch is not None:
        simulate = sweep.simulate
        monkeypatch.setattr(sweep, "simulate", lambda *a, **kw: forked.append(1) or simulate(*a, **kw))
    with deadline(240):
        result = pipeline.run_pipeline(str(path), data_provider=synth.Provider(synth.bars(CRASHES)), workers=workers)
    if monkeypatch is not None:
        assert forked == ([1] if workers > 1 else [])
        assert not sweep._shared and not multiprocessing.active_children()
    return result


def reference(cfg, tmp_path):
    """Each config's (params, param values, result) as the in-process loop before the sweep change computed it:
    configs in nested-loop order, every combination ranked from the tick data with no cache."""
    path = tmp_path / "config_ref.json"
    path.write_text(json.dumps(cfg))
    config = load_config(str(path))
    s = config["static_config"]
    context = pipeline.build_context(config)
    ticks = synth.Provider(synth.bars(CRASHES)).fetch_ohlcv(["NSE"], None, s["start_epoch"], s["end_epoch"],
                                                            s["prefetch_days"])
    orders = sanitize_orders(get_signal_generator(s["strategy_type"]).generate_orders(context, ticks),
                             max_return_mult=999.0)
    stats = create_epoch_wise_instrument_stats(ticks)
    by_scanner, by_entry, by_exit = create_config_df_loc_lookup(orders)
    out = []
    for sc in pipeline.get_scanner_config_iterator(config):
        for en in pipeline.get_entry_config_iterator(config):
            for ex in pipeline.get_exit_config_iterator(config):
                for sim in pipeline.get_simulation_config_iterator(config):
                    config_id = f"{sc['id']}_{en['id']}_{ex['id']}_{sim['id']}"
                    idx = by_scanner.get(sc["id"], set()) & by_entry.get(en["id"], set()) & by_exit.get(ex["id"], set())
                    frame = orders[sorted(idx)]
                    if len(frame) > 0:
                        frame = sort_orders(frame, sim, ticks, stats)
                    log, _, _, _, trades = simulator.process(context, frame, stats, {}, sim, config_id)
                    params = {"config_id": config_id}
                    br = pipeline._backtest_result(s["strategy_type"], params, "NSE", context, log, trades)
                    out.append((params, json.loads(json.dumps(row_values(sc, en, ex, sim), default=str)), br.to_dict()))
    return out


def rows(result):
    return [(params, result.param_values.get(params["config_id"]), br.to_dict()) for params, br in result.configs]


@pytest.mark.parametrize("strategy", sorted(AXES))
def test_parallel_equals_sequential_for_every_config(strategy, tmp_path, monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    cfg = sweep_config(strategy)
    seq, par = run(cfg, tmp_path, 1, monkeypatch), run(cfg, tmp_path, 3, monkeypatch)
    assert len(seq.configs) == 48
    assert rows(par) == rows(seq)
    trades = [len(d["trades"]) for _, _, d in rows(seq)]
    assert sum(trades) > 0
    assert len({json.dumps(d["summary"], sort_keys=True, default=str) for _, _, d in rows(seq)}) > 1


# Every rank key the dispatch in sort_orders can take, and both exit orders.
REFERENCE_SIM = {"simulation.order_sorting_type": ["top_gainer", "top_dipper", "top_performer", "top_average_txn"],
                 "simulation.default_sorting_type": ["top_gainer", "top_average_txn"],
                 "simulation.order_ranking_window_days": [10, 30],
                 "simulation.ranking_nulls_last": [True, False],
                 "simulation.exit_before_entry": [True, False]}


@pytest.mark.parametrize("strategy", ["eod_breakout", "quality_dip_tiered"])
def test_both_paths_equal_the_uncached_nested_loop(strategy, tmp_path, monkeypatch):
    cfg = synth.default_config(strategy)
    for dotted, values in {**AXES[strategy], **REFERENCE_SIM}.items():
        section, param = dotted.split(".")
        cfg[section][param] = list(values)
    want = reference(cfg, tmp_path)
    assert len(want) == 256 and sum(len(d["trades"]) for _, _, d in want) > 0
    for workers in (1, 4):
        assert rows(run(cfg, tmp_path, workers, monkeypatch)) == want


def test_one_combination_takes_the_sequential_loop(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("one combination must not fork")
    monkeypatch.setattr(sweep, "simulate", refuse)
    cfg = synth.default_config("eod_breakout")
    assert len(run(cfg, tmp_path, 4).configs) == 1


def frame_and_context():
    cfg = synth.default_config("eod_breakout")
    config = build_config(cfg)
    s = config["static_config"]
    bars = synth.Provider(synth.bars()).fetch_ohlcv(["NSE"], None, s["start_epoch"], s["end_epoch"], s["prefetch_days"])
    orders = synth.generate(cfg, synth.bars())
    from engine.utils import create_epoch_wise_instrument_stats
    sim_cfg = next(iter(pipeline.get_simulation_config_iterator(config)))
    return pipeline.build_context(config), orders, create_epoch_wise_instrument_stats(bars), sim_cfg


def test_rows_answer_what_the_simulator_reads_from_a_frame():
    context, orders, stats, sim_cfg = frame_and_context()
    assert orders.height > 0
    on_frame = simulator.process(context, orders, stats, {}, sim_cfg, "1_1_1_1")
    on_rows = simulator.process(context, sweep.Rows(orders.to_dicts()), stats, {}, sim_cfg, "1_1_1_1")
    assert on_rows == on_frame
    empty = orders.clear()
    assert simulator.process(context, sweep.Rows([]), stats, {}, sim_cfg, "x") == \
        simulator.process(context, empty, stats, {}, sim_cfg, "x")


def test_results_come_back_in_job_order_and_an_empty_job_works():
    context, orders, stats, sim_cfg = frame_and_context()
    jobs = [(orders, sim_cfg, "a"), (orders.clear(), sim_cfg, "b"), (orders.head(5), sim_cfg, "c")]
    with deadline(120):
        got = list(sweep.simulate(context, stats, iter(jobs), workers=2))
    want = []
    for frame, cfg, cid in jobs:
        out = simulator.process(context, frame, stats, {}, cfg, cid)
        want.append((out[0], out[4]))
    assert got == want


def test_a_workers_exception_reaches_the_parent():
    context, orders, stats, sim_cfg = frame_and_context()
    duplicated = pl.concat([orders.head(1), orders.head(1)])  # the simulator refuses a duplicate OrderKey
    two_per_instrument = {**sim_cfg, "max_positions_per_instrument": 2}  # else the copy is skipped, not refused
    jobs = [(orders, sim_cfg, "a"), (duplicated, two_per_instrument, "dup"), (orders, sim_cfg, "c")]
    with deadline(120), pytest.raises(ValueError, match="Duplicate OrderKey"):
        list(sweep.simulate(context, stats, iter(jobs), workers=2))
    assert not multiprocessing.active_children() and not sweep._shared


def test_a_killed_worker_breaks_the_run_instead_of_hanging(monkeypatch):
    context, orders, stats, sim_cfg = frame_and_context()
    process = simulator.process

    def dies_on_b(context, df_orders, stats, snapshot, sim_cfg, config_id):
        if config_id == "b":
            os.kill(os.getpid(), signal.SIGKILL)  # as the kernel's OOM killer would
        return process(context, df_orders, stats, snapshot, sim_cfg, config_id)
    monkeypatch.setattr(simulator, "process", dies_on_b)
    jobs = [(orders, sim_cfg, "a"), (orders, sim_cfg, "b"), (orders, sim_cfg, "c")]
    with deadline(120), pytest.raises(BrokenProcessPool):
        list(sweep.simulate(context, stats, iter(jobs), workers=2))
    assert not multiprocessing.active_children() and not sweep._shared


def test_at_most_two_jobs_per_worker_are_in_flight():
    context, orders, stats, sim_cfg = frame_and_context()
    pulled = []

    def jobs():
        for k in range(20):
            pulled.append(k)
            yield orders, sim_cfg, str(k)
    with deadline(120):
        results = sweep.simulate(context, stats, jobs(), workers=2)
        next(results)
        assert len(pulled) == 2 * 2 + 1  # the job that waited for the first result is already pulled
        assert len(list(results)) == 19
    assert not multiprocessing.active_children()


def test_the_parent_is_left_as_it_was():
    import gc
    context, orders, stats, sim_cfg = frame_and_context()
    frozen = gc.get_freeze_count()
    with deadline(120):
        list(sweep.simulate(context, stats, iter([(orders, sim_cfg, "a")]), workers=2))
    assert gc.get_freeze_count() == frozen
    assert not sweep._shared
