"""A required intraday read either succeeds (possibly empty) or stops the sweep."""

import json
import runpy
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import polars as pl
import pytest
import yaml

from engine import intraday_breakout_pipeline as breakout
from engine.errors import DataFetchError
from engine.intraday_pipeline import SQL_BUILDERS_V2, run_intraday_pipeline
from lib import backtest_result, provenance
from lib.cr_client import CetaResearch, CetaResearchError
from lib.ensemble_curve import load_equity_curve_from_result
from lib.equity_curve import Frequency
from scripts import cloud_main, cloud_main_eod
from tests.api_stub import parquet_bytes, stub_queries
from tests.test_hosted import run_main, stub_data, synthetic_config  # noqa: F401
from tests.test_intraday_simulator_v2 import signal_rows


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = tmp_path / "catalog.jsonl"
    monkeypatch.setattr(backtest_result, "CATALOG_PATH", str(path))
    return path


@pytest.fixture
def orb():
    template = Path(__file__).parents[1] / "templates/intraday/config.yaml"
    cfg = yaml.safe_load(template.read_text())
    cfg["static"].update(start_date="2024-01-01", end_date="2024-03-31")
    return cfg


def _signals():
    return signal_rows(
        ("TEST.NS", "2024-01-15", 16, [100, 101, 102], 0.05, 0.001),
        ("TEST.NS", "2024-01-16", 16, [100, 101, 102], 0.05, 0.001),
    )


def test_hold_and_payout_sweeps_reuse_signals_and_change_the_account(tmp_path, monkeypatch, orb):
    orb["exit"]["max_hold_bars"] = [1, 2]
    orb["simulation"].update(eod_buffer_bars=0, payout=[None, {"type": "fixed", "value": 500, "interval_days": 1}])
    path = tmp_path / "orb.json"
    path.write_text(json.dumps(orb))
    sent = stub_queries(monkeypatch, Mock(side_effect=[_signals(), []]))
    sweep = run_intraday_pipeline(path)
    assert len(sent) == 2  # one signal query and one enrichment query
    assert len(sweep.configs) == 4
    balances = {}
    for params, result in sweep.configs:
        limit = params["max_hold_bars"]
        assert [t["exit_price"] for t in result.trades] == [100 + limit] * 2
        balances[limit, bool(params["payout"])] = result.equity_curve[-1][1]
    for limit in (1, 2):
        assert balances[limit, False] - balances[limit, True] == pytest.approx(1000)


def test_unknown_payout_doesnt_become_a_fixed_withdrawal(tmp_path, monkeypatch, orb):
    orb["simulation"]["payout"] = [None, {"type": "percent", "value": 10}]
    path = tmp_path / "orb.json"
    path.write_text(json.dumps(orb))
    sent = stub_queries(monkeypatch, lambda *args: [])
    with pytest.raises(ValueError, match=r"payout\[1\]\.type"):
        run_intraday_pipeline(path)
    assert not sent


def test_saved_intraday_sweep_annualizes_on_trading_days(tmp_path, monkeypatch, orb):
    path = tmp_path / "orb.json"
    path.write_text(json.dumps(orb))
    stub_queries(monkeypatch, Mock(side_effect=[_signals(), []]))
    sweep = run_intraday_pipeline(path)
    output = tmp_path / "result.json"
    sweep.save(output, catalog=False)
    curve, _ = load_equity_curve_from_result(output)
    assert curve.frequency == Frequency.DAILY_TRADING


@pytest.mark.parametrize("chunk_months, reason", [(1, "2024-02-01"), (12, "RVOL+ATR")])
def test_query_failure_leaves_no_local_output(tmp_path, monkeypatch, capsys, catalog, orb, chunk_months, reason):
    orb["static"]["chunk_months"] = chunk_months
    orb["scanner"]["min_rvol"] = 2
    orb["exit"]["use_atr_stop"] = True
    sent = stub_queries(monkeypatch, Mock(side_effect=[
        _signals(), CetaResearchError("query timed out\nmore detail"),
    ]))
    code, out = run_main(tmp_path, monkeypatch, orb, is_hosted=False)
    assert code == 0 and not out.exists() and not catalog.exists()
    assert len(sent) == 2
    last = capsys.readouterr().out.splitlines()[-1]
    assert last.startswith("No result:") and reason in last and "query timed out" in last
    assert provenance._current is None


