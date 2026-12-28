"""Stored Python signals run end to end through run.main(), hosted, on fixture prices: no API, no network."""

import json
import os
import shutil
import subprocess
import sys
import types
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

import polars as pl
import pytest

from engine import benchmark, hosted, python_pipeline, python_signal
from engine.calendar import get_calendar
from engine.config_loader import ConfigError
from lib import provenance
from tests.api_stub import stub_queries
from tests.rule_bars import DAY, DELETE, edited, epoch, frame, guide_request, tripled_after, weekdays
from tests.test_hosted import last_stderr_line, run_main
from tests.test_rule_pipeline import detail, market, no_result, refused, run_rule, us_market  # noqa: F401 (two are fixtures)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = (ROOT / "templates" / "python_signal" / "signal.py").read_text()
RUNNING = f"{sys.version_info.major}.{sys.version_info.minor}"
REVISION = {"id": "7f0c2a7e-1c1d-4f53-9d8e-0a6f1f0f2b11", "source_hash": "sha256:" + "a" * 64,
            "environment_digest": "sha256:" + "b" * 64}
RECORDER = "import recorder\ndef signal(inputs):\n    recorder.seen.append(inputs)\n    return []\n"


def request(source, start, end, symbols=None, rebalance=None, dependencies=(), **static):
    universe = {"exchange": "NYSE"}
    if symbols:
        universe["symbols"] = symbols
    return {
        "static": {"strategy_type": "python_package", "start_epoch": epoch(start), "end_epoch": epoch(end), **static},
        "package": {"format": "python_package", "schema_version": 1, "entry_point": "signal", "source": source,
                    "environment": {"python": RUNNING, "dependencies": [dict(d) for d in dependencies]}},
        "universe": universe,
        "rebalance": rebalance or {"frequency": "daily", "execution": "close"},
    }


def small_market():
    """AAA and BBB from Monday 3 March 2025, and CCC, which lists a week later. Each bar is (open, close)."""
    days = weekdays("2025-03-03", 8)
    prices = {
        "AAA": [(290, 290), (300, 310), (310, 310), (310, 310), (310, 310), (310, 310), (320, 320), (320, 330)],
        "BBB": [(690, 690), (700, 710), (710, 710), (710, 710), (710, 710), (710, 710), (700, 700), (700, 690)],
        "CCC": [None] * 5 + [(50, 50), (40, 41), (41, 42)],
    }
    return frame({s: [(at, *bar) for at, bar in zip(days, bars) if bar] for s, bars in prices.items()}, exchange="US")


MONDAYS = {"frequency": "weekly", "on": "monday", "execution": "next_open"}
EXAMPLE_RUN = request(EXAMPLE, "2025-03-03", "2025-03-12", rebalance=MONDAYS, start_margin=100_000)


@pytest.fixture
def seen(monkeypatch):
    """What each call of RECORDER got, in order. The module also loads once before the first call."""
    recorder = types.SimpleNamespace(seen=[])
    monkeypatch.setitem(sys.modules, "recorder", recorder)
    return recorder.seen


# --- a run worked by hand ------------------------------------------------------------------------

