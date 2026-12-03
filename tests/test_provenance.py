"""A result's provenance block (lib/provenance.py) and each sweep row's parameter values."""

import datetime
import io
import json
import os
import subprocess
import sys

import polars as pl
import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import pipeline  # noqa: E402
from engine.config_loader import SWEEP_SECTIONS, load_config, sections  # noqa: E402
from engine.intraday_pipeline import EXCHANGE_SQL_DEFAULTS  # noqa: E402
from engine.intraday_sql_builder import build_orb_signal_sql  # noqa: E402
from lib import provenance  # noqa: E402
from lib.backtest_result import BacktestResult, SweepResult  # noqa: E402
from lib.cr_client import CetaResearch  # noqa: E402
from scripts.decode_config_id import decode  # noqa: E402
from tests.test_pipeline import MINIMAL_CONFIG, FakeProvider  # noqa: E402

SHA = "0123456789abcdef0123456789abcdef01234567"
DIGEST = "sha256:" + "ab" * 32
JAN1, FEB1 = 1577836800, 1580515200  # 2020-01-01, 2020-02-01 UTC


def parquet(df):
    buf = io.BytesIO()
    df.write_parquet(buf)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def no_current_run():
    """Each test starts and ends with no run recording fetches."""
    provenance._current = None
    yield
    provenance._current = None


# --- engine commit -------------------------------------------------------------------------------

def git(root, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "run.py").write_text("print(1)\n")
    git(tmp_path, "add", "run.py")
    git(tmp_path, "commit", "-q", "-m", "one")
    return tmp_path


def test_the_image_stamp_names_the_engine(tmp_path):
    (tmp_path / "ENGINE_SHA").write_text(SHA + "\n")
    assert provenance.engine(str(tmp_path)) == {"commit": SHA, "source": "ENGINE_SHA", "dirty": None}


def test_a_checkout_takes_its_head_over_a_stale_stamp(checkout):
    (checkout / "ENGINE_SHA").write_text(SHA)
    assert provenance.engine(str(checkout))["source"] == "git"


def test_a_stamp_that_isnt_a_sha_is_not_read(tmp_path):
    (tmp_path / "ENGINE_SHA").write_text("main\n")
    assert provenance.engine(str(tmp_path)) == {"commit": None, "source": None, "dirty": None}


def test_a_checkout_names_its_head_and_whether_it_has_changes(checkout):
    head = git(checkout, "rev-parse", "HEAD")
    assert provenance.engine(str(checkout)) == {"commit": head, "source": "git", "dirty": False}
    (checkout / "run.py").write_text("print(2)\n")
    assert provenance.engine(str(checkout)) == {"commit": head, "source": "git", "dirty": True}


def test_an_untracked_file_doesnt_make_a_checkout_dirty(checkout):
    (checkout / "result.json").write_text("{}")
    assert provenance.engine(str(checkout))["dirty"] is False


def test_an_engine_inside_another_repo_takes_no_commit_from_it(checkout):
    inner = checkout / "vendored"
    inner.mkdir()
    assert provenance.engine(str(inner)) == {"commit": None, "source": None, "dirty": None}


def test_no_git_binary_gives_no_commit(checkout, monkeypatch):
    monkeypatch.setenv("PATH", str(checkout / "no-such-dir"))
    assert provenance.engine(str(checkout)) == {"commit": None, "source": None, "dirty": None}


# --- image digest --------------------------------------------------------------------------------

@pytest.mark.parametrize("environ,want", [
    ({"BACKTESTER_IMAGE": "registry.example/backtester@" + DIGEST}, DIGEST),
    ({"BACKTESTER_IMAGE": "backtester:v1"}, None),
    ({"BACKTESTER_IMAGE": "backtester@sha256:abc"}, None),
    ({}, None),
])
def test_the_image_digest_comes_from_the_ref_the_backend_ran(environ, want):
    assert provenance.image_digest(environ) == want


# --- one fetch -----------------------------------------------------------------------------------

def test_parquet_rows_and_date_range():
    data = parquet(pl.DataFrame({"symbol": ["A", "B", "A"], "date_epoch": [FEB1, JAN1, FEB1]}))
    rec = provenance.fetch_record("SELECT * FROM nse.nse_charting_day", data, 1000, "t1", {})
    assert (rec["rows"], rec["first_date"], rec["last_date"]) == (3, "2020-01-01", "2020-02-01")


def test_a_list_result_with_date_epoch_in_fmp_spelling():
    data = [{"symbol": "A", "dateEpoch": JAN1}, {"symbol": "A", "dateEpoch": FEB1}]
    rec = provenance.fetch_record("SELECT * FROM fmp.financial_ratios", data, 1000, "t1", {})
    assert (rec["rows"], rec["first_date"], rec["last_date"]) == (2, "2020-01-01", "2020-02-01")


