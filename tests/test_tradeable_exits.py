"""Tradeable exits: a close-triggered exit fills at the next open, and exits settle before entries.

exit.exit_fill (next_open, the default, or close) chooses the fill on the generators that used to fill at
the trigger close. simulation.exit_before_entry, unless a config sets it, follows the fill: exits first when
every exit row fills at the next open.
"""
import os
import sys

import polars as pl
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.config_loader import ConfigError, build_config  # noqa: E402
from engine.signals.base import (  # noqa: E402
    _STRATEGY_REGISTRY,
    fill_at,
    fill_at_with_close_flag,
    hold_to_rebalance,
    walk_forward_exit,
)
from engine.simulator import process as sim_process  # noqa: E402
from tests import synth  # noqa: E402

CLOSE_FILL = ["low_pe", "trending_value", "factor_composite", "quality_dip_tiered", "enhanced_breakout",
              "momentum_cascade"]
NEXT_OPEN_ALREADY = ["eod_breakout", "eod_technical", "momentum_top_gainers", "momentum_dip_quality",
                     "overnight_hold"]


def loaded(strategy, **sections):
    cfg = build_config({"static": {"strategy_type": strategy}, **sections})
    return cfg["exit_config_input"], cfg["simulation_config_input"]


# --- the switch ----------------------------------------------------------------------------------

@pytest.mark.parametrize("strategy", CLOSE_FILL)
def test_close_fill_generators_default_to_next_open_and_exits_first(strategy):
    exit_cfg, sim = loaded(strategy)
    assert exit_cfg["exit_fill"] == ["next_open"]
    assert sim["exit_before_entry"] == [True]


@pytest.mark.parametrize("strategy", NEXT_OPEN_ALREADY)
def test_next_open_generators_default_to_exits_first(strategy):
    exit_cfg, sim = loaded(strategy)
    assert "exit_fill" not in exit_cfg
    assert sim["exit_before_entry"] == [True]


def test_every_eod_generator_declares_its_fill_timing():
    for strategy, generator in _STRATEGY_REGISTRY.items():
        exit_cfg, sim = loaded(strategy)
        assert "exit_fill" in exit_cfg or hasattr(generator, "exit_rows_at_open"), strategy
        assert sim["exit_before_entry"] == [strategy not in {"gap_fill", "momentum_rebalance"}], strategy


@pytest.mark.parametrize("strategy", CLOSE_FILL)
def test_a_close_fill_turns_entries_first_back_on(strategy):
    assert loaded(strategy, exit={"exit_fill": ["close"]})[1]["exit_before_entry"] == [False]


@pytest.mark.parametrize("strategy", ["low_pe", "eod_breakout", "connors_rsi"])
@pytest.mark.parametrize("explicit", [[True], [False], [True, False]])
def test_an_explicit_exit_order_is_kept(strategy, explicit):
    assert loaded(strategy, simulation={"exit_before_entry": explicit})[1]["exit_before_entry"] == explicit


def test_sweeping_both_fills_needs_an_explicit_exit_order():
    with pytest.raises(ConfigError) as e:
        loaded("momentum_cascade", exit={"exit_fill": ["close", "next_open"]})
    assert e.value.field == "simulation.exit_before_entry"
    _, sim = loaded("momentum_cascade", exit={"exit_fill": ["close", "next_open"]},
                    simulation={"exit_before_entry": [False]})
    assert sim["exit_before_entry"] == [False]


def test_an_intraday_stop_sells_mid_session_so_entries_stay_first():
    assert loaded("momentum_cascade", exit={"stop_mode": ["gtt"]})[1]["exit_before_entry"] == [False]
    with pytest.raises(ConfigError) as e:
        loaded("momentum_cascade", exit={"stop_mode": ["close", "gtt"]})
    assert e.value.field == "simulation.exit_before_entry"


@pytest.mark.parametrize("fill", ["market", "", "open"])
def test_an_unknown_fill_is_refused(fill):
    with pytest.raises(ConfigError) as e:
        loaded("low_pe", exit={"exit_fill": ["next_open", fill]})
    assert e.value.field == "exit.exit_fill[1]"


# --- fill_at -------------------------------------------------------------------------------------

EPOCHS, CLOSES, OPENS = [10, 20, 30], [100.0, 90.0, 95.0], [99.0, 91.0, 92.0]