def test_the_example_signal_gives_the_result_worked_by_hand(market, run_rule):  # noqa: F811
    """The example holds an equal weight of every instrument with a positive value.

    Tuesday 4 March, at the open, from 100,000: 166 AAA at 300 (49,800) and 71 BBB at 700 (49,700). Slippage is
    0.05% of 99,500 = 49.75 and US buys carry no fee, so cash is 450.25.
    Tuesday 11 March, at the open, CCC joins: 450.25 + 166 x 320 + 71 x 700 = 103,270.25, a third is 34,423.42.
    That is 107 AAA, 49 BBB and 860 CCC at 40. Selling 59 AAA (18,880) costs 9.44 slippage and 0.59 in fees,
    selling 22 BBB (15,400) costs 7.70 and 0.48, buying CCC (34,400) costs 17.20: cash is 294.84.
    Wednesday 12 March, at the close, the run ends: 107 x 330 + 49 x 690 + 860 x 42 = 105,240 is sold for 52.62
    slippage and 3.27 in fees, so the curve ends on 105,478.95 in cash.
    """
    market(small_market())
    first, second = run_rule(EXAMPLE_RUN, "one"), run_rule(EXAMPLE_RUN, "two")
    assert provenance.outputs(first) == provenance.outputs(second)
    got = detail(first)
    assert [(p["date"], p["value"]) for p in got["equity_curve"]] == [
        ("2025-03-02", 100_000), ("2025-03-03", 100_000),
        ("2025-03-04", 102_320.25), ("2025-03-05", 102_320.25), ("2025-03-06", 102_320.25), ("2025-03-07", 102_320.25),
        ("2025-03-10", 102_320.25), ("2025-03-11", 104_094.84), ("2025-03-12", 105_478.95)]
    assert sorted((t["symbol"], t["quantity"], t["entry_date"], t["entry_price"], t["exit_date"], t["exit_price"],
                   t["exit_reason"]) for t in got["trades"]) == [
        ("US:AAA", 59, "2025-03-04", 300, "2025-03-11", 320, "rebalance"),
        ("US:AAA", 107, "2025-03-04", 300, "2025-03-12", 330, "end_of_sim"),
        ("US:BBB", 22, "2025-03-04", 700, "2025-03-11", 700, "rebalance"),
        ("US:BBB", 49, "2025-03-04", 700, "2025-03-12", 690, "end_of_sim"),
        ("US:CCC", 860, "2025-03-11", 40, "2025-03-12", 42, "end_of_sim")]
    sold = next(t for t in got["trades"] if t["quantity"] == 59)
    assert sold["rule"] == {"entry": {"rebalance_date": "2025-03-03", "nodes": ["signal"]},
                            "exit": {"rebalance_date": "2025-03-10", "nodes": ["signal"]}}


def test_each_weight_buys_its_own_share_and_an_empty_list_sells_out(market, run_rule):  # noqa: F811
    market(small_market())
    source = ("from engine.signal_contract import TargetWeight\ndef signal(inputs):\n"
              "    if len(inputs.observations) > 2:\n        return []\n"
              "    return [TargetWeight('US:BBB', 0.7), TargetWeight('US:AAA', 0.2)]\n")
    got = detail(run_rule(request(source, "2025-03-03", "2025-03-12", rebalance=MONDAYS, start_margin=100_000)))
    assert sorted((t["symbol"], t["quantity"], t["entry_date"], t["exit_date"], t["exit_reason"]) for t in got["trades"]) == [
        ("US:AAA", 66, "2025-03-04", "2025-03-11", "rebalance"),  # 20,000 / 300
        ("US:BBB", 100, "2025-03-04", "2025-03-11", "rebalance")]  # 70,000 / 700
    assert {tuple(t["rule"]["exit"]["nodes"]) for t in got["trades"]} == {("signal",)}


def test_an_empty_list_is_all_cash(market, run_rule):  # noqa: F811
    market(small_market())
    got = detail(run_rule(request("def signal(inputs): return []", "2025-03-03", "2025-03-12")))
    assert got["trades"] == [] and {p["value"] for p in got["equity_curve"]} == {1_000_000}


def test_a_local_run_works_the_same(market, run_rule):  # noqa: F811
    market(small_market())
    assert provenance.outputs(run_rule(EXAMPLE_RUN, "local", is_hosted=False)) == provenance.outputs(run_rule(EXAMPLE_RUN))


# --- what the signal gets ------------------------------------------------------------------------

@pytest.mark.parametrize("execution", ["close", "next_open"])
def test_every_input_is_that_days_close_known_by_the_decision(execution, market, run_rule, seen):  # noqa: F811
    df = small_market()
    market(df)
    run_rule(request(RECORDER, "2025-03-03", "2025-03-12", rebalance={"frequency": "daily", "execution": execution}))
    cal = get_calendar("NYSE")
    closes = {(name, at): c for name, at, c in df.select("instrument", "date_epoch", "close").rows()}
    days = sorted({at for _, at in closes})
    assert len(seen) == len(days)
    for at, inputs in zip(days, seen):
        day = datetime.fromtimestamp(at, tz=timezone.utc).date()
        assert inputs.as_of_epoch == cal.session_close_epoch(day)
        assert at < inputs.as_of_epoch < at + DAY
        assert [(o.instrument, o.available_epoch, o.value) for o in inputs.observations] == [
            (name, inputs.as_of_epoch, closes[name, at]) for name in ("US:AAA", "US:BBB", "US:CCC")
            if (name, at) in closes]


