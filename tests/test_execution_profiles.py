"""One set of execution assumptions for EOD portfolios and the daily paper ledger."""

import json
import sys
from dataclasses import FrozenInstanceError, asdict

import polars as pl
import pytest
import yaml

from engine.config_loader import ConfigError, build_config
from engine.execution import execution_profile
from engine.pipeline import run_pipeline
from engine.simulator import process
from scripts import momentum_cascade_daily as daily
from tests.synth import Provider, day
from tests.test_momentum_cascade import _frame, _short_cfg


@pytest.mark.parametrize("name", ["missing", "STRESS_V1", None, False, [], {"name": "stress_v1"}])
def test_config_refuses_unknown_profiles_before_fetch(name):
    with pytest.raises(ConfigError, match=r"static\.execution_profile"):
        build_config({"static": {"execution_profile": name}})


def test_named_assumptions_cant_be_overridden():
    with pytest.raises(ConfigError, match=r"static\.slippage_rate"):
        build_config({"static": {"execution_profile": "stress_v1", "slippage_rate": 0}})
    profile = execution_profile("stress_v1")
    with pytest.raises(FrozenInstanceError):
        profile.entry_fill_pct = 100
    assert execution_profile("stress_v1", slippage_rate=0) == profile


def test_delivery_fees_use_executed_notional_and_the_correct_side():
    profile = execution_profile("delivery_v1")
    buy = profile.fill("LSE", "BUY_SIDE", 100, 100)
    sell = profile.fill("LSE", "SELL_SIDE", 100, 100)
    # LSE stamp duty applies to the buy only. Both legs pay brokerage.
    assert asdict(buy) == pytest.approx(dict(requested_quantity=100, quantity=100, price=100.05,
                                            charges=55.03, slippage=5))
    assert asdict(sell) == pytest.approx(dict(requested_quantity=100, quantity=100, price=99.95,
                                             charges=5.00, slippage=5))


@pytest.mark.parametrize("side,price,qty", [
    ("BUY", 100, 3), ("BUY_SIDE", 0, 3), ("SELL_SIDE", -1, 3),
    ("BUY_SIDE", float("nan"), 3), ("SELL_SIDE", float("inf"), 3),
    ("BUY_SIDE", None, 2), ("SELL_SIDE", True, 2),
    ("SELL_SIDE", 100, -1), ("BUY_SIDE", 100, 1.5), ("BUY_SIDE", 100, True),
])
def test_invalid_paper_orders_raise(side, price, qty):
    with pytest.raises(ValueError):
        execution_profile("stress_v1").fill("NSE", side, price, qty)


def _simulate(*, end=2, margin=600, profile="stress_v1", prices=(100.0,), exits_first=True):
    context = {"start_epoch": day(0), "end_epoch": day(end), "start_margin": margin,
               "execution_profile": profile, "slippage_rate": 0.002}
    sim = {"max_positions": 1, "max_positions_per_instrument": 1, "exit_before_entry": exits_first,
           "order_value": {"type": "fixed", "value": 1100}}
    orders = pl.DataFrame([{"instrument": f"LSE:S{i}", "entry_epoch": day(0), "exit_epoch": day(2),
                            "entry_price": price, "exit_price": 110.0} for i, price in enumerate(prices)])
    stats = {day(i): {symbol: {"close": 105.0 if i == 0 else 110.0} for symbol in orders["instrument"]}
             for i in range(3)}
    return process(context, orders, stats, {}, sim, "1")


