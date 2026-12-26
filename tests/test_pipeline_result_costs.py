"""The pipeline's result carries the simulator's costs, and no benchmark it doesn't have.

Runs run_pipeline end to end on the synthetic data of tests/test_pipeline.py, with the end date moved
before the data ends so the run has natural exits and positions the simulator closes at the end.
"""

import json
import os
import sys
from types import SimpleNamespace

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import pipeline, simulator  # noqa: E402
from engine.config_loader import ConfigError  # noqa: E402
from lib import backtest_result  # noqa: E402
from tests.test_pipeline import MINIMAL_CONFIG, FakeProvider  # noqa: E402

DAY = 86400


def config_file(folder, **static):
    cfg = yaml.safe_load(MINIMAL_CONFIG)
    cfg["static"].update(strategy_type="eod_technical", end_epoch=cfg["static"]["start_epoch"] + 50 * DAY, **static)
    path = folder / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return str(path), cfg["static"]["start_margin"]


def run_with(folder, **static):
    """One pipeline run: its sweep and result, with the simulator's own trade log, final cash and rate."""
    path, start = config_file(folder, **static)
    sim = SimpleNamespace()
    process = simulator.process

    def recording(context, df_orders, stats, snapshot, sim_cfg, config_id):
        out = process(context, df_orders, stats, snapshot, sim_cfg, config_id)
        sim.trade_log, sim.cash, sim.rate = out[4], out[2]["margin_available"], context["slippage_rate"]
        return out

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(simulator, "process", recording)
        sweep = pipeline.run_pipeline(path, data_provider=FakeProvider())
    assert len(sweep.configs) == 1
    result = sweep.configs[0][1].to_dict()
    return SimpleNamespace(sweep=sweep, result=result, trades=result["trades"], sim=sim, start=start)


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    return run_with(tmp_path_factory.mktemp("costs"))


def test_the_run_has_natural_exits_and_end_of_run_closes(run):
    reasons = [t["exit_reason"] for t in run.trades]
    assert "end_of_sim" in reasons
    assert any(r != "end_of_sim" for r in reasons)


def test_each_trade_carries_the_simulators_slippage(run):
    assert len(run.trades) == len(run.sim.trade_log)
    for t, logged in zip(run.trades, run.sim.trade_log):
        assert logged["slippage"] > 0
        assert t["slippage"] == pytest.approx(logged["slippage"], abs=0.005)
        assert t["net_pnl"] == pytest.approx(t["gross_pnl"] - t["charges"] - t["slippage"], abs=0.02)


def test_the_cost_totals_add_up_the_trades(run):
    costs = run.result["costs"]
    assert costs["total_slippage"] > 0
    assert costs["total_slippage"] == pytest.approx(sum(t["slippage"] for t in run.trades),
                                                    abs=0.005 * len(run.trades))
    assert costs["total_cost"] == pytest.approx(costs["total_charges"] + costs["total_slippage"], abs=0.01)


def test_trade_pnl_adds_up_to_the_simulators_cash(run):
    net = sum(t["net_pnl"] for t in run.trades)
    assert net == pytest.approx(run.sim.cash - run.start, abs=0.005 * len(run.trades) + 0.01)


def test_the_final_value_is_the_start_plus_every_trades_pnl(run):
    """The end-of-run close's sell charges and slippage are in the curve's last point, as in its trades."""
    end_sell_costs = sum(t["sell_charges"] + t["quantity"] * t["exit_price"] * run.sim.rate
                         for t in run.sim.trade_log if t["exit_reason"] == "end_of_sim")
    assert end_sell_costs > 1
    final_value = run.result["summary"]["final_value"]
    assert final_value == run.result["equity_curve"][-1]["value"] == round(run.sim.cash, 2)
    net = sum(t["net_pnl"] for t in run.trades)
    assert net == pytest.approx(final_value - run.start, abs=0.005 * len(run.trades) + 0.01)


def test_no_benchmark_is_written_without_a_benchmark_series(run, tmp_path):
    assert run.result["benchmark"] is None and run.result["comparison"] is None
    out = tmp_path / "result.json"
    run.sweep.save(str(out), catalog=False)
    for detail in json.loads(out.read_text())["detailed"]:
        assert detail["benchmark"] is None and detail["comparison"] is None


# --- the slippage a result reports ---------------------------------------------------------------

def reported(run):
    """slippage_bps as the sweep's meta and the result's strategy block write it."""
    return [json.dumps(block["slippage_bps"]) for block in (run.sweep._to_dict()["meta"], run.result["strategy"])]


def test_an_overridden_rate_is_reported_everywhere_and_is_what_the_simulator_charged(tmp_path, monkeypatch):
    catalog, out = tmp_path / "catalog.jsonl", tmp_path / "result.json"
    monkeypatch.setattr(backtest_result, "CATALOG_PATH", str(catalog))
    run = run_with(tmp_path, slippage_rate=0.001)
    run.sweep.save(str(out))
    line, = catalog.read_text().splitlines()
    bps = json.loads(out.read_text())["meta"]["slippage_bps"]
    assert bps == run.result["strategy"]["slippage_bps"] == json.loads(line)["slippage_bps"] == 10
    assert run.sim.trade_log
    for t in run.sim.trade_log:
        assert t["slippage"] == pytest.approx(t["quantity"] * (t["entry_price"] + t["exit_price"]) * bps / 10_000)


@pytest.mark.parametrize("static,text", [
    ({}, "5"), ({"slippage_rate": 0.0005}, "5"),
    ({"execution_profile": "delivery_v1"}, "5.0"), ({"execution_profile": "stress_v1"}, "10.0")])
def test_runs_that_reported_the_right_rate_keep_their_bytes(static, text, tmp_path):
    run = run_with(tmp_path, **static)
    assert reported(run) == [text, text]
    for block in (run.sweep.meta, run.result["strategy"]):
        assert block.get("execution_profile", {}).get("name") == static.get("execution_profile")


@pytest.mark.parametrize("rate,bps", [(0, 0), (0.0003, 3), (0.000125, 1.25), (-0.0001, -1)])
def test_the_reported_rate_is_the_configs_without_float_noise(rate, bps, tmp_path):
    run = run_with(tmp_path, slippage_rate=rate)
    assert run.sweep.meta["slippage_bps"] == run.result["strategy"]["slippage_bps"] == bps


class NoFetch:
    def fetch_ohlcv(self, **_):
        raise AssertionError("the run fetched prices")


@pytest.mark.parametrize("text", ["5e-05", "null", "true", ".nan", ".inf", "[0.001]", "5", "-1", "1.0e+308"])
def test_a_rate_that_is_no_fraction_is_refused_before_the_fetch(text, tmp_path):
    path, _ = config_file(tmp_path, slippage_rate=yaml.safe_load(text))
    with pytest.raises(ConfigError, match=r"^static\.slippage_rate: "):
        pipeline.run_pipeline(path, data_provider=NoFetch())
