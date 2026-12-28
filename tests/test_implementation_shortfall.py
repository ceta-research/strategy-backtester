"""Offline execution scenarios for recorded round trips."""

import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from lib.backtest_result import BacktestResult, SweepResult


def recorded_trade(**changes):
    result = BacktestResult("example", {}, "PORTFOLIO", "NSE", 100_000)
    result.add_trade(1, 2, 100, 110, 100, symbol="NSE:A", charges=8, slippage=99,
                     fills={"entry": {"quantity": 200, "charges": 16}})
    return {**result.trades[0], **changes}


def volume(epoch, shares, symbol="NSE:A"):
    return {"symbol": symbol, "epoch": epoch, "volume": shares}


def scenario(trades, volumes=(), **settings):
    from lib.implementation_shortfall import estimate_shortfall

    assumptions = {"participation_pct": 10, "slippage_bps": 10, **settings}
    return estimate_shortfall(trades, volumes=volumes, **assumptions)


def test_changed_assumptions_reprice_the_same_round_trip_without_changing_the_run():
    trades = [recorded_trade()]
    volumes = [volume(1, 159), volume(2, 80)]
    original = deepcopy((trades, volumes))
    report = scenario(trades, volumes)
    assert report["participation_pct"] == 10
    assert report["slippage_bps"] == 10
    assert report["fee_bps"] is None
    row, = report["trades"]
    assert (row["entry_capacity"], row["exit_capacity"]) == (15, 8)
    assert row["liquidity_limited"] is True
    assert row["missing_volume"] == []
    assert report["summary"] == {
        "trade_count": 1, "liquidity_limited_trades": 1, "missing_volume_trades": 0,
        "quantity": 100, "filled_quantity": 8, "unfilled_quantity": 92,
        "turnover": 1680, "estimated_fees": 0.64, "slippage": 1.68,
        "opportunity_cost": 920, "shortfall": 922.32,
    }
    for field in ("filled_quantity", "estimated_fees", "slippage", "opportunity_cost", "shortfall"):
        assert row[field] == report["summary"][field]

    wider = scenario(trades, volumes, participation_pct=50)["summary"]
    assert wider["filled_quantity"] == 40
    assert wider["shortfall"] == 611.6
    higher = scenario(trades, volumes, slippage_bps=20)["summary"]
    assert higher["shortfall"] == 924
    assert higher["filled_quantity"] == 8
    assert higher["estimated_fees"] == 0.64
    assert (trades, volumes) == original
    assert scenario(trades, volumes) == report


def test_exact_ceiling_and_explicit_fee_rate_replace_the_recorded_costs():
    report = scenario([recorded_trade()], [volume(1, 1000), volume(2, 2000)],
                      slippage_bps=0, fee_bps=2.5)
    assert report["fee_bps"] == 2.5
    row, = report["trades"]
    assert row["liquidity_limited"] is False
    assert row["filled_quantity"] == 100
    assert row["slippage"] == row["opportunity_cost"] == 0
    assert row["shortfall"] == row["estimated_fees"] == 5.25


def test_shared_volume_is_spent_once_per_leg_in_list_order():
    trades = [recorded_trade(quantity=6), recorded_trade(quantity=8, exit_epoch=3),
              recorded_trade(quantity=5, entry_epoch=2, exit_epoch=2),
              recorded_trade(symbol="NSE:B", quantity=8)]
    volumes = [volume(1, 100), volume(2, 115), volume(3, 500),
               volume(1, 200, "NSE:B"), volume(2, 200, "NSE:B")]
    report = scenario(trades, volumes, fee_bps=0)
    # Six exits leave five shares at epoch 2, enough for two more round trips.
    assert [row["filled_quantity"] for row in report["trades"]] == [6, 4, 2, 8]
    assert [row["symbol"] for row in report["trades"]] == ["NSE:A"] * 3 + ["NSE:B"]
    summary = report["summary"]
    assert summary["liquidity_limited_trades"] == 2
    assert summary["shortfall"] == 74.2
    assert summary["filled_quantity"] + summary["unfilled_quantity"] == summary["quantity"] == 27


def test_order_value_trades_share_a_same_bar_allowance():
    trade = {"symbol": "NSE:A", "entry_epoch": 1, "exit_epoch": 1, "entry_price": 100,
             "exit_price": 110, "quantity": 0.4, "order_value": 40, "charges": 1}
    # One share of capacity covers two legs of 0.4, then two legs of 0.1.
    report = scenario([trade, trade, recorded_trade()], [volume(1, 10)])
    first, second, whole = json.loads(json.dumps(report))["trades"]
    assert [first["filled_quantity"], second["filled_quantity"], whole["filled_quantity"]] == [0.4, 0.1, 0]
    assert second["estimated_fees"] == 0.25
    assert second["opportunity_cost"] == 3


def test_unknown_volume_is_visible_even_when_the_other_leg_limits_the_trade():
    trades = [recorded_trade(), recorded_trade(symbol="NSE:B"), recorded_trade(symbol="")]
    report = scenario(trades, [volume(1, None), volume(2, 50), volume(1, 2000, "NSE:B")])
    assert report["missing_volume_policy"] == "uncapped_leg"
    first, second, third = report["trades"]
    assert first["missing_volume"] == ["entry"]
    assert first["liquidity_limited"] is True
    assert first["filled_quantity"] == 5
    assert second["missing_volume"] == ["exit"]
    assert second["exit_capacity"] is None
    assert third["missing_volume"] == ["entry", "exit"]
    assert second["liquidity_limited"] is third["liquidity_limited"] is None
    assert report["summary"]["filled_quantity"] == 205
    assert report["summary"]["missing_volume_trades"] == 3
    assert report["summary"]["liquidity_limited_trades"] == 1


