"""Tradeable exits: a close-triggered exit fills at the next open, and exits settle before entries.

exit.exit_fill (next_open, the default, or close) chooses the fill on the generators that used to fill at
the trigger close. simulation.exit_before_entry, unless a config sets it, follows the fill: exits first when
every exit row fills at the next open.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.config_loader import ConfigError, build_config  # noqa: E402
from engine.signals.base import fill_at, hold_to_rebalance  # noqa: E402

CLOSE_FILL = ["low_pe", "trending_value", "factor_composite", "quality_dip_tiered", "enhanced_breakout",
              "momentum_cascade"]
NEXT_OPEN_ALREADY = ["eod_breakout", "eod_technical"]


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


@pytest.mark.parametrize("strategy", ["connors_rsi", "earnings_dip", "momentum_dip_quality"])
def test_other_generators_keep_entries_first(strategy):
    exit_cfg, sim = loaded(strategy)
    assert "exit_fill" not in exit_cfg
    assert sim["exit_before_entry"] == [False]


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


@pytest.mark.parametrize("next_open", [None, 0.0, -1.0])
def test_fill_at_keeps_the_close_when_the_next_open_is_missing(next_open):
    assert fill_at(EPOCHS, CLOSES, [99.0, 91.0, next_open], 1) == (20, 90.0)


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
    # factor_composite starts on the entry bar, low_pe on the bar after it
    path = [85.0, 95.0, 96.0, 97.0]
    assert hold_to_rebalance([1, 2, 3, 4], path, [100.0, 86.0, 95.0, 96.0], 0, 4, 100.0, 0.1) == (2, 86.0)
    assert hold_to_rebalance([1, 2, 3, 4], path, [100.0, 86.0, 95.0, 96.0], 1, 4, 100.0, 0.1) == (4, 97.0)


def test_no_close_by_the_rebalance_gives_none():
    assert hold_to_rebalance([1, 2], [None, None], None, 0, 5, 100.0, 0.1) == (None, None)