def test_signal_build_failure_discards_earlier_configs(tmp_path, monkeypatch, orb):
    orb["scanner"]["min_price"] = [100, 200]
    orb["simulation"]["max_positions"] = [1, 2]
    path = tmp_path / "orb.yaml"
    path.write_text(json.dumps(orb))
    sent = stub_queries(monkeypatch, Mock(side_effect=[_signals(), []]))
    monkeypatch.setitem(SQL_BUILDERS_V2, "orb", Mock(side_effect=["SELECT 1", KeyError("missing field")]))
    sweep = run_intraday_pipeline(path)
    assert len(sent) == 2
    assert sweep.configs == [] and sweep.no_result_kind == "DataFetchError"
    assert "signal" in sweep.no_result_reason and "missing field" in sweep.no_result_reason
    with pytest.raises(ValueError, match="missing field"):
        sweep.save(tmp_path / "partial.json", catalog=False)
    assert not (tmp_path / "partial.json").exists()


@pytest.mark.parametrize("end_date", ["2024-01-01", "2024-03-31"])
def test_empty_signal_query_saves_each_config_without_trades(tmp_path, monkeypatch, catalog, orb, end_date):
    orb["static"]["end_date"] = end_date
    orb["simulation"]["max_positions"] = [1, 2]
    sent = stub_queries(monkeypatch, lambda sql, format: [])
    code, out = run_main(tmp_path, monkeypatch, orb, is_hosted=False)
    assert code == 0 and len(sent) == 1
    result = json.loads(out.read_text())
    assert result["total_configs"] == 2
    assert [row["trades"] for row in result["detailed"]] == [[], []]


@pytest.mark.parametrize("settings, field", [
    ({"end_date": "2023-12-31"}, "start_date"),
    ({"end_date": "2024-01-01", "chunk_months": -1}, "chunk_months"),
])
def test_invalid_range_isnt_a_successful_empty_query(tmp_path, monkeypatch, orb, settings, field):
    orb["static"].update(settings)
    path = tmp_path / "orb.yaml"
    path.write_text(json.dumps(orb))
    sent = stub_queries(monkeypatch, lambda sql, format: [])
    sweep = run_intraday_pipeline(path)
    assert not sent and not sweep.configs
    assert field in sweep.no_result_reason


@pytest.mark.parametrize("runner", [cloud_main, cloud_main_eod])
def test_cloud_sweep_doesnt_save_on_query_failure(tmp_path, monkeypatch, capsys, catalog, orb, stub_data, runner):
    cfg = orb
    if runner is cloud_main_eod:
        cfg = synthetic_config(strategy_type="forced_selling_dip")
        cfg.update(entry={}, exit={})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFIG_FILE", "config.yaml")
    Path("config.yaml").write_text(json.dumps(cfg))
    stub_queries(monkeypatch, Mock(side_effect=TimeoutError("query timed out")))
    with pytest.raises(SystemExit) as exc:
        runner.main()
    assert exc.value.code == 1 and not Path("results.json").exists() and not catalog.exists()
    assert "query timed out" in capsys.readouterr().out.splitlines()[-1]


@pytest.mark.parametrize("failure, reason", [
    (CetaResearchError("minute timeout"), "minute timeout"),
    (parquet_bytes(pl.DataFrame({"symbol": ["TEST.NS"]})), "trade_date"),
], ids=["timeout", "missing-column"])
def test_breakout_empty_minute_batch_and_failure(tmp_path, monkeypatch, capsys, catalog, failure, reason):
    cfg = tmp_path / "breakout.yaml"
    cfg.write_text(json.dumps({
        "static": {"start_date": "2024-01-15", "end_date": "2024-01-16"},
        "daily_signal": {"internal_regime_sma_period": 2},
    }))
    daily = parquet_bytes(pl.DataFrame([
        {"instrument": "NSE:TEST", "date_epoch": int(datetime(2024, 1, day, tzinfo=timezone.utc).timestamp()),
         "open": 99, "high": 105, "close": close, "turnover": 1e9}
        for day, close in [(12, 100), (15, 103)]
    ]))
    sent = stub_queries(monkeypatch, Mock(side_effect=[
        daily, parquet_bytes(pl.DataFrame(schema={"symbol": pl.String})),
        daily, failure,
    ]))
    sweep = breakout.run_intraday_breakout_pipeline(cfg)
    assert len(sweep.configs) == 1 and not sweep.configs[0][1].trades
    assert sweep.no_result_reason is None

    out = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", [breakout.__file__, str(cfg), "--output", str(out)])
    runpy.run_path(breakout.__file__, run_name="__main__")
    assert len(sent) == 4 and "stock_prices_minute" in sent[-1]
    assert not out.exists() and not catalog.exists()
    last = capsys.readouterr().out.splitlines()[-1]
    assert last.startswith("No result:") and "2024-01-15" in last and reason in last


def test_single_day_minute_query_failure_isnt_an_empty_day(monkeypatch):
    stub_queries(monkeypatch, Mock(side_effect=TimeoutError("timeout")))
    with pytest.raises(DataFetchError, match="minute.*2024-01-15.*timeout"):
        breakout.fetch_minute_bars(CetaResearch(), ["TEST.NS"], "2024-01-15")
