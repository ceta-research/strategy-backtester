"""Rolling EOD sweeps through the hosted entry point, with no network calls."""

import json

import polars as pl
import pytest

from engine.config_loader import SWEEP_SECTIONS, combinations, get_simulation_config_iterator
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.errors import DataFetchError
from engine.signals.base import empty_orders
from engine.signals.eod_breakout import EodBreakoutSignalGenerator
from lib import provenance
from tests.api_stub import parquet_bytes, stub_queries
from tests.test_benchmark import answering, calendar_frame, closes, index_frame
from tests.test_hosted import (catalog_file, last_stderr_line, no_fetch, run_main, stub_data,  # noqa: F401
                               synthetic_config)
from tests.test_pipeline import make_deterministic_data


START = 1577836800


def experiment(train=10, holdout=10, days=45, **static):
    cfg = synthetic_config(strategy_type="eod_breakout", end_epoch=START + (days - 1) * DAY, **static)
    cfg["walk_forward"] = {"train_bars": train, "holdout_bars": holdout}
    cfg["simulation"]["max_order_value"] = [{"type": "fixed", "value": v} for v in (50000, 100000)]
    return cfg


def submit(tmp_path, monkeypatch, cfg):
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 0
    return json.loads(out.read_text())


def test_hosted_folds_select_on_train_and_report_each_holdouts_net_return(
        tmp_path, monkeypatch, stub_data, catalog_file):
    # Breakout exits on the last bar with a next open. Put alternate exits on the dips at days 19 and 39.
    cfg = experiment(train=11)
    result = submit(tmp_path, monkeypatch, cfg)
    assert not catalog_file.exists()
    assert result["provenance"]["config"]["walk_forward"] == cfg["walk_forward"]
    assert result["provenance"]["config"]["simulation"]["max_order_value"] == cfg["simulation"]["max_order_value"]
    folds = result["meta"]["walk_forward"]["folds"]
    assert result["total_configs"] == len(folds) == 3
    assert [f["config_id"] for f in folds] == ["1_1_1_2", "1_1_1_1", "1_1_1_2"]
    assert [f["param_values"]["simulation"]["max_order_value"]["value"] for f in folds] == [100000, 50000, 100000]
    assert len({f["test_return"] for f in folds}) == 3
    for i, fold in enumerate(folds, 1):
        assert fold["fold"] == i
        assert fold["train_return"] * fold["test_return"] < 0
        assert fold["train_end_epoch"] < fold["test_start_epoch"]
        row = next(r for r in result["detailed"] if r["params"]["fold"] == i)
        assert row["params"]["config_id"] == fold["config_id"]
        assert row["param_values"] == fold["param_values"]
        assert set(row["param_values"]) == set(SWEEP_SECTIONS)
        assert row["equity_curve"][0]["value"] == cfg["static"]["start_margin"]
        assert row["trades"]
        assert all(fold["test_start_epoch"] <= t["entry_epoch"] <= t["exit_epoch"] <= fold["test_end_epoch"]
                   for t in row["trades"])
        pnl = sum(t["net_pnl"] for t in row["trades"])
        assert fold["test_return"] == pytest.approx(pnl / cfg["static"]["start_margin"], abs=1e-7)
        assert fold["test_return"] == row["summary"]["total_return"]


