"""EOD sweeps must reuse rankings without sharing portfolios or changing the grid's order."""

import json
import os
import subprocess
import sys
from collections import Counter
from itertools import product
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from engine import hosted, pipeline, ranking, simulator
from engine.config_loader import build_config
from engine.utils import create_epoch_wise_instrument_stats
from tests import synth
from tests.test_hosted import last_stderr_line, run_main, stub_data, synthetic_config  # noqa: F401


def _run(tmp_path, cfg, bars):
    path = tmp_path / "input.json"
    path.write_text(json.dumps(cfg))
    return pipeline.run_pipeline(str(path), data_provider=synth.Provider(bars))


def _fixed_orders(monkeypatch, orders):
    generator = SimpleNamespace(generate_orders=lambda context, bars: orders)
    monkeypatch.setattr(pipeline, "get_signal_generator", lambda name: generator)


@pytest.mark.parametrize("strategy", hosted.STRATEGIES)
def test_catalog_sizing_grid_ranks_once_and_matches_individual_runs(tmp_path, monkeypatch, strategy):
    synth.serve_fundamentals(monkeypatch)
    cfg = synth.default_config(strategy)
    cfg["static"]["multiprocessing_workers"] = 2
    bars = synth.bars({("S3", 680): 0.8})
    # Hold the generator's actual orders fixed across the sweep and its ten independent references.
    orders = synth.generate(cfg, bars)
    assert orders.height
    _fixed_orders(monkeypatch, orders)
    positions = [3, 5]
    sizes = [0.4, 0.6, 0.8, 0.9, 1.0]
    cfg["simulation"].update(max_positions=positions, order_value_multiplier=sizes)
    with monkeypatch.context() as patch:
        rank = Mock(wraps=pipeline.sort_orders)
        patch.setattr(pipeline, "sort_orders", rank)
        result = _run(tmp_path, cfg, bars)
        assert rank.call_count == 1
    assert len(result.configs) == 10
    for i, (n, size) in enumerate(product(positions, sizes), 1):
        params, actual = result.configs[i - 1]
        assert params == {"config_id": f"1_1_1_{i}"}
        cfg["simulation"].update(max_positions=[n], order_value_multiplier=[size])
        single = _run(tmp_path, cfg, bars)
        (_, expected), = single.configs
        assert result.param_values[params["config_id"]] == single.param_values["1_1_1_1"]
        assert actual.to_dict()["summary"] == expected.to_dict()["summary"]
        assert actual.equity_curve == expected.equity_curve
        assert actual.trades == expected.trades


def _orders():
    # The two exits reverse the performance ranking. Each scanner owns a different instrument set.
    return pl.DataFrame([
        {"instrument": f"NSE:S{k}", "entry_epoch": synth.day(i), "exit_epoch": synth.day(i + 1),
         "entry_price": 100.0, "exit_price": 100.0 + k * (1 if exit_id == 1 else -1),
         "entry_volume": 10, "exit_volume": 10, "scanner_config_ids": "1,2" if k else "1",
         "entry_config_ids": "1_t1", "exit_config_ids": str(exit_id)}
        for exit_id, i, k in product([1, 2], [1, 4, 8], range(3))
    ])


def _small_config():
    cfg = synth.default_config("eod_breakout")
    cfg["static"].update(start_epoch=synth.day(0), end_epoch=synth.day(9), prefetch_days=0,
                         multiprocessing_workers=2, execution_profile="delivery_v1")
    cfg["simulation"].update(max_positions=[1, 2], order_value_multiplier=[0.8])
    return cfg


