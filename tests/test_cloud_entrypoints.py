"""Cloud sweep downloads need summaries only. Backtest uploads also need ranked detail."""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import hosted
from lib import backtest_result
from lib.backtest_result import BacktestResult, SweepResult
from scripts import backtest_main, cloud_main, cloud_main_eod


@pytest.fixture(autouse=True)
def cloud_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFIG_FILE", "config.yaml")
    (tmp_path / "config.yaml").touch()
    monkeypatch.setattr(backtest_result, "CATALOG_PATH", str(tmp_path / "catalog.jsonl"))


@pytest.fixture
def sweep():
    result = SweepResult("test", "PORTFOLIO", "NSE", 1_000_000)
    for i in range(24):
        params = {"config_id": str(i)}
        run = BacktestResult("test", params, "PORTFOLIO", "NSE", 1_000_000)
        run.add_equity_point(1577836800, 1_000_000)
        run.add_equity_point(1577923200, 1_000_000 + i)
        result.add_config(params, run)
    return result


@pytest.mark.parametrize("entry, pipeline", [
    (cloud_main_eod, "run_pipeline"),
    (cloud_main, "run_intraday_pipeline"),
])
def test_remote_sweep_writes_only_summaries(entry, pipeline, sweep, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(entry, pipeline, lambda path: sweep)
    entry.main()

    saved = json.loads((tmp_path / "results.json").read_text())
    assert saved == sweep._to_dict(top_n=0)
    if entry is cloud_main_eod:
        lines = capsys.readouterr().out.splitlines()
        assert lines[-3] == "RESULTS_START"
        assert json.loads(lines[-2]) == saved["all_configs"]
        assert lines[-1] == "RESULTS_END"


def test_backtest_upload_keeps_every_detail_that_fits(sweep, tmp_path, monkeypatch):
    monkeypatch.setattr(backtest_main, "run_pipeline", lambda path: sweep)
    reference = tmp_path / "reference.json"
    sweep.save(reference, top_n=21, catalog=False)
    assert hosted.MAX_RESULT_BYTES == 500 * 1024 * 1024
    monkeypatch.setattr(hosted, "MAX_RESULT_BYTES", reference.stat().st_size)

    backtest_main.main()
    assert (tmp_path / "result.json").read_bytes() == reference.read_bytes()


def test_single_backtest_upload_is_unchanged(tmp_path, monkeypatch):
    run = BacktestResult("test", {}, "PORTFOLIO", "NSE", 1_000_000)
    monkeypatch.setattr(backtest_main, "run_pipeline", lambda path: run)
    backtest_main.main()
    assert json.loads((tmp_path / "result.json").read_text()) == run.to_dict()