@pytest.mark.parametrize("end,exits_first", [(2, True), (2, False), (1, True)])
def test_partial_entry_and_whole_exit_match_paper_and_reconcile_cash(end, exits_first):
    days, ids, snapshot, _, trades = _simulate(end=end, exits_first=exits_first)
    assert len(ids) == len(trades) == 1
    trade = trades[0]
    assert trade["exit_reason"] == ("end_of_sim" if end == 1 else "natural")
    assert trade["exit_epoch"] == day(end)
    # A paper client submits one order at a time and sells only what it received.
    profile = execution_profile("stress_v1")
    entry = profile.fill("LSE", "BUY_SIDE", 100, 11)
    exit_ = profile.fill("LSE", "SELL_SIDE", 110, entry.quantity)
    assert trade["fills"] == {"entry": asdict(entry), "exit": asdict(exit_)}
    assert asdict(entry) == pytest.approx(dict(requested_quantity=11, quantity=5, price=100.15,
                                              charges=2.85, slippage=0.75))
    assert asdict(exit_) == pytest.approx(dict(requested_quantity=5, quantity=5, price=109.835,
                                              charges=0.38, slippage=0.825))
    assert trade["quantity"] == 5
    assert days[0]["invested_value"] == 525
    assert days[0]["margin_available"] == pytest.approx(96.40)
    assert snapshot["current_positions"] == {}
    assert snapshot["margin_available"] == pytest.approx(645.195)


def test_resuming_a_position_keeps_its_fill_and_refuses_a_mixed_profile():
    days, _, _, positions, trades = _simulate()
    snapshot = {"margin_available": days[0]["margin_available"], "current_position_value": 525,
                "current_positions_count": 1, "current_positions": positions[day(0)],
                "simulation_date": day(1), "max_account_value": 600}
    context = {"start_epoch": day(1), "end_epoch": day(2), "start_margin": 600}
    sim = {"max_positions": 1, "max_positions_per_instrument": 1}
    with pytest.raises(ValueError, match="execution_profile"):
        process({**context, "execution_profile": "delivery_v1"}, pl.DataFrame(), {}, snapshot, sim, "1")
    resumed = process({**context, "execution_profile": "stress_v1"}, pl.DataFrame(), {}, snapshot, sim, "1")
    assert resumed[4] == trades
    assert resumed[2]["margin_available"] == pytest.approx(645.195)


def test_zero_fill_pays_no_minimum_fee_and_leaves_the_slot_free():
    # HKSE has a minimum clearing fee on an actual execution.
    for requested in (0, 1):
        fill = execution_profile("stress_v1").fill("HKSE", "BUY_SIDE", 100, requested)
        assert (fill.quantity, fill.charges, fill.slippage) == (0, 0, 0)
    _, ids, _, _, trades = _simulate(prices=(1100.0, 100.0))
    assert len(ids) == 1
    assert trades[0]["instrument"] == "LSE:S1"
    assert trades[0]["fills"]["entry"]["quantity"] == 5


def test_all_costs_count_against_margin_even_for_a_partial_fill():
    _, ids, snapshot, _, trades = _simulate(margin=503.59)
    assert ids == trades == []
    assert snapshot["margin_available"] == 503.59
    assert len(_simulate(margin=503.60)[4]) == 1


def test_legacy_rate_and_fee_basis_survive_switching_profiles():
    profiled = _simulate(profile="delivery_v1", margin=2000)[4][0]
    legacy = _simulate(profile="", margin=2000)[4][0]
    assert profiled["fills"]["entry"]["quantity"] == legacy["quantity"] == 11
    assert "fills" not in legacy
    assert legacy["entry_charges"] == 6.05
    assert legacy["slippage"] == pytest.approx(4.62)
    assert profiled["slippage"] == pytest.approx(1.155)