def test_price_ranks_are_local_to_each_universe_and_lookback(monkeypatch):
    cfg = _small_config()
    cfg["scanner"]["instruments"] = [[{"exchange": "NSE", "symbols": symbols}]
                                     for symbols in (["S0", "S1", "S2"], ["S1", "S2"], ["S2", "S1", "S0"])]
    cfg["exit"]["trailing_stop_pct"] = [5, 10]
    cfg["simulation"].update(order_ranking_window_days=[2, 5], ranking_nulls_last=[True, False],
                             order_sorting_type=["top_gainer", "top_performer", "top_average_txn", "top_dipper"])
    # Scanner 3 revisits the first universe with the symbols listed in reverse.
    bars = synth.bars(n_days=10)
    orders = _orders().with_columns(scanner_config_ids=pl.col("scanner_config_ids") + ",3")
    context = pipeline.build_context(build_config(cfg))
    calls = Counter()
    groups = []
    with monkeypatch.context() as patch:
        for name in ("_gainer_ranks", "_turnover_ranks", "_dip_ranks"):
            def counted(frame, window, fn=getattr(ranking, name)):
                calls[fn.__name__, frame["instrument"].n_unique(), window] += 1
                return fn(frame, window)
            patch.setattr(ranking, name, counted)
        groups.extend(pipeline._ranked_groups(context, bars, orders))
    assert calls == Counter(product(["_gainer_ranks", "_turnover_ranks", "_dip_ranks"], [3, 2], [2, 5]))
    assert len(groups) == 3 * 2 * 2 * 2 * 4
    for stats, ranked, configs in groups:
        assert len(configs) == 2
        scanner, _, exit_cfg, sim = configs[0][1]
        universe = pipeline.filter_instruments(bars, scanner["instruments"])
        selected = orders.filter(pl.col("scanner_config_ids").str.contains(str(scanner["id"])),
                                 pl.col("exit_config_ids") == str(exit_cfg["id"]))
        expected = ranking.sort_orders(selected, sim, universe, stats)
        assert_frame_equal(ranked, expected, check_exact=True)


def test_workers_preserve_tie_order_and_report_missing_liquidity(tmp_path, monkeypatch):
    cfg = _small_config()
    cfg["simulation"].update(order_ranking_window_days=[5, 2], order_sorting_type=["top_gainer", "top_average_txn"],
                             max_positions=[1, 1, 1], max_order_value=[{"type": "percentage_of_instrument_avg_txn",
                                                                        "value": 1.0}])
    bars = synth.bars(n_days=10).with_columns(volume=pl.lit(None, dtype=pl.Float64))
    _fixed_orders(monkeypatch, _orders())
    # The real workers import a clean simulator. No parent simulation should be needed.
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1}, raising=False)
    monkeypatch.setattr(simulator, "process", lambda *args: pytest.fail("ran the sweep in the parent"))
    sweep = _run(tmp_path, cfg, bars)
    assert [p["config_id"] for p, _ in sweep.configs] == [f"1_1_1_{i}" for i in range(1, 13)]
    assert all(r.trades and "fills" in r.trades[0] for _, r in sweep.configs)
    warnings = {w["code"]: w["count"] for w in sweep.provenance.warning_list()}
    assert warnings["liquidity_cap_skipped"] == 12 * 3
    assert sweep._to_dict()["total_configs"] == 12


def test_mapped_stats_preserve_nulls_and_forward_fills(tmp_path):
    from engine import sweep

    bars = synth.bars(n_days=5).filter(pl.col("date_epoch") != synth.day(2)).with_columns(
        pl.when(pl.col("symbol") == "S2").then(None).otherwise("close").alias("close"))
    original = create_epoch_wise_instrument_stats(bars)
    path = tmp_path / "stats"
    sweep._write_stats(original, path)
    mapped = sweep._read_stats(path)
    assert mapped == original
    assert mapped[synth.day(2)]["NSE:S2"]["close"] is None
    assert mapped[synth.day(2)]["NSE:S1"] == original[synth.day(1)]["NSE:S1"]
    assert mapped[synth.day(0)].instruments["NSE:S1"][2].readonly
    sweep._read_stats.cache_clear()


def test_worker_limits_follow_the_allocation_and_the_number_of_configs(monkeypatch):
    from engine import sweep

    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(6)), raising=False)
    monkeypatch.delenv("PIPELINE_CONFIG", raising=False)
    assert sweep._workers(8, 100) == 6
    assert sweep._workers(4, 100) == 4
    assert sweep._workers(4, 2) == 2
    monkeypatch.setenv("PIPELINE_CONFIG", "{}")
    monkeypatch.setattr(pl, "thread_pool_size", lambda: 1)
    assert sweep._workers(4, 100) == 1


def test_one_worker_and_one_config_need_no_pool_or_position_history(tmp_path, monkeypatch):
    from engine import sweep

    bars = synth.bars(n_days=10)
    _fixed_orders(monkeypatch, _orders())
    monkeypatch.setattr(sweep, "ProcessPoolExecutor", lambda **kw: pytest.fail("started a pool"))
    cfg = _small_config()
    cfg["static"]["multiprocessing_workers"] = 1
    real = simulator.process
    positions = []

    def recording(*args):
        outcome = real(*args)
        positions.append(outcome[3])
        return outcome

    monkeypatch.setattr(simulator, "process", recording)
    grid = _run(tmp_path, cfg, bars)
    cfg["static"]["multiprocessing_workers"] = 4
    cfg["simulation"]["max_positions"] = [1]
    single = _run(tmp_path, cfg, bars)
    assert grid.configs[0][1].trades == single.configs[0][1].trades
    assert positions == [{}, {}, {}]