def test_fill_at_takes_the_next_bars_open():
    assert fill_at(EPOCHS, CLOSES, OPENS, 1) == (30, 92.0)


def test_fill_at_keeps_the_close_without_opens_or_a_next_bar():
    assert fill_at(EPOCHS, CLOSES, None, 1) == (20, 90.0)
    assert fill_at(EPOCHS, CLOSES, OPENS, 2) == (30, 95.0)


@pytest.mark.parametrize("next_open", [None, 0.0, -1.0, float("nan"), float("inf")])
def test_fill_at_keeps_the_close_when_the_next_open_is_missing(next_open):
    assert fill_at(EPOCHS, CLOSES, [99.0, 91.0, next_open], 1) == (20, 90.0)
    assert fill_at_with_close_flag(EPOCHS, CLOSES, [99.0, 91.0, next_open], 1) == (20, 90.0, True)


def test_fill_at_with_close_flag_distinguishes_open_and_close_fills():
    assert fill_at_with_close_flag(EPOCHS, CLOSES, OPENS, 1) == (30, 92.0, False)
    assert fill_at_with_close_flag(EPOCHS, CLOSES, None, 1) == (20, 90.0, True)
    assert fill_at_with_close_flag(EPOCHS, CLOSES, OPENS, 2) == (30, 95.0, True)
    assert fill_at_with_close_flag(EPOCHS, CLOSES, OPENS, 1, keep_close_on=20) == (20, 90.0, True)
    assert fill_at_with_close_flag(EPOCHS, CLOSES, OPENS, 1, keep_close_on=30) == (30, 92.0, False)


def test_hold_to_rebalance_and_walk_forward_exit_return_at_close():
    assert hold_to_rebalance(DAYS, PATH, OPEN_PATH, 1, 5, 100.0, 0.1, return_at_close=True) == (4, 86.0, False)
    assert hold_to_rebalance(DAYS, PATH, None, 1, 5, 100.0, 0.1, return_at_close=True) == (3, 85.0, True)
    assert hold_to_rebalance(DAYS, PATH, OPEN_PATH, 1, 3, 100.0, 0.1, return_at_close=True) == (3, 85.0, True)
    assert hold_to_rebalance(DAYS, PATH, OPEN_PATH, 1, 5, 100.0, 0.3, return_at_close=True) == (5, 90.0, True)
    assert hold_to_rebalance([1, 2], [None, None], None, 0, 5, 100.0, 0.1, return_at_close=True) == (None, None, False)

    # walk_forward_exit with valid next_open vs missing next_open fallback vs end-of-data close
    assert walk_forward_exit(
        DAYS, PATH, 0, 1, 100.0, 100.0, 0.10, 0,
        require_peak_recovery=False, opens=OPEN_PATH, return_at_close=True,
    ) == (4, 86.0, False)
    bad_opens = [100.0, 96.0, 94.0, None, 89.0, 90.0]
    assert walk_forward_exit(
        DAYS, PATH, 0, 1, 100.0, 100.0, 0.10, 0,
        require_peak_recovery=False, opens=bad_opens, return_at_close=True,
    ) == (3, 85.0, True)
    assert walk_forward_exit(
        DAYS, [100.0, 101.0, 102.0, 103.0, 104.0, 105.0], 0, 1, 100.0, 100.0, 0.10, 0,
        require_peak_recovery=False, opens=OPEN_PATH, return_at_close=True,
    ) == (6, 105.0, True)


def test_fill_at_keeps_the_close_on_the_orders_planned_exit_day():
    assert fill_at(EPOCHS, CLOSES, OPENS, 1, keep_close_on=20) == (20, 90.0)
    assert fill_at(EPOCHS, CLOSES, OPENS, 1, keep_close_on=30) == (30, 92.0)


# --- hold_to_rebalance (low_pe and factor_composite) ---------------------------------------------

DAYS = [1, 2, 3, 4, 5, 6]
PATH = [100.0, 95.0, 85.0, 88.0, 90.0, 91.0]  # a 10% stop fires at day 3's close
OPEN_PATH = [100.0, 96.0, 94.0, 86.0, 89.0, 90.0]


def test_a_stop_before_the_rebalance_fills_at_the_next_open():
    assert hold_to_rebalance(DAYS, PATH, OPEN_PATH, 1, 5, 100.0, 0.1) == (4, 86.0)
    assert hold_to_rebalance(DAYS, PATH, None, 1, 5, 100.0, 0.1) == (3, 85.0)