def test_daily_paper_proposal_and_ledger_match_an_independent_backtest(tmp_path, monkeypatch):
    cfg = _short_cfg(0, 21, {"max_hold_days": [2]})
    cfg["static"].update(execution_profile="stress_v1", start_margin=1_500, benchmark="")
    cfg["simulation"] = {"max_positions": [1], "order_ranking_window_days": [3]}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))

    # HELD frees its slot at the next open. HIGH ranks first but can only request
    # one share, so its 50% fill rounds to zero. NEXT should get the slot.
    bars = _frame({
        "HELD": {14: {"close": 130.0}, 15: {"open": 130.0, "close": 130.0},
                 16: {"close": 130.0}, 17: {"close": 130.0}, 18: {"open": 125.123456}},
        "HIGH": {17: {"close": 1000.0}, 18: {"open": 1000.0, "close": 1000.0}},
        "NEXT": {17: {"close": 130.0}, 18: {"open": 130.0, "close": 130.0},
                 19: {"close": 130.0}, 20: {"close": 130.0}, 21: {"open": 120.0}},
    }, 22)
    sweep = run_pipeline(str(path), data_provider=Provider(bars))
    result = sweep._to_dict()
    assert result["meta"]["execution_profile"] == {
        "name": "stress_v1", "fee_schedule": "DELIVERY", "extra_fee_bps": 2,
        "spread_bps": 10, "slippage_rate": 0.001, "entry_fill_pct": 50,
    }
    assert result["meta"]["slippage_bps"] == 10
    detail, = result["detailed"]
    held, nxt = detail["trades"]
    assert (held["symbol"], nxt["symbol"]) == ("NSE:HELD", "NSE:NEXT")
    # The paper ledger needs the original execution, before reference quotes are rounded.
    assert held["exit_price"] == 125.1235
    assert held["fills"]["exit"]["price"] == pytest.approx(125.123456 * 0.9985, abs=1e-10)
    assert nxt["quantity"] == 5
    assert nxt["net_pnl"] == pytest.approx(-50 - nxt["slippage"] - nxt["charges"], abs=0.01)
    assert detail["costs"]["total_charges"] == pytest.approx(sum(
        f["charges"] for trade in (held, nxt) for f in trade["fills"].values()
    ))

    monkeypatch.setattr(daily, "REPO", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["daily", "--config", str(path)])
    monkeypatch.setattr("lib.backtest_result._append_to_catalog", lambda *a, **kw: None)

    def observe(i):
        monkeypatch.setattr(daily, "fetch", lambda *_: (bars.filter(pl.col("date_epoch") <= day(i)), None))
        monkeypatch.setattr(daily, "india_today", lambda: daily.d_(day(i)))
        daily.main()
        return json.loads((tmp_path / daily.LATEST_JSON).read_text())

    first = observe(17)
    assert first["execution_profile"] == result["meta"]["execution_profile"]
    assert first["capital"] == cfg["static"]["start_margin"]
    assert first["signals_last_bar"] == ["HIGH", "NEXT"]
    assert (first["data_last"], first["next_session"]) == ("2019-01-18", "2019-01-21")  # over a weekend
    proposal, = first["proposals"]
    assert proposal["symbol"] == "NEXT"
    assert proposal["estimated_fill"] == nxt["fills"]["entry"]
    observe(21)
    ledger = tmp_path / daily.LEDGER
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert all(r["execution_profile"] == "stress_v1" for r in rows)
    assert [r["type"] for r in rows] == ["seed", "entry", "entry", "exit", "exit"]
    for row in rows[1:]:
        trade = {"NSE:HELD": held, "NSE:NEXT": nxt}[row["symbol"]]
        assert row["fill"] == trade["fills"][row["type"]]
    before = ledger.read_bytes()
    observe(21)
    assert ledger.read_bytes() == before

    cfg["static"]["execution_profile"] = "delivery_v1"
    path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(sys, "argv", ["daily", "--config", str(path), "--capital", "3000"])
    alternate = observe(17)
    assert alternate["proposals"][0]["estimated_fill"]["quantity"] == 3
    seed, entry = [json.loads(line) for line in ledger.read_text().splitlines()[len(rows):]]
    assert seed["execution_profile"] == entry["execution_profile"] == "delivery_v1"
    assert seed["capital"] == cfg["static"]["start_margin"]
    assert entry["fill"]["quantity"] == 11