def test_hosted_sizing_sweep_writes_ten_sorted_rows(tmp_path, monkeypatch, stub_data):
    cfg = synthetic_config(strategy_type="eod_breakout")
    cfg["simulation"].update(max_positions=[2, 4], order_value_multiplier=[0.1, 0.3, 0.5, 0.7, 0.9])
    rank = Mock(wraps=pipeline.sort_orders)
    monkeypatch.setattr(pipeline, "sort_orders", rank)
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 0 and rank.call_count == 1
    result = json.loads(out.read_text())
    rows = result["all_configs"]
    assert result["total_configs"] == len(rows) == len(result["detailed"]) == 10
    scores = [row["calmar_ratio"] for row in rows if row["calmar_ratio"] is not None]
    assert len(set(scores)) > 1 and scores == sorted(scores, reverse=True)
    for position, (row, detail) in enumerate(zip(rows, result["detailed"]), 1):
        assert detail["rank"] == position
        assert detail["params"] == row["params"] and detail["param_values"] == row["param_values"]
        assert detail["trades"]


def test_spawn_doesnt_run_the_hosted_wrapper_again(tmp_path):
    # The hosted launcher calls run.main() at module scope and rewrites sys.argv.
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text("""
import os
import sys
sys.path.insert(0, os.getcwd())
from engine import data_provider, simulator
from scripts.benchmark.child import run_hosted
from tests.test_hosted import synthetic_config
from tests.test_pipeline import FakeProvider

assert __name__ == "__main__", "worker replayed the wrapper"
data_provider.NseChartingDataProvider = FakeProvider
os.sched_getaffinity = lambda pid: {0, 1}
simulator.process = None  # Only the spawned workers have a working simulator.
cfg = synthetic_config(strategy_type="eod_breakout")
cfg["simulation"]["max_positions"] = [2, 4]
run_hosted(cfg, sys.argv[1])
""")
    run = subprocess.run([sys.executable, wrapper, tmp_path], env={**os.environ, "POLARS_MAX_THREADS": "2"},
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads((tmp_path / "result.json").read_text())["total_configs"] == 2


def test_pending_work_and_temporary_files_stay_bounded(tmp_path, monkeypatch):
    from engine import sweep

    cfg = _small_config()
    cfg["scanner"]["instruments"] = [[{"exchange": "NSE", "symbols": [f"S{i}"]}] for i in range(12)]
    _fixed_orders(monkeypatch, _orders())
    monkeypatch.setattr(sweep, "_workers", lambda *args: 2)
    write = sweep._write_stats
    retained = []

    def observe(stats, path):
        write(stats, path)
        retained.append((len(list(path.parent.glob("*.index"))), len(list(path.parent.glob("*.arrow")))))

    monkeypatch.setattr(sweep, "_write_stats", observe)
    result = _run(tmp_path, cfg, synth.bars(n_days=10))
    assert len(retained) == 12 and len(result.configs) == 24
    # Two jobs per worker, two simulations per input. The next group can be in preparation.
    assert max(n for _, n in retained) <= 2
    if os.name == "posix":
        assert max(n for n, _ in retained) <= 3
    assert result.configs[0][1].trades
    assert all(not br.trades for _, br in result.configs[4:])


def _stop_worker(*args):
    os._exit(0)


def test_hosted_worker_loss_reports_failure_and_cleans_up_inputs(tmp_path, monkeypatch, stub_data, capsys):
    from engine import sweep

    cfg = synthetic_config(strategy_type="eod_breakout")
    cfg["simulation"]["max_positions"] = [2, 4]
    monkeypatch.setattr(sweep, "_workers", lambda *args: 2)
    monkeypatch.setattr(sweep, "_worker", _stop_worker)
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr(sweep.tempfile, "tempdir", str(shared))
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 1 and not out.exists()
    assert last_stderr_line(capsys).startswith("BrokenProcessPool:")
    assert not list(shared.iterdir())