@pytest.mark.parametrize("side, expected", [("LONG", -1000), ("SHORT", 1000)])
def test_zero_volume_prevents_a_fill_and_missed_losses_reduce_shortfall(side, expected):
    row, = scenario([recorded_trade(side=side, exit_price=90)], [volume(1, 0), volume(2, 1000)])["trades"]
    assert row["missing_volume"] == []
    assert row["liquidity_limited"] is True
    assert row["filled_quantity"] == row["estimated_fees"] == row["slippage"] == 0
    assert row["shortfall"] == row["opportunity_cost"] == expected


def test_fractional_percent_keeps_the_last_whole_share_on_the_boundary():
    report = scenario([recorded_trade()], [volume(1, 10000), volume(2, 10000)], participation_pct=0.29)
    assert report["summary"]["filled_quantity"] == 29


def test_a_fee_override_works_without_recorded_charges_or_market_data():
    trade = recorded_trade()
    del trade["charges"], trade["symbol"]
    report = scenario([trade], fee_bps=1)
    row, = report["trades"]
    assert row["missing_volume"] == ["entry", "exit"]
    assert row["liquidity_limited"] is None
    assert row["estimated_fees"] == 2.1
    assert row["shortfall"] == 23.1
    with pytest.raises(ValueError, match="charges"):
        scenario([trade])


def test_amounts_that_cant_be_reported_in_cents_identify_the_trade():
    with pytest.raises(ValueError, match=r"trades\[1\].*overflow"):
        scenario([recorded_trade(), recorded_trade(entry_price=1e308)])


def test_empty_list_has_no_costs():
    report = scenario([])
    assert report["trades"] == []
    assert report["summary"]["trade_count"] == 0
    assert not any(report["summary"].values())


@pytest.mark.parametrize("name, value", [
    ("participation_pct", 0), ("participation_pct", 101), ("participation_pct", True),
    ("participation_pct", float("nan")), ("slippage_bps", -1), ("slippage_bps", float("inf")),
    ("fee_bps", -1), ("fee_bps", "5"),
])
def test_invalid_assumptions_are_rejected_even_without_trades(name, value):
    with pytest.raises(ValueError, match=name):
        scenario([], **{name: value})


@pytest.mark.parametrize("name, value", [
    ("quantity", 0), ("quantity", True), ("quantity", 1.5), ("side", "BUY"),
    ("entry_price", 0), ("exit_price", -1), ("entry_price", float("nan")),
    ("charges", None), ("charges", -1), ("entry_epoch", "1"), ("exit_epoch", 0),
])
def test_invalid_trade_reports_the_field(name, value):
    with pytest.raises(ValueError, match=name):
        scenario([recorded_trade(**{name: value})])


@pytest.mark.parametrize("volumes", [
    [volume(1, 1), volume(1, 2)], [volume(1, -1)], [volume(1, False)],
    [volume(1, float("inf"))], [volume(1, "100")], [volume(1, 1, "")],
])
def test_invalid_or_duplicate_volumes_cant_change_the_ceiling(volumes):
    with pytest.raises(ValueError, match="volume"):
        scenario([recorded_trade()], volumes)


def cli(path, *args):
    return subprocess.run(
        [sys.executable, "scripts/implementation_shortfall.py", path,
         "--participation-pct", "10", "--slippage-bps", "10", *args],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
    )


def test_cli_reads_a_recorded_list_single_or_one_detailed_rank(tmp_path):
    result = BacktestResult("example", {}, "PORTFOLIO", "NSE", 100_000)
    result.add_equity_point(86_400, 100_000)
    result.add_equity_point(172_800, 100_892)
    result.add_trade(86_400, 172_800, 100, 110, 100, charges=8, slippage=100, symbol="NSE:A")
    sweep = SweepResult("example", "PORTFOLIO", "NSE", 100_000)
    sweep.add_config({"config_id": "first"}, BacktestResult("empty", {}, "PORTFOLIO", "NSE", 100_000))
    sweep.add_config({"config_id": "second"}, result)
    source, volumes = tmp_path / "source.json", tmp_path / "volumes.json"
    volumes.write_text(json.dumps([volume(86_400, 100), volume(172_800, 1000)]))
    for data, args in [(result.trades, []), (result.to_dict(), []), (sweep._to_dict(), ["--rank", "2"])]:
        original = json.dumps(data)
        source.write_text(original)
        run = cli(source, "--volumes", volumes, "--fee-bps", "5", *args)
        assert run.returncode == 0, run.stderr
        report = json.loads(run.stdout)
        assert report["summary"]["shortfall"] == 903.15
        assert report["source"] == str(source)
        if args:
            assert report["rank"] == 2
        assert source.read_text() == original


@pytest.mark.parametrize("data, message", [
    ([], "only applies to a sweep"),
    ({"type": "sweep", "detailed": [{}]}, "rank 2 out of range"),
    ({"type": "sweep", "detailed": [{}, {"trades": [], "summary": {"total_trades": 1}}]}, "compacted"),
    ({"type": "sweep", "detailed": [{}, {}]}, "trades"),
    ({"type": "sweep", "detailed": [{}, {"trades": [], "summary": None}]}, "summary"),
])
def test_cli_rejects_missing_trade_details(tmp_path, data, message):
    source = tmp_path / "source.json"
    source.write_text(json.dumps(data))
    run = cli(source, "--rank", "2")
    assert run.returncode == 2
    assert message in run.stderr
    assert "Traceback" not in run.stderr
    assert not run.stdout