def test_weekly_history_includes_intervening_closes_and_stops_at_each_decision(market, run_rule, seen):  # noqa: F811
    market(small_market().reverse())
    run_rule(request(RECORDER, "2025-03-03", "2025-03-12", rebalance=MONDAYS))
    first, second = seen
    assert [row.instrument for row in first.observations] == ["US:AAA", "US:BBB"]
    assert [row.instrument for row in second.observations] == ["US:AAA", "US:BBB", "US:CCC"]
    calendar = get_calendar("NYSE")
    times = [calendar.session_close_epoch(f"2025-03-{day:02d}") for day in (3, 4, 5, 6, 7, 10)]
    for inputs, dates, expected in [
        (first, times[:1], [[290], [690]]),
        (second, times, [[290, 310, 310, 310, 310, 310], [690, 710, 710, 710, 710, 710], [50]]),
    ]:
        for row, values in zip(inputs.observations, expected, strict=True):
            assert isinstance(row.history, tuple)
            assert [point.value for point in row.history] == values
            assert [point.available_epoch for point in row.history] == dates[-len(values):]
            assert row.history[-1].available_epoch == row.available_epoch == inputs.as_of_epoch
            assert row.history[-1].value == row.value


def test_history_rolls_over_at_64_closes_including_warmup_and_a_half_day(market, run_rule, seen):  # noqa: F811
    df = us_market().filter(pl.col("symbol") == "SPY").sort("date_epoch")
    market(df)
    run_rule(request(RECORDER, "2025-11-28", "2025-12-01", symbols=["SPY"]))
    friday, monday = seen
    values = df.filter(pl.col("date_epoch") <= epoch("2025-12-01"))["close"].to_list()
    assert [p.value for p in friday.observations[0].history] == values[-65:-1]
    assert [p.value for p in monday.observations[0].history] == values[-64:]
    assert monday.observations[0].history[-2].available_epoch == get_calendar("NYSE").session_close_epoch("2025-11-28")


def test_carry_doesnt_repeat_closes_and_reentry_skips_unusable_bars(market, run_rule, seen):  # noqa: F811
    days = weekdays("2025-03-03", 8)
    prices = [10, None, 0, -1, float("nan"), float("inf"), None, 12]
    market(frame({"AAA": [(at, 10, price) for at, price in zip(days, prices)],
                  "BBB": [(at, 20, 20) for at in days]}, exchange="US"))
    run_rule(request(RECORDER, "2025-03-03", "2025-03-12"))
    windows = [[p.value for row in inputs.observations if row.instrument == "US:AAA" for p in row.history]
               for inputs in seen]
    assert windows == [[10]] * 6 + [[], [10, 12]]


def test_momentum_signal_buys_the_larger_five_bar_return_at_the_next_open(market, run_rule):  # noqa: F811
    market(small_market())
    guide = (ROOT / "docs" / "PYTHON_SIGNALS.md").read_text()
    source = guide.split("```python\n")[1].split("```")[0]
    got = detail(run_rule(request(source, "2025-03-03", "2025-03-12", rebalance=MONDAYS)))
    # On 10 March, 310 / 290 beats 710 / 690. CCC has only one close.
    assert [(t["symbol"], t["entry_date"], t["entry_price"]) for t in got["trades"]] == [
        ("US:AAA", "2025-03-11", 320)]