def test_a_fundamentals_period_column():
    data = parquet(pl.DataFrame({"symbol": ["A", "A"], "period_epoch": [FEB1, JAN1]}))
    rec = provenance.fetch_record("SELECT * FROM fmp.key_metrics k JOIN fmp.financial_ratios f", data, 1000, "t1", {})
    assert (rec["first_date"], rec["last_date"]) == ("2020-01-01", "2020-02-01")


def test_a_date_string_column():
    data = [{"date": "2024-01-02 09:15:00"}, {"date": "2023-12-29"}]
    rec = provenance.fetch_record("SELECT * FROM fmp.stock_eod", data, 1000, "t1", {})
    assert (rec["first_date"], rec["last_date"]) == ("2023-12-29", "2024-01-02")


def test_a_date_typed_trade_date_column():
    data = parquet(pl.DataFrame({"trade_date": [datetime.date(2024, 1, 3), datetime.date(2024, 1, 2)]}))
    rec = provenance.fetch_record("SELECT * FROM fmp.stock_prices_minute", data, 1000, "t1", {})
    assert (rec["first_date"], rec["last_date"]) == ("2024-01-02", "2024-01-03")


def test_no_date_column_gives_no_dates():
    rec = provenance.fetch_record("SELECT symbol, sector FROM fmp.profile", [{"symbol": "A"}], 1000, "t1", {})
    assert (rec["rows"], rec["first_date"], rec["last_date"]) == (1, None, None)


@pytest.mark.parametrize("data", [None, [], b"", ""])
def test_an_empty_result_has_no_rows(data):
    rec = provenance.fetch_record("SELECT * FROM fmp.profile", data, 1000, "t1", {})
    assert (rec["rows"], rec["first_date"], rec["last_date"]) == (0, None, None)


def test_unreadable_bytes_give_no_counts():
    rec = provenance.fetch_record("SELECT * FROM fmp.profile", b"not parquet", 1000, "t1", {})
    assert (rec["rows"], rec["first_date"], rec["last_date"], rec["truncated"]) == (None, None, None, None)


def test_a_record_holds_the_task_and_nothing_of_the_sql_text():
    rec = provenance.fetch_record("SELECT * FROM fmp.profile WHERE symbol = 'A'", [], 1000, "t1", {})
    assert rec == {"tables": ["fmp.profile"], "rows": 0, "first_date": None, "last_date": None,
                   "truncated": None, "task_id": "t1"}


@pytest.mark.parametrize("sql,want", [
    ("SELECT * FROM fmp.stock_eod WHERE x = 1", ["fmp.stock_eod"]),
    ("SELECT * FROM fmp.stock_eod e JOIN fmp.profile p ON e.symbol = p.symbol", ["fmp.stock_eod", "fmp.profile"]),
    ("WITH t AS (SELECT * FROM nse.nse_charting_day) SELECT * FROM t", ["nse.nse_charting_day"]),
    ("SELECT * FROM (SELECT * FROM fmp.stock_eod) s LEFT JOIN fmp.profile p USING (symbol)",
     ["fmp.stock_eod", "fmp.profile"]),
    ("SELECT * FROM fmp.stock_eod UNION ALL SELECT * FROM FMP.Stock_EOD", ["fmp.stock_eod"]),
    ("SELECT EXTRACT(YEAR FROM e.date) FROM fmp.stock_eod e", ["fmp.stock_eod"]),
    ("SELECT 1 -- FROM fmp.secret_table\nFROM fmp.stock_eod", ["fmp.stock_eod"]),
    ("SELECT * FROM profile", []),
])
def test_the_tables_a_query_reads(sql, want):
    assert provenance.tables(sql) == want


def test_the_intraday_builders_sql_names_its_two_tables():
    sql = build_orb_signal_sql({"start_date": "2024-01-01", "end_date": "2024-02-01", "min_volume": 1000,
                                "min_price": 50, "min_range_pct": 0.01, "or_window": 15, "max_entry_bar": 60,
                                **EXCHANGE_SQL_DEFAULTS["NSE"]})
    assert sorted(provenance.tables(sql)) == ["fmp.stock_eod", "fmp.stock_prices_minute"]