def test_only_past_bars_reach_each_sweep_and_only_its_winner_reaches_the_holdout(
        tmp_path, monkeypatch, stub_data):
    cfg = experiment(5, 3, days=19, start_epoch=START + 2 * DAY)
    # A date counts once across symbols. The provider also returns dates outside the request.
    stub_data.frame = stub_data.frame.filter(pl.col("date_epoch") != START + 6 * DAY).reverse()
    calls = []

    def observe(self, context, bars):
        epochs = sorted(set(bars["date_epoch"]))
        assert epochs[0] == context["static_config"]["start_epoch"] == context["start_epoch"]
        assert epochs[-1] == context["static_config"]["end_epoch"] == context["end_epoch"]
        calls.append(([(ep - START) // DAY for ep in epochs], combinations(context)))
        return empty_orders()

    monkeypatch.setattr(EodBreakoutSignalGenerator, "generate_orders", observe)
    folds = submit(tmp_path, monkeypatch, cfg)["meta"]["walk_forward"]["folds"]
    assert calls == [
        ([2, 3, 4, 5, 7], 2), ([8, 9, 10], 1),
        ([5, 7, 8, 9, 10], 2), ([11, 12, 13], 1),
        ([9, 10, 11, 12, 13], 2), ([14, 15, 16], 1),
    ]
    assert [f["config_id"] for f in folds] == ["1_1_1_1"] * 3
    assert [f["test_return"] for f in folds] == [0.0] * 3
    for i, fold in enumerate(folds):
        for phase, (bars, _) in zip(("train", "test"), calls[2 * i:2 * i + 2]):
            assert fold[phase + "_start_epoch"] == START + bars[0] * DAY
            assert fold[phase + "_end_epoch"] == START + bars[-1] * DAY


def test_warmup_and_a_one_bar_holdout_dont_add_scored_dates(tmp_path, monkeypatch, stub_data):
    cfg = experiment(10, 1, days=15, start_epoch=START + 4 * DAY, prefetch_days=3)
    calls = []
    real = EodBreakoutSignalGenerator.generate_orders

    def observe(self, context, bars):
        calls.append((bars["date_epoch"].min(), bars["date_epoch"].max(),
                      [s["max_order_value"]["value"] for s in get_simulation_config_iterator(context)]))
        return real(self, context, bars)

    monkeypatch.setattr(EodBreakoutSignalGenerator, "generate_orders", observe)
    fold, = submit(tmp_path, monkeypatch, cfg)["meta"]["walk_forward"]["folds"]
    assert calls == [(START + DAY, START + 13 * DAY, [50000, 100000]),
                     (START + 11 * DAY, START + 14 * DAY, [100000])]
    assert fold["train_start_epoch"] == START + 4 * DAY
    assert fold["test_start_epoch"] == fold["test_end_epoch"] == START + 14 * DAY
    assert fold["test_return"] == 0.0


def test_every_fold_is_reported_past_the_sweep_detail_limit(tmp_path, monkeypatch, stub_data):
    result = submit(tmp_path, monkeypatch, experiment(train=1, holdout=2, days=43))
    folds = result["meta"]["walk_forward"]["folds"]
    assert len(result["detailed"]) == 20
    assert len(folds) == len(result["all_configs"]) == 21
    for i, fold in enumerate(folds):
        assert fold["fold"] == i + 1
        assert fold["train_start_epoch"] == fold["train_end_epoch"] == START + 2 * i * DAY
        assert fold["test_start_epoch"] == START + (2 * i + 1) * DAY
        assert fold["test_end_epoch"] == START + (2 * i + 2) * DAY
        assert fold["param_values"]["simulation"]["max_order_value"]["value"] == 50000
        assert fold["test_return"] == 0.0


def test_the_first_holdout_close_cant_filter_out_the_last_training_bar(tmp_path, monkeypatch):
    frame = make_deterministic_data()
    # The last spike reverts only in the holdout. The earlier spike reverts in training.
    spike = pl.col("date_epoch").is_in([START + i * DAY for i in (4, 9)])
    frame = frame.with_columns(pl.when(spike).then(pl.col("close") * 3).otherwise(pl.col("close")).alias("close"))
    seen = []

    def observe(self, context, bars):
        seen.append(sorted(set(bars["date_epoch"])))
        return empty_orders()

    monkeypatch.setattr(EodBreakoutSignalGenerator, "generate_orders", observe)
    sent = stub_queries(monkeypatch, lambda sql, fmt: parquet_bytes(frame))
    fold, = submit(tmp_path, monkeypatch, experiment(days=20))["meta"]["walk_forward"]["folds"]
    assert len(sent) == 1
    assert fold["train_end_epoch"] == START + 9 * DAY
    assert seen[0] == [START + i * DAY for i in range(10) if i != 4]


def test_changing_only_future_prices_changes_the_test_return_but_keeps_the_choice(
        tmp_path, monkeypatch, stub_data):
    cfg = experiment(train=11, days=21)
    cfg["scanner"]["price_threshold"] = [1000, 50]
    cfg["entry"]["n_day_ma"] = [1, 3]
    cfg["exit"]["trailing_stop_pct"] = [10, 15]
    before, = submit(tmp_path, monkeypatch, cfg)["meta"]["walk_forward"]["folds"]
    # Remove the dip on the holdout's exit day.
    adjustment = pl.when(pl.col("date_epoch") == START + 19 * DAY).then(15).otherwise(0)
    stub_data.frame = stub_data.frame.with_columns(
        (pl.col(c) + adjustment).alias(c) for c in ("open", "high", "low", "close", "average_price"))
    after, = submit(tmp_path, monkeypatch, cfg)["meta"]["walk_forward"]["folds"]
    assert before["config_id"] == after["config_id"] == "2_2_1_2"
    assert before["param_values"] == after["param_values"]
    assert before["train_return"] == after["train_return"]
    assert before["test_return"] < 0 < after["test_return"]


@pytest.mark.parametrize("listed", [False, True])
def test_future_session_counts_cant_move_the_split(tmp_path, monkeypatch, listed):
    # The exchange grows from one stock to five. A centered median would discard the first four days.
    cfg = experiment(train=4, days=14)
    frame = make_deterministic_data()
    frame = frame.filter((pl.col("date_epoch") >= START + 4 * DAY) | (pl.col("symbol") == "SYM0"))
    counts = frame.group_by("date_epoch", maintain_order=True).len().rename({"date_epoch": "epoch", "len": "n"})
    if listed:
        cfg["scanner"]["instruments"][0][0]["symbols"] = ["SYM0"]
        frame = frame.filter(pl.col("symbol") == "SYM0")
    stub_queries(monkeypatch, lambda sql, fmt: parquet_bytes(counts if "COUNT(*)" in sql else frame))
    fold, = submit(tmp_path, monkeypatch, cfg)["meta"]["walk_forward"]["folds"]
    assert fold["train_start_epoch"] == START
    assert fold["test_start_epoch"] == START + 4 * DAY


def test_benchmark_is_fetched_once_and_based_at_each_holdout(tmp_path, monkeypatch, stub_data):
    dates = sorted(set(stub_data.frame["date_epoch"]))
    sent = stub_queries(monkeypatch, answering(calendar=calendar_frame(dates)))
    result = submit(tmp_path, monkeypatch, experiment(days=30, benchmark="NSE:SYM0", risk_free_rate=0.04))
    assert len(sent) == 2  # one session query and one split query
    folds = result["meta"]["walk_forward"]["folds"]
    assert {f["benchmark"]["risk_free_rate"] for f in folds} == {0.04}
    assert [f["benchmark"]["base_date"] for f in folds] == ["2020-01-11", "2020-01-21"]
    assert all(row["equity_curve"][0]["benchmark"] == result["meta"]["capital"] for row in result["detailed"])


def test_the_default_index_is_fetched_once_and_rebased_for_each_holdout(tmp_path, monkeypatch, stub_data):
    cfg = experiment(days=30, start_margin=250_000)
    del cfg["static"]["benchmark"]
    dates = sorted(set(stub_data.frame["date_epoch"]))
    prices = closes(dates)
    sent = stub_queries(monkeypatch, answering(index=index_frame(prices), calendar=calendar_frame(dates)))
    result = submit(tmp_path, monkeypatch, cfg)
    index_sql, = [sql for sql in sent if "fmp.index_prices_daily" in provenance.tables(sql)]
    assert "'^NSEI'" in index_sql
    assert result["provenance"]["config"]["static"]["benchmark"] == "INDEX:NSEI"
    folds = result["meta"]["walk_forward"]["folds"]
    assert {f["benchmark"]["ref"] for f in folds} == {"INDEX:NSEI"}
    assert [f["benchmark"]["base_date"] for f in folds] == ["2020-01-11", "2020-01-21"]
    by_date = dict(prices)
    assert len(result["detailed"]) == 2
    for row in result["detailed"]:
        curve = row["equity_curve"]
        base = by_date[curve[0]["epoch"]]
        assert [p["benchmark"] for p in curve] == [
            round(cfg["static"]["start_margin"] * by_date[p["epoch"]] / base, 2) for p in curve]


def test_a_failed_later_window_leaves_no_partial_result(tmp_path, monkeypatch, stub_data, capsys):
    def fail_late(self, context, bars):
        if context["start_epoch"] >= START + 20 * DAY:
            raise DataFetchError("the fundamentals query failed")
        return empty_orders()

    monkeypatch.setattr(EodBreakoutSignalGenerator, "generate_orders", fail_late)
    code, out = run_main(tmp_path, monkeypatch, experiment())
    assert code == 1 and not out.exists()
    assert last_stderr_line(capsys).startswith("DataFetchError:")
    assert provenance._current is None


def test_no_complete_fold_is_a_hosted_no_result(tmp_path, monkeypatch, stub_data, capsys):
    code, out = run_main(tmp_path, monkeypatch, experiment(days=19))
    assert code == 1 and not out.exists()
    assert "NoResultError: " in last_stderr_line(capsys)


@pytest.mark.parametrize("spec,field", [
    (None, "walk_forward"),
    ({}, "walk_forward.train_bars"),
    ({"train_bars": 3}, "walk_forward.holdout_bars"),
    ({"train_bars": 0, "holdout_bars": 2}, "walk_forward.train_bars"),
    ({"train_bars": True, "holdout_bars": 2}, "walk_forward.train_bars"),
    ({"train_bars": 4.5, "holdout_bars": 2}, "walk_forward.train_bars"),
    ({"train_bars": 4, "holdout_bars": -1}, "walk_forward.holdout_bars"),
    ({"train_bars": 4, "holdout_bars": "2"}, "walk_forward.holdout_bars"),
    ({"train_bars": 4, "holdout_bars": 2, "step": 1}, "walk_forward.step"),
])
def test_invalid_lengths_are_refused_before_any_fetch(spec, field, tmp_path, monkeypatch, capsys, no_fetch):
    cfg = {**experiment(), "walk_forward": spec}
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 2 and not out.exists()
    expected = {"walk_forward": "an object of params", "walk_forward.step": "a param this strategy reads"}
    assert last_stderr_line(capsys) == f"ConfigError: {field}: {expected.get(field, 'a positive integer')}"


@pytest.mark.parametrize("field,value", [("start_margin", 0), ("prefetch_days", -1)])
def test_bad_capital_and_warmup_are_refused_before_fetching(field, value, tmp_path, monkeypatch, capsys, no_fetch):
    cfg = experiment(**{field: value})
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 2 and not out.exists()
    assert last_stderr_line(capsys).startswith(f"ConfigError: static.{field}:")


def test_the_hosted_grid_cap_still_applies_before_fetching(tmp_path, monkeypatch, capsys, no_fetch):
    cfg = experiment()
    cfg["entry"]["n_day_high"] = list(range(1, 52))
    code, out = run_main(tmp_path, monkeypatch, cfg)
    assert code == 2 and not out.exists()
    assert "at most 100 combinations" in last_stderr_line(capsys)