@pytest.mark.parametrize("execution", ["close", "next_open"])
def test_later_prices_change_nothing_decided_before_them(execution, market, run_rule, seen):  # noqa: F811
    """Every bar after 6 March is tripled."""
    df, cut = small_market(), epoch("2025-03-06")
    source = RECORDER.replace("return []", "return [T(o.instrument, 0.5) for o in inputs.observations[:2]]")
    cfg = request("from engine.signal_contract import TargetWeight as T\n" + source, "2025-03-03", "2025-03-12",
                  rebalance={"frequency": "daily", "execution": execution})
    runs = []
    for name, data in (("calm", df), ("shocked", tripled_after(df, cut))):
        market(data)
        seen.clear()
        got = detail(run_rule(cfg, name))
        before = [(inputs, [row.history for row in inputs.observations]) for inputs in seen[:4]]
        runs.append((before, [p for p in got["equity_curve"] if p["epoch"] <= cut],
                     {(t["symbol"], t["entry_epoch"], t["entry_price"]) for t in got["trades"] if t["entry_epoch"] <= cut}))
    assert runs[0] == runs[1] and runs[0][2]


def test_a_close_that_later_proves_bad_is_still_shown_that_day(market, run_rule, seen):  # noqa: F811
    """The signal can't know yet, so it picks AAA either way. The bar is no price to buy at, so nothing is bought."""
    df = small_market()
    source = RECORDER.replace("return []", "return [T('US:AAA', 0.5)]")
    cfg = request("from engine.signal_contract import TargetWeight as T\n" + source, "2025-03-06", "2025-03-07")
    spike = (pl.col("symbol") == "AAA") & (pl.col("date_epoch") == epoch("2025-03-06"))
    market(df.with_columns(pl.when(spike).then(900.0).otherwise(pl.col("close")).alias("close")))
    trades = detail(run_rule(cfg))["trades"]
    assert [inputs.observations[0].value for inputs in seen] == [900.0, 310.0]
    assert [point.value for point in seen[1].observations[0].history[-2:]] == [900.0, 310.0]
    assert [t["entry_date"] for t in trades] == ["2025-03-07"]


def test_a_last_close_is_shown_for_five_sessions(market, run_rule, seen):  # noqa: F811
    df = us_market()
    last = epoch("2025-05-02")
    market(df.filter((pl.col("symbol") != "XLB") | (pl.col("date_epoch") <= last)))
    run_rule(request(RECORDER, "2025-05-02", "2025-05-14", symbols=["SPY", "XLB"]))
    ages = [len(inputs.observations) for inputs in seen]
    assert ages == [2] * 6 + [1] * 3  # 2 May and the five sessions after it
    old = seen[5].observations[1]
    assert old.instrument == "US:XLB"
    assert old.available_epoch == get_calendar("NYSE").session_close_epoch("2025-05-02") < seen[5].as_of_epoch


def test_the_first_decision_sees_a_close_from_before_the_range(market, run_rule, seen):  # noqa: F811
    df = us_market()
    market(df.filter((pl.col("symbol") != "XLB") | (pl.col("date_epoch") <= epoch("2025-05-02"))))
    result = run_rule(request(RECORDER, "2025-05-06", "2025-05-07", symbols=["SPY", "XLB", "ZZZ"]))
    assert [len(inputs.observations) for inputs in seen] == [2, 2]
    assert result["meta"]["python_package"]["rebalances"]["due"] == 2  # a symbol with no prices ends nothing


@pytest.mark.parametrize("close", [None, 0.0])
def test_a_bar_with_no_close_is_no_observation(close, market, run_rule, seen):  # noqa: F811
    hit = (pl.col("symbol") == "AAA") & (pl.col("date_epoch") == epoch("2025-03-03"))
    market(small_market().with_columns(
        pl.when(hit).then(pl.lit(close, pl.Float64)).otherwise(pl.col("close")).alias("close")))
    run_rule(request(RECORDER, "2025-03-03", "2025-03-04"))
    assert [o.instrument for o in seen[0].observations] == ["US:BBB"]


def test_a_half_day_is_decided_at_its_early_close(market, run_rule, seen):  # noqa: F811
    market(us_market())
    run_rule(request(RECORDER, "2025-11-26", "2025-12-01", symbols=["SPY"]))
    times = [datetime.fromtimestamp(i.as_of_epoch, tz=timezone.utc).strftime("%m-%d %H:%M") for i in seen]
    assert times == ["11-26 21:00", "11-28 18:00", "12-01 21:00"]