@pytest.mark.parametrize("rows,task,want", [
    (1000, {}, True),
    (1500, {}, None),
    (999, {"rowLimitApplied": True}, True),
    (999, {"rowLimitApplied": False}, False),
    (1000, {"rowLimitApplied": False}, True),
    (999, {"rowCount": 5000}, True),
    (999, {"rowCount": 999}, None),
    (999, {}, None),
    (999, None, None),
])
def test_truncated_says_only_what_is_known(rows, task, want):
    rec = provenance.fetch_record("SELECT * FROM fmp.profile", [{}] * rows, 1000, "t1", task)
    assert rec["truncated"] is want


def test_no_limit_is_never_reached():
    assert provenance.truncated(10, None, {}) is None


# --- recording -----------------------------------------------------------------------------------

def test_no_run_records_nothing_and_reads_nothing(monkeypatch):
    read = []
    monkeypatch.setattr(provenance, "fetch_record", lambda *a: read.append(a))
    provenance.record_fetch("SELECT * FROM fmp.profile", [{}], 10, "t1", {})
    assert read == []


def test_a_run_records_until_it_finishes():
    run = provenance.Run({"static": {}}, "P")
    provenance.record_fetch("SELECT * FROM fmp.profile", [{}], 10, "t1", {})
    run.finish()
    provenance.record_fetch("SELECT * FROM fmp.stock_eod", [{}], 10, "t2", {})
    assert [f["task_id"] for f in run.fetches] == ["t1"]


def test_a_new_run_takes_over_from_the_last():
    first = provenance.Run({}, "P")
    second = provenance.Run({}, "P")
    provenance.record_fetch("SELECT * FROM fmp.profile", [], 10, "t1", {})
    first.finish()
    provenance.record_fetch("SELECT * FROM fmp.profile", [], 10, "t2", {})
    assert first.fetches == [] and [f["task_id"] for f in second.fetches] == ["t1", "t2"]


def stub_client(monkeypatch, data):
    client = CetaResearch(api_key="test-only")
    monkeypatch.setattr(client, "_submit", lambda *a, **k: "task-7")
    monkeypatch.setattr(client, "_poll", lambda *a, **k: {"status": "completed", "artifactId": "x"})
    monkeypatch.setattr(client, "_download", lambda *a, **k: data)
    return client


class Panic(BaseException):
    """Stands in for polars' PanicException, which isn't an Exception."""


def test_a_failing_record_never_fails_the_query(monkeypatch):
    def panics(*a):
        raise Panic("boom")
    monkeypatch.setattr(provenance, "fetch_record", panics)
    run = provenance.Run({}, "P")
    assert stub_client(monkeypatch, [{"a": 1}]).query("SELECT * FROM fmp.profile") == [{"a": 1}]
    assert run.fetches == []


def test_a_panic_reading_the_data_still_records_the_fetch(monkeypatch):
    def panics(data):
        raise Panic("boom")
    monkeypatch.setattr(provenance, "counts", panics)
    rec = provenance.fetch_record("SELECT * FROM fmp.profile", b"x", 10, "t1", {"rowLimitApplied": True})
    assert (rec["rows"], rec["truncated"], rec["tables"]) == (None, True, ["fmp.profile"])


def test_a_query_records_its_fetch_into_the_current_run(monkeypatch):
    data = parquet(pl.DataFrame({"date_epoch": [JAN1, FEB1]}))
    client = stub_client(monkeypatch, data)
    run = provenance.Run({}, "P")
    assert client.query("SELECT * FROM nse.nse_charting_day", limit=5, format="parquet") is data
    assert run.fetches == [{"tables": ["nse.nse_charting_day"], "rows": 2, "first_date": "2020-01-01",
                            "last_date": "2020-02-01", "truncated": None, "task_id": "task-7"}]


# --- the block -----------------------------------------------------------------------------------

def test_the_block_holds_every_field_the_issue_names(tmp_path):
    (tmp_path / "ENGINE_SHA").write_text(SHA)
    config = {"static": {"start_epoch": JAN1}, "entry": {"n": [1]}}
    run = provenance.Run(config, "CRDataProvider", root=str(tmp_path),
                         environ={"BACKTESTER_IMAGE": "registry.example/backtester@" + DIGEST})
    provenance.record_fetch("SELECT * FROM fmp.stock_eod", [{"date_epoch": FEB1}] * 3, 3, "t1", {})
    run.finish()
    block = json.loads(json.dumps(run.to_dict(), allow_nan=False))
    assert set(block) == {"engine", "image_digest", "provider", "config", "fetches", "started_at", "seconds",
                          "peak_rss_mb", "peak_child_rss_mb"}
    assert block["engine"]["commit"] == SHA and block["image_digest"] == DIGEST
    assert block["provider"] == "CRDataProvider" and block["config"] == config
    assert block["fetches"] == [{"tables": ["fmp.stock_eod"], "rows": 3, "first_date": "2020-02-01",
                                 "last_date": "2020-02-01", "truncated": True, "task_id": "t1"}]
    assert datetime.datetime.strptime(block["started_at"], "%Y-%m-%dT%H:%M:%SZ")
    assert block["seconds"] >= 0
    if sys.platform != "win32":
        assert block["peak_rss_mb"] > 10 and block["peak_child_rss_mb"] >= 0