def test_a_stop_on_the_rebalance_day_keeps_its_close():
    assert hold_to_rebalance(DAYS, PATH, OPEN_PATH, 1, 3, 100.0, 0.1) == (3, 85.0)


def test_without_a_stop_the_position_exits_at_the_rebalance_close():
    assert hold_to_rebalance(DAYS, PATH, OPEN_PATH, 1, 5, 100.0, 0.3) == (5, 90.0)


def test_a_zero_stop_never_fires():
    assert hold_to_rebalance(DAYS, PATH, OPEN_PATH, 1, 5, 100.0, 0) == (5, 90.0)


def test_a_rebalance_day_with_no_bar_exits_at_the_last_close_before_it():
    assert hold_to_rebalance([1, 2, 3, 7], [100.0, 99.0, 98.0, 97.0], None, 1, 5, 100.0, 0.1) == (3, 98.0)


def test_the_walk_starts_where_the_caller_says():
    path = [85.0, 95.0, 96.0, 97.0]
    assert hold_to_rebalance([1, 2, 3, 4], path, [100.0, 86.0, 95.0, 96.0], 0, 4, 100.0, 0.1) == (2, 86.0)
    assert hold_to_rebalance([1, 2, 3, 4], path, [100.0, 86.0, 95.0, 96.0], 1, 4, 100.0, 0.1) == (4, 97.0)


def test_a_stop_before_a_missing_rebalance_bar_fills_at_the_next_bar_past_it():
    # The instrument has no bar on the rebalance day (5): a stop the day before still fills at its next open.
    assert hold_to_rebalance([1, 2, 3, 6], [100.0, 95.0, 85.0, 88.0], [100.0, 96.0, 94.0, 86.0], 1, 5, 100.0, 0.1) \
        == (6, 86.0)


def test_no_close_by_the_rebalance_gives_none():
    assert hold_to_rebalance([1, 2], [None, None], None, 0, 5, 100.0, 0.1) == (None, None)


def test_a_rebalance_cant_use_a_close_outside_the_holding_period():
    args = ([1, 2, 3, 5], [100.0, None, None, 110.0], None, 1, 4, 100.0, 0)
    assert hold_to_rebalance(*args) == (None, None)
    assert hold_to_rebalance(*args, return_at_close=True) == (None, None, False)


# --- each generator on synthetic bars ------------------------------------------------------------