def test_a_session_the_calendar_doesnt_know_ends_at_the_regular_close(market, run_rule, seen):  # noqa: F811
    """NSE traded on Saturday 20 January 2024, in a year the calendar holds no special sessions for."""
    days = [epoch(d) for d in ("2024-01-18", "2024-01-19", "2024-01-20", "2024-01-23")]
    market(frame({"TCS": [(at, 100, 100) for at in days]}))
    cfg = edited(request(RECORDER, "2024-01-18", "2024-01-23"), "universe.exchange", "NSE")
    run_rule(cfg)
    assert [i.as_of_epoch for i in seen] == [at + 10 * 3600 for at in days]  # 15:30 in India is 10:00 UTC


def test_a_universe_fetches_its_symbols_or_the_whole_exchange(market, run_rule, seen):  # noqa: F811
    calls = market(us_market())
    run_rule(request(RECORDER, "2025-05-01", "2025-05-02", symbols=["XLB", "SPY"]), "listed")
    run_rule(request(RECORDER, "2025-05-01", "2025-05-02"), "whole")
    assert [(c["exchanges"], c["symbols"]) for c in calls] == [(["NYSE"], ["SPY", "XLB"]), (["NYSE"], None)]
    assert [len(i.observations) for i in seen[:2]] == [2, 2] and len(seen[2].observations) > 5


def test_state_never_survives_from_one_decision_to_the_next(market, run_rule):  # noqa: F811
    market(small_market())
    source = "calls = []\ndef signal(inputs):\n    calls.append(1)\n    assert len(calls) == 1\n    return []\n"
    run_rule(request(source, "2025-03-03", "2025-03-12"))


# --- what the result says ------------------------------------------------------------------------

def test_the_result_carries_what_the_caller_passed_and_never_the_source(market, run_rule):  # noqa: F811
    market(small_market())
    secret = EXAMPLE + "\nKEY = 'do-not-publish'\n"
    pins = [{"name": "Polars", "version": metadata.version("polars")}]
    cfg = {**request(secret, "2025-03-03", "2025-03-12", rebalance=MONDAYS, dependencies=pins), "revision": REVISION}
    result = run_rule(cfg)
    assert result["meta"]["python_package"] == {
        "entry_point": "signal", "schema_version": 1, "environment": cfg["package"]["environment"],
        "revision_id": REVISION["id"], "source_hash": REVISION["source_hash"],
        "environment_digest": REVISION["environment_digest"],
        "rebalances": {"due": 2, "made": 2, "undecided": []}}
    assert result["meta"]["strategy_name"] == "python_package" and result["meta"]["exchange"] == "NYSE"
    assert "do-not-publish" not in json.dumps(result)
    config = result["provenance"]["config"]
    assert config["universe"] == {"exchange": "NYSE"} and config["package"]["entry_point"] == "signal"


def test_a_python_signal_defaults_to_the_nyse_index(market, run_rule):  # noqa: F811
    market(us_market())
    result = run_rule(EXAMPLE_RUN)
    meta = result["meta"]["benchmark"]
    assert meta["ref"] == result["provenance"]["config"]["static"]["benchmark"] == "INDEX:GSPC"
    assert meta["reason"] is None and meta["base_date"] == "2025-02-28"  # Friday before the opening Sunday
    curve = detail(result)["equity_curve"]
    assert curve[0]["benchmark"] == EXAMPLE_RUN["static"]["start_margin"]
    assert all(p["benchmark"] > curve[0]["benchmark"] for p in curve[1:])


def test_a_run_without_a_revision_says_so(market, run_rule):  # noqa: F811
    market(small_market())
    meta = run_rule(EXAMPLE_RUN)["meta"]["python_package"]
    assert [meta[k] for k in ("revision_id", "source_hash", "environment_digest")] == [None] * 3


# --- failures ------------------------------------------------------------------------------------

def test_a_failed_import_ends_the_run_before_any_query(tmp_path, monkeypatch, capsys):
    sent = stub_queries(monkeypatch, lambda sql, fmt: b"")
    cfg = request("import math\nimport no_such_module\ndef signal(inputs): return []\n", "2025-03-03", "2025-03-12")
    line = no_result(cfg, tmp_path, monkeypatch, capsys, "SignalError")
    assert line == "SignalError: line 2: ModuleNotFoundError: No module named 'no_such_module'" and sent == []