def test_the_config_is_a_json_copy_taken_at_the_start():
    config = {"static": {"start_date": datetime.date(2024, 1, 2)}, "entry": {"n": [1]}}
    run = provenance.Run(config, None)
    config["entry"]["n"].append(2)
    assert run.to_dict()["config"] == {"static": {"start_date": "2024-01-02"}, "entry": {"n": [1]}}


def test_finishing_twice_keeps_the_first_end():
    run = provenance.Run({}, None)
    run.finish()
    first = run.to_dict()["seconds"]
    run.finish()
    assert run.to_dict()["seconds"] == first


# --- a pipeline's result -------------------------------------------------------------------------

def strip_new_keys(result):
    out = {k: v for k, v in result.items() if k != "provenance"}
    for key in ("all_configs", "detailed"):
        out[key] = [{k: v for k, v in row.items() if k != "param_values"} for row in result[key]]
    return out


@pytest.fixture(scope="module")
def swept(tmp_path_factory):
    """A 2 x 2 entry-by-exit sweep on the synthetic data, saved and read back."""
    cfg = yaml.safe_load(MINIMAL_CONFIG)
    cfg["static"]["strategy_type"] = "eod_technical"
    cfg["entry"]["n_day_high"] = [2, 3]
    cfg["exit"]["trailing_stop_pct"] = [10, 15]
    folder = tmp_path_factory.mktemp("swept")
    path = folder / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    sweep = pipeline.run_pipeline(str(path), data_provider=FakeProvider())
    assert provenance._current is None
    sweep.save(str(folder / "result.json"), catalog=False)
    return path, sweep, json.loads((folder / "result.json").read_text())


def test_a_sweep_result_carries_the_block(swept):
    path, _, result = swept
    block = result["provenance"]
    assert block["provider"] == "FakeProvider"
    assert block["config"] == json.loads(json.dumps(sections(load_config(str(path)))))
    assert block["fetches"] == [] and block["seconds"] >= 0


def test_every_row_lists_the_values_its_config_id_stands_for(swept):
    path, _, result = swept
    rows = result["all_configs"] + result["detailed"]
    assert len(result["all_configs"]) == 4 and len(result["detailed"]) == 4
    for row in rows:
        config_id = row["params"]["config_id"]
        assert row["params"] == {"config_id": config_id}
        decoded = decode(str(path), config_id)
        assert row["param_values"] == json.loads(json.dumps({s: decoded[s] for s in SWEEP_SECTIONS}))
    assert {row["param_values"]["entry"]["n_day_high"] for row in rows} == {2, 3}


def test_the_new_keys_are_the_only_change(swept):
    _, sweep, result = swept
    sweep.provenance, values = None, sweep.param_values
    sweep.param_values = {}
    try:
        before = json.loads(json.dumps(sweep._to_dict()))
    finally:
        sweep.param_values = values
    assert strip_new_keys(result) == before
    assert "provenance" not in before and all("param_values" not in r for r in before["all_configs"])


def test_row_values_are_copied_as_json_writes_them():
    sweep = SweepResult("test", "NIFTYBEES", "NSE", 1_000_000)
    result = BacktestResult("test", {"config_id": "1_1_1_1"}, "NIFTYBEES", "NSE", 1_000_000)
    result.add_equity_point(JAN1, 1_000_000)
    values = {"entry": {"since": datetime.date(2024, 1, 2), "n": [1]}}
    sweep.add_config({"config_id": "1_1_1_1"}, result, values)
    values["entry"]["n"].append(2)
    assert sweep._to_dict()["all_configs"][0]["param_values"] == {"entry": {"since": "2024-01-02", "n": [1]}}


def test_a_sweep_built_by_hand_writes_neither_key():
    sweep = SweepResult("test", "NIFTYBEES", "NSE", 1_000_000)
    result = BacktestResult("test", {"tsl": 5}, "NIFTYBEES", "NSE", 1_000_000)
    result.add_equity_point(JAN1, 1_000_000)
    result.add_equity_point(FEB1, 1_010_000)
    sweep.add_config({"tsl": 5}, result)
    out = sweep._to_dict()
    assert "provenance" not in out
    assert list(out["all_configs"][0])[0] == "params" and "param_values" not in out["all_configs"][0]
    assert "param_values" not in out["detailed"][0]