D = synth.day
# Planted drops. Quarterly rebalances fall on days 365, 456, 547 and 639; monthly ones on the 1st.
CRASHES = {
    ("S0", 400): 0.85,  # low_pe: a 10% stop mid-quarter
    ("S1", 456): 0.75,  # low_pe: a stop on the cohort's own exit day (1 Apr)
    ("S2", 410): 0.6,   # factor_composite: a 30% stop mid-month; enhanced_breakout: a trailing stop
    ("S3", 486): 0.6,   # factor_composite: a stop on the cohort's exit day (1 May)
    ("S4", 500): 0.7,   # trending_value: a 20% trailing stop mid-quarter
    ("S5", 547): 0.7,   # trending_value: a trailing stop on a rebalance day (1 Jul)
    ("S6", 700): 0.7,   # trending_value: a trailing stop in the walk after the last rebalance
    ("S0", 650): 0.85,  # quality_dip_tiered: drops after recoveries
    ("S1", 620): 0.85,
}
@pytest.fixture
def bars(monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    return synth.bars(CRASHES)


def orders(strategy, df, fill):
    """The generator's orders on the synthetic bars, with exit_fill set to fill (None: the default)."""
    cfg = synth.default_config(strategy)
    if fill:
        cfg["exit"]["exit_fill"] = [fill]
    return synth.generate(cfg, df)


def exit_of(df_orders, symbol, entry_after, entry_before):
    rows = df_orders.filter((pl.col("instrument") == f"NSE:{symbol}") & (pl.col("entry_epoch") > entry_after)
                            & (pl.col("entry_epoch") < entry_before))
    assert rows.height == 1, rows
    return rows["exit_epoch"][0], rows["exit_price"][0]


bar = synth.at


@pytest.mark.parametrize("strategy", CLOSE_FILL)
def test_next_open_moves_each_close_triggered_exit_one_bar_and_nothing_else(strategy, bars):
    key = ["instrument", "entry_epoch", "entry_price", "scanner_config_ids", "entry_config_ids", "exit_config_ids"]
    close = orders(strategy, bars, "close").select(key + ["exit_epoch", "exit_price"])
    nxt = orders(strategy, bars, None).select(key + ["exit_epoch", "exit_price"])
    following = (bars.sort(["instrument", "date_epoch"])
                 .with_columns(pl.col("date_epoch").shift(-1).over("instrument").alias("next_epoch"),
                               pl.col("open").shift(-1).over("instrument").alias("next_open"))
                 .select(["instrument", "date_epoch", "close", "next_epoch", "next_open"]))
    both = (close.join(nxt, on=key, how="full", coalesce=True, suffix="_n")
            .join(following, left_on=["instrument", "exit_epoch"], right_on=["instrument", "date_epoch"], how="left"))
    assert both.filter(pl.col("exit_epoch").is_null() | pl.col("exit_epoch_n").is_null()).height == 0
    same = (pl.col("exit_epoch") == pl.col("exit_epoch_n")) & (pl.col("exit_price") == pl.col("exit_price_n"))
    moved = ((pl.col("exit_price") == pl.col("close")) & (pl.col("exit_epoch_n") == pl.col("next_epoch"))
             & (pl.col("exit_price_n") == pl.col("next_open")))
    assert both.filter(~same & ~moved.fill_null(False)).height == 0
    assert both.filter(moved.fill_null(False) & ~same).height > 0


def test_low_pe_mid_quarter_stop_moves_and_exit_day_stop_keeps_its_close(bars):
    after = orders("low_pe", bars, None)
    assert exit_of(orders("low_pe", bars, "close"), "S0", D(365), D(456)) == (D(400), bar(bars, "S0", 400, "close"))
    assert exit_of(after, "S0", D(365), D(456)) == (D(401), bar(bars, "S0", 401, "open"))
    assert exit_of(after, "S1", D(365), D(456)) == (D(456), bar(bars, "S1", 456, "close"))


def test_factor_composite_mid_month_stop_moves_and_exit_day_stop_keeps_its_close(bars):
    after = orders("factor_composite", bars, None)
    assert exit_of(after, "S2", D(396), D(425)) == (D(411), bar(bars, "S2", 411, "open"))
    assert exit_of(after, "S3", D(456), D(486)) == (D(486), bar(bars, "S3", 486, "close"))


def test_factor_composite_stop_on_its_entry_bar_fills_the_next_morning(monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    df = synth.bars({**CRASHES, ("S6", 426): 0.6})  # S6 enters at day 426's open, then closes 40% lower
    assert exit_of(orders("factor_composite", df, None), "S6", D(425), D(427)) == (D(427), bar(df, "S6", 427, "open"))


def test_trending_value_rebalance_day_stop_keeps_its_close_and_the_others_move(bars):
    before, after = orders("trending_value", bars, "close"), orders("trending_value", bars, None)
    exits = lambda df, s: set(zip(*df.filter(pl.col("instrument") == f"NSE:{s}").select(["exit_epoch", "exit_price"])))
    assert (D(501), bar(bars, "S4", 501, "open")) in exits(after, "S4")
    assert D(547) in {e for e, _ in exits(before, "S5")} and exits(before, "S5") == exits(after, "S5")
    assert (D(701), bar(bars, "S6", 701, "open")) in exits(after, "S6")


def test_enhanced_breakout_trailing_stop_moves_to_the_next_open(bars):
    before, after = orders("enhanced_breakout", bars, "close"), orders("enhanced_breakout", bars, None)
    stopped = before.filter((pl.col("instrument") == "NSE:S2") & (pl.col("exit_epoch") == D(410)))
    assert stopped.height > 0 and set(stopped["exit_price"]) == {bar(bars, "S2", 410, "close")}
    moved = after.join(stopped.select(["entry_epoch"]), on="entry_epoch").filter(pl.col("instrument") == "NSE:S2")
    assert set(zip(moved["exit_epoch"], moved["exit_price"])) == {(D(411), bar(bars, "S2", 411, "open"))}


@pytest.mark.parametrize("strategy,max_hold", [("quality_dip_tiered", 40), ("enhanced_breakout", 60)])
def test_max_hold_exits_move_too(strategy, max_hold, bars):
    before, after = orders(strategy, bars, "close"), orders(strategy, bars, None)
    held = before.filter((pl.col("exit_epoch") - pl.col("entry_epoch") >= max_hold * synth.DAY)
                         & (pl.col("exit_epoch") < D(729)))
    assert held.height > 0
    later = held.join(after, on=["instrument", "entry_epoch", "entry_config_ids"], suffix="_n")
    assert later.height == held.height and (later["exit_epoch_n"] == later["exit_epoch"] + synth.DAY).all()
    # The opens come from the generator's own bars, which end a bar before the data: no exit fills past them.
    assert after["exit_epoch"].max() <= D(728)


@pytest.mark.parametrize("strategy", CLOSE_FILL)
def test_close_fill_generators_emit_exit_at_close_flag(strategy, bars):
    nxt = orders(strategy, bars, None)
    assert "exit_at_close" in nxt.columns
    assert nxt.schema["exit_at_close"] == pl.Boolean
    assert nxt["exit_at_close"].null_count() == 0
    # Under default exit_fill="next_open", at least one exit fills at next_open (False).
    assert nxt.filter(~pl.col("exit_at_close")).height > 0
    # Under exit_fill="close", every exit fills at close (True).
    close_df = orders(strategy, bars, "close")
    assert close_df["exit_at_close"].all()


def test_low_pe_close_fallback_does_not_free_slot_in_simulator(monkeypatch):
    """Under low_pe (hold_to_rebalance + fill_at), blanking day 401's open for S0 turns S0's
    day 400 stop into a day 400 close fallback with exit_at_close=True. In a 1-slot simulator
    with exit_before_entry=True, a synthetic entry on day 400 open must remain blocked."""
    synth.serve_fundamentals(monkeypatch)
    base_bars = synth.bars(CRASHES)
    broken_bars = base_bars.with_columns(
        pl.when((pl.col("symbol") == "S0") & (pl.col("date_epoch") == D(401)))
        .then(pl.lit(None, dtype=pl.Float64))
        .otherwise(pl.col("open"))
        .alias("open")
    )
    good_orders = orders("low_pe", base_bars, None)
    bad_orders = orders("low_pe", broken_bars, None)

    s0_good = good_orders.filter(
        (pl.col("instrument") == "NSE:S0") & (pl.col("entry_epoch") > D(365)) & (pl.col("entry_epoch") < D(456))
    )
    s0_bad = bad_orders.filter(
        (pl.col("instrument") == "NSE:S0") & (pl.col("entry_epoch") > D(365)) & (pl.col("entry_epoch") < D(456))
    )
    assert s0_good.height == 1 and s0_bad.height == 1
    assert (s0_good["exit_epoch"][0], s0_good["exit_at_close"][0]) == (D(401), False)
    assert (s0_bad["exit_epoch"][0], s0_bad["exit_at_close"][0]) == (D(400), True)

    # Pair S0's close-fallback order with a day-400 candidate B in a 1-slot exits-first simulator.
    cand_b = pl.DataFrame([{
        "instrument": "NSE:S1",
        "entry_epoch": D(400), "exit_epoch": D(410),
        "entry_price": 100.0, "exit_price": 110.0,
        "entry_volume": 0.0, "exit_volume": 0.0,
        "scanner_config_ids": "1", "entry_config_ids": "1", "exit_config_ids": "1",
        "exit_at_close": False,
    }]).cast(s0_bad.schema)
    combined = pl.concat([s0_bad, cand_b])
    stats = {D(d): {"NSE:S0": {"close": 100.0, "avg_txn": 1e9}, "NSE:S1": {"close": 100.0, "avg_txn": 1e9}}
             for d in range(365, 420)}
    ctx = {"start_margin": 1_000_000.0, "start_epoch": D(365), "end_epoch": D(415), "slippage_rate": 0.0}
    sim_cfg = {
        "max_positions": 1,
        "max_positions_per_instrument": 1,
        "exit_before_entry": True,
        "order_value": {"type": "fixed", "value": 100_000.0},
    }
    *_, trade_log = sim_process(ctx, combined, stats, {}, sim_cfg, "low_pe_fallback")
    assert [t["instrument"] for t in trade_log] == ["NSE:S0"]
    assert trade_log[0]["exit_epoch"] == D(400)


def test_eod_breakout_walk_forward_tsl_sets_exit_at_close_meta():
    from engine.signals.eod_breakout import _walk_forward_tsl

    epochs = [D(0), D(1), D(2), D(3)]
    closes = [100.0, 120.0, 100.0, 99.0]  # day 2 drawdown = 16.7% > 15%
    opens = [100.0, 118.0, 115.0, 98.0]
    next_epochs = [D(1), D(2), D(3), None]

    meta_open = {}
    res = _walk_forward_tsl(
        epochs, closes, opens, [118.0, 115.0, 98.0, None], next_epochs,
        0, D(0), trailing_stop_pct=15.0, min_hold_days=0, exit_meta=meta_open,
    )
    assert res == (D(3), 98.0, "trailing_stop")
    assert meta_open["exit_at_close"] is False

    for bad_open in (None, 0.0, float("nan")):
        meta_fb = {}
        res_fb = _walk_forward_tsl(
            epochs, closes, opens, [118.0, 115.0, bad_open, None], next_epochs,
            0, D(0), trailing_stop_pct=15.0, min_hold_days=0, exit_meta=meta_fb,
        )
        assert res_fb == (D(2), 100.0, "trailing_stop")
        assert meta_fb["exit_at_close"] is True

    # Regime flip with valid next_open vs missing next_open fallback.
    meta_rf_open = {}
    res_rf_open = _walk_forward_tsl(
        epochs, [100.0, 102.0, 103.0, 104.0], opens, [101.0, 102.5, 103.5, None], next_epochs,
        0, D(0), trailing_stop_pct=15.0, min_hold_days=0, bull_epochs={D(0)}, exit_meta=meta_rf_open,
    )
    assert res_rf_open == (D(2), 102.5, "regime_flip")
    assert meta_rf_open["exit_at_close"] is False

    meta_rf_close = {}
    res_rf_close = _walk_forward_tsl(
        epochs, [100.0, 102.0, 103.0, 104.0], opens, [101.0, None, 103.5, None], next_epochs,
        0, D(0), trailing_stop_pct=15.0, min_hold_days=0, bull_epochs={D(0)}, exit_meta=meta_rf_close,
    )
    assert res_rf_close == (D(1), 102.0, "regime_flip")
    assert meta_rf_close["exit_at_close"] is True

    # Anomalous drop and end-of-data both settle at close.
    meta_anom = {}
    res_anom = _walk_forward_tsl(
        epochs, [100.0, 70.0, 75.0, 80.0], opens, [72.0, 74.0, 79.0, None], next_epochs,
        0, D(0), trailing_stop_pct=15.0, min_hold_days=0, exit_meta=meta_anom,
    )
    assert res_anom == (D(1), 80.0, "anomalous_drop")
    assert meta_anom["exit_at_close"] is True


def test_eod_technical_force_exit_on_flip_updates_exit_at_close():
    from engine.signals.eod_technical import EodTechnicalSignalGenerator

    df_tick = pl.DataFrame({
        "instrument": ["NSE:A"] * 4 + ["NSE:B"] * 4,
        "date_epoch": [D(0), D(1), D(2), D(3)] * 2,
        "open": [100.0, 101.0, 102.0, 103.0, 100.0, 101.0, None, 103.0],
        "close": [100.0, 101.0, 102.0, 103.0, 100.0, 101.0, 102.0, 103.0],
        "volume": [1000.0] * 8,
    })
    df_orders = pl.DataFrame({
        "instrument": ["NSE:A", "NSE:B"],
        "entry_epoch": [D(0), D(0)],
        "exit_epoch": [D(3), D(3)],
        "entry_price": [100.0, 100.0],
        "exit_price": [103.0, 103.0],
        "entry_volume": [1000.0, 1000.0],
        "exit_volume": [1000.0, 1000.0],
        "scanner_config_ids": ["1", "1"],
        "entry_config_ids": ["1", "1"],
        "exit_config_ids": ["1", "1"],
        "exit_reason": ["end_of_data", "end_of_data"],
        "exit_at_close": [True, True],
    })
    ctx = {"exit_config_input": {"min_hold_time_days": [0], "trailing_stop_pct": [15]}}
    out = EodTechnicalSignalGenerator._apply_force_exit_on_flip(df_orders, df_tick, {D(0)}, ctx)
    rows = {r["instrument"]: r for r in out.to_dicts()}
    # NSE:A flips off on day 1 and fills at day 2 open (102.0) -> exit_at_close=False.
    assert (rows["NSE:A"]["exit_epoch"], rows["NSE:A"]["exit_price"],
            rows["NSE:A"]["exit_reason"], rows["NSE:A"]["exit_at_close"]) == (D(2), 102.0, "regime_flip", False)
    # NSE:B flips off on day 1 with missing day 2 open -> falls back to day 1 close -> exit_at_close=True.
    assert (rows["NSE:B"]["exit_epoch"], rows["NSE:B"]["exit_price"],
            rows["NSE:B"]["exit_reason"], rows["NSE:B"]["exit_at_close"]) == (D(1), 101.0, "regime_flip", True)

    # When regime stays bullish through the existing exit, no flip fires and rows stay unchanged.
    all_bull = {D(0), D(1), D(2), D(3)}
    unchanged = EodTechnicalSignalGenerator._apply_force_exit_on_flip(df_orders, df_tick, all_bull, ctx)
    assert unchanged.to_dicts() == df_orders.to_dicts()


def test_eod_technical_regime_flip_open_supersedes_same_day_close_exit():
    """When a regime flip on day 2 fills at day 4 open (no day 3 bar for A), it happens before
    an existing day 4 close fallback (exit_at_close=True) and must supersede it so the slot
    opens at day 4 morning."""
    from engine.signals.eod_technical import EodTechnicalSignalGenerator

    # A has bars on days 0, 1, 2, 4, 5 (gap on day 3). Day 2 is off-regime -> fills at day 4 open (88.0).
    df_tick = pl.DataFrame({
        "instrument": ["NSE:A"] * 5,
        "date_epoch": [D(0), D(1), D(2), D(4), D(5)],
        "open": [100.0, 100.0, 100.0, 88.0, 0.0],
        "close": [100.0, 100.0, 99.0, 80.0, 82.0],
        "volume": [1000.0] * 5,
    })
    df_orders = pl.DataFrame({
        "instrument": ["NSE:A"],
        "entry_epoch": [D(0)],
        "exit_epoch": [D(4)],
        "entry_price": [100.0],
        "exit_price": [80.0],
        "entry_volume": [1000.0],
        "exit_volume": [0.0],
        "scanner_config_ids": ["1"],
        "entry_config_ids": ["1"],
        "exit_config_ids": ["1"],
        "exit_reason": ["trailing_stop"],
        "exit_at_close": [True],
    })
    ctx = {"exit_config_input": {"min_hold_time_days": [0], "trailing_stop_pct": [15]}}
    out = EodTechnicalSignalGenerator._apply_force_exit_on_flip(df_orders, df_tick, {D(0), D(1)}, ctx)
    r = out.to_dicts()[0]
    assert (r["exit_epoch"], r["exit_price"], r["exit_reason"], r["exit_at_close"]) == (
        D(4), 88.0, "regime_flip", False,
    )

    # In a 1-position exits-first simulator, the superseded day 4 open exit frees the slot for B.
    cand_b = pl.DataFrame([{
        "instrument": "NSE:B",
        "entry_epoch": D(4), "exit_epoch": D(5),
        "entry_price": 100.0, "exit_price": 105.0,
        "entry_volume": 1000.0, "exit_volume": 1000.0,
        "scanner_config_ids": "1", "entry_config_ids": "1", "exit_config_ids": "1",
        "exit_reason": "trailing_stop", "exit_at_close": False,
    }]).cast(out.schema)
    stats = {D(d): {"NSE:A": {"close": 90.0, "avg_txn": 1e9}, "NSE:B": {"close": 100.0, "avg_txn": 1e9}}
             for d in range(6)}
    sim_ctx = {"start_margin": 1_000_000.0, "start_epoch": D(0), "end_epoch": D(5), "slippage_rate": 0.0}
    sim_cfg = {
        "max_positions": 1, "max_positions_per_instrument": 1,
        "exit_before_entry": True, "order_value": {"type": "fixed", "value": 100_000.0},
    }
    *_, trade_log = sim_process(sim_ctx, pl.concat([out, cand_b]), stats, {}, sim_cfg, "flip_open_vs_close")
    assert [t["instrument"] for t in trade_log] == ["NSE:A", "NSE:B"]
    assert trade_log[0]["exit_price"] == 88.0
    assert trade_log[0]["exit_reason"] == "regime_flip"