def test_an_error_on_a_later_decision_names_the_line_and_the_date(market, tmp_path, monkeypatch, capsys):  # noqa: F811
    market(small_market())
    source = "def signal(inputs):\n    if len(inputs.observations) > 2:\n        return 1 / 0\n    return []\n"
    line = no_result(request(source, "2025-03-03", "2025-03-12"), tmp_path, monkeypatch, capsys, "SignalError")
    assert line == "SignalError: line 3: ZeroDivisionError: division by zero (deciding 2025-03-10)"


def test_a_weight_for_an_instrument_with_no_input_ends_the_run(market, tmp_path, monkeypatch, capsys):  # noqa: F811
    market(small_market())
    source = ("from engine.signal_contract import TargetWeight\n"
              "def signal(inputs):\n    return [TargetWeight('US:CCC', 0.5)]\n")
    line = no_result(request(source, "2025-03-03", "2025-03-12"), tmp_path, monkeypatch, capsys, "SignalError")
    assert line.startswith("SignalError: line 2: ") and "US:CCC" in line and "2025-03-03" in line


@pytest.mark.parametrize("where", ["module", "function"])
def test_leaving_the_process_is_no_success(where, market, tmp_path, monkeypatch, capsys):  # noqa: F811
    market(small_market())
    leave = "import sys\nsys.exit(0)\n" if where == "module" else "import sys\n"
    cfg = request(leave + "def signal(inputs): sys.exit(0)\n", "2025-03-03", "2025-03-12")
    assert "SystemExit" in no_result(cfg, tmp_path, monkeypatch, capsys, "SignalError")


def test_what_the_code_prints_never_hides_the_reason(market, tmp_path, monkeypatch, capsys):  # noqa: F811
    """The platform takes the reason from stderr, a traceback there first."""
    market(small_market())
    source = ("import sys, traceback\ndef signal(inputs):\n    try:\n        [][1]\n    except IndexError:\n"
              "        traceback.print_exc()\n    print('partial', end='', file=sys.stderr)\n    return 1 / 0\n")
    code, _ = run_main(tmp_path, monkeypatch, request(source, "2025-03-03", "2025-03-12"))
    out, err = capsys.readouterr()
    assert code == 1 and "IndexError" in out
    assert "Traceback" not in err and "partial" not in err
    assert err.strip().splitlines()[-1].startswith("SignalError: line 8: ZeroDivisionError")


def test_the_warnings_of_a_run_the_signal_ended_are_kept(market, tmp_path, monkeypatch, capsys):  # noqa: F811
    market(small_market())
    cfg = request("def signal(inputs): return 1 / 0", "2025-03-03", "2025-03-12", symbols=["AAA", "ZZZ"])
    run_main(tmp_path, monkeypatch, cfg)
    assert capsys.readouterr().err.strip().splitlines()[-2:] == [
        "RunWarnings: symbols_missing=1",
        "SignalError: line 1: ZeroDivisionError: division by zero (deciding 2025-03-03)"]


def test_no_prices_at_all_ends_the_run(market, tmp_path, monkeypatch, capsys):  # noqa: F811
    market(small_market().clear())
    assert "no price data" in no_result(EXAMPLE_RUN, tmp_path, monkeypatch, capsys)


def test_a_failed_read_of_the_sessions_keeps_its_own_error(market, tmp_path, monkeypatch, capsys):  # noqa: F811
    market(small_market())
    monkeypatch.setattr(benchmark, "_query", lambda sql, client: pl.DataFrame())
    assert "session query" in no_result(EXAMPLE_RUN, tmp_path, monkeypatch, capsys, "DataFetchError")


# --- what is refused, before anything runs -------------------------------------------------------

BAD_ENVIRONMENT = [
    ("package.environment.python", "3.7", "package.environment.python", ("3.7", RUNNING)),
    ("package.environment.python", RUNNING + ".1", "package.environment.python", ()),
    ("package.environment.python", 3.13, "package.environment.python", ()),
    ("package.environment.dependencies", [{"name": "no-such-package", "version": "1.0"}],
     "package.environment.dependencies[0]", ("no-such-package",)),
    ("package.environment.dependencies", [{"name": "polars", "version": metadata.version("polars")},
                                          {"name": "numpy", "version": "0.0.1"}],
     "package.environment.dependencies[1]", ("numpy", "0.0.1", metadata.version("numpy"))),
    ("package.environment.dependencies", [{"name": "numpy", "version": metadata.version("numpy") + ".0"}],
     "package.environment.dependencies[0]", ("numpy",)),
    ("package.environment.dependencies", [{"name": "../numpy", "version": "1.0"}],
     "package.environment.dependencies[0].name", ()),
    ("package.environment.dependencies", [{"name": "numpy", "version": ">=1"}],
     "package.environment.dependencies[0].version", ()),
    ("package.environment.dependencies", [{"name": "numpy"}], "package.environment.dependencies[0].version", ()),
    ("package.environment.dependencies", {}, "package.environment.dependencies", ()),
    ("package.environment", None, "package.environment", ()),
    ("package.environment.lock", "x", "package.environment.lock", ()),
]
BAD_REQUEST = [
    ("package.source", "def signal(inputs):\n    return [\n", "package.source", ("line 2", "SyntaxError")),
    ("package.source", "def other(inputs): return []", "package.source", ("signal",)),
    ("package.source", "", "package.source", ()),
    ("package.source", None, "package.source", ()),
    ("package.entry_point", "a b", "package.entry_point", ()),
    ("package.entry_point", None, "package.entry_point", ()),
    ("package.format", "strategy_rule", "package.format", ()),
    ("package.schema_version", 2, "package.schema_version", ()),
    ("package.schema_version", True, "package.schema_version", ()),
    ("package.extra", 1, "package.extra", ()),
    ("package", None, "package", ()),
    ("package", DELETE, "package", ()),
    ("rule", {}, "rule", ()),
    ("parameters", {}, "parameters", ()),
    ("universe", DELETE, "universe", ()),
    ("universe.exchange", "XNYS", "universe.exchange", ()),
    ("universe.symbols", [], "universe.symbols", ()),
    ("universe.symbols", ["A'B"], "universe.symbols[0]", ()),
    ("universe.filters", [], "universe.filters", ()),
    ("rebalance", DELETE, "rebalance", ()),
    ("rebalance.frequency", "hourly", "rebalance.frequency", ()),
    ("rebalance.execution", "open", "rebalance.execution", ()),
    ("rebalance.on", "sunday", "rebalance.on", ()),
    ("static.start_epoch", epoch("2026-01-01"), "static.start_epoch", ()),
    ("static.end_epoch", 1736726400000, "static.end_epoch", ()),
    ("static.start_margin", 0, "static.start_margin", ()),
    ("static.data_provider", "nse_charting", "static.data_provider", ()),
    ("static.slippage_rate", 0, "static.slippage_rate", ()),
    ("static.benchmark", "x; DROP", "static.benchmark", ()),
    ("revision.environment_digest", DELETE, "revision.environment_digest", ()),
    ("revision.environment_digest", "b" * 64, "revision.environment_digest", ()),
    ("revision.source_hash", "x", "revision.source_hash", ()),
    ("revision.id", "", "revision.id", ()),
]


@pytest.mark.parametrize("path,value,field,words", BAD_ENVIRONMENT + BAD_REQUEST)
def test_a_bad_request_is_refused_before_the_code_runs(path, value, field, words, tmp_path, monkeypatch, capsys, seen):
    sent = stub_queries(monkeypatch, lambda sql, fmt: b"")
    loud = "import recorder\nrecorder.seen.append('ran')\ndef signal(inputs): return []\n"
    good = {**request(loud, "2025-03-03", "2025-03-12", rebalance=MONDAYS), "revision": dict(REVISION)}
    cfg = edited(good, path, value)
    assert refused(cfg) == field
    code, out = run_main(tmp_path, monkeypatch, cfg)
    line = last_stderr_line(capsys)
    assert code == 2 and not out.exists() and sent == [] and seen == []
    assert line.startswith(f"ConfigError: {field}: ") and all(w in line for w in words)


def test_a_dependency_in_another_spelling_is_the_same_one():
    pins = [{"name": n, "version": metadata.version("scikit-learn")} for n in ("scikit-learn", "Scikit_Learn", "scikit.learn")]
    hosted.check(request(EXAMPLE, "2025-03-03", "2025-03-12", dependencies=pins))


def test_a_local_run_checks_the_request_too(tmp_path, monkeypatch):
    sent = stub_queries(monkeypatch, lambda sql, fmt: b"")
    with pytest.raises(ConfigError):
        run_main(tmp_path, monkeypatch, edited(EXAMPLE_RUN, "package.environment.python", "3.7"), is_hosted=False)
    assert sent == []


def test_the_guides_example_request_is_accepted():
    cfg = guide_request("PYTHON_SIGNALS.md")
    cfg["package"]["environment"]["python"] = RUNNING
    hosted.check(cfg)


@pytest.mark.parametrize("first", [True, False])
def test_two_bars_for_one_day_end_the_run(first, market, tmp_path, monkeypatch, capsys):  # noqa: F811
    """Whichever comes first, neither is picked."""
    df = small_market()
    again = df.filter((pl.col("symbol") == "AAA") & (pl.col("date_epoch") == epoch("2025-03-04"))).with_columns(close=1.0)
    market(pl.concat([again, df] if first else [df, again]))
    line = no_result(request(EXAMPLE, "2025-03-03", "2025-03-12"), tmp_path, monkeypatch, capsys, "DataFetchError")
    assert "US:AAA" in line and "2025-03-04" in line


def test_a_weight_of_zero_is_no_holding():
    """A signal can return a zero for every instrument it passes over, and a held one's prices are all loaded."""
    source = ("from engine.signal_contract import TargetWeight as T\n"
              "def signal(inputs):\n    return [T(o.instrument, 0.5 if o.value > 500 else 0) for o in inputs.observations]\n")
    days = weekdays("2025-03-03", 8)
    decided = python_pipeline._decisions(python_signal.compile_source(source, "signal"), "signal", get_calendar("NYSE"),
                                         small_market(), days, days, {"AAA", "BBB", "CCC"})
    assert [d.weights for _, d in decided] == [{"BBB": 0.5}] * 8 == [dict.fromkeys(d.nodes, 0.5) for _, d in decided]


@pytest.mark.parametrize("start", [["run.py"], ["-c", "from run import main; main()"]], ids=["script", "imported"])
def test_what_python_prints_as_it_exits_never_follows_the_reason(start, tmp_path):
    """An unawaited coroutine that the error keeps alive is reported only when the process ends."""
    config = tmp_path / "config.json"
    source = "async def helper(): pass\nleft = helper()\n1 / 0\ndef signal(inputs): return []\n"
    config.write_text(json.dumps(request(source, "2025-03-03", "2025-03-12")))
    got = subprocess.run([sys.executable, *start, "--config", str(config)], cwd=ROOT, capture_output=True, text=True,
                         env={**os.environ, "PIPELINE_CONFIG": str(config)}, timeout=120)
    assert got.returncode == 1 and "never awaited" in got.stdout
    assert got.stderr.splitlines()[-1] == "SignalError: line 3: ZeroDivisionError: division by zero"


# --- the platform's image ------------------------------------------------------------------------

def test_the_shipped_files_alone_load_the_example(tmp_path):
    """The image holds no scripts/ and no templates/."""
    shutil.copy(ROOT / "run.py", tmp_path)
    for package in ("engine", "lib"):
        shutil.copytree(ROOT / package, tmp_path / package, ignore=shutil.ignore_patterns("__pycache__"))
    check = ("import json, sys, run\nfrom engine import hosted, python_signal\ncfg = json.load(sys.stdin)\n"
             "hosted.check(cfg)\npython_signal.load(python_signal.compile_source(cfg['package']['source'], 'signal'), 'signal')\n")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    got = subprocess.run([sys.executable, "-c", check], input=json.dumps(EXAMPLE_RUN), cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=120)
    assert got.returncode == 0, got.stderr
