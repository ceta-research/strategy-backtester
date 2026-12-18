"""Unit tests for engine.signals.momentum_cascade: default config, entry_signal, walk_exit knobs."""

import os
import sys

import polars as pl
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.config_loader import build_config  # noqa: E402
from engine.signals.momentum_cascade import (  # noqa: E402
    MomentumCascadeSignalGenerator,
    build_inst_data,
    entry_signal,
    exit_knobs,
    walk_exit,
)
from engine.simulator import process as sim_process  # noqa: E402
from tests.synth import day, generate  # noqa: E402

DEFAULT_KNOBS = {
    "exit_fill": "next_open",
    "stop_mode": "close",
    "trail_from_entry": False,
    "initial_stop_pct": 0.0,
}

ORDER_COLUMNS = [
    "instrument", "entry_epoch", "exit_epoch",
    "entry_price", "exit_price", "entry_volume", "exit_volume",
    "scanner_config_ids", "entry_config_ids", "exit_config_ids", "exit_reason",
    "exit_at_close",
]

SHORT_ENTRY = {
    "fast_lookback_days": [2],
    "slow_lookback_days": [4],
    "accel_threshold_pct": [2],
    "min_momentum_pct": [20],
    "breakout_window": [3],
}


def _walk_data(closes, *, opens=None, lows=None, next_opens=None, next_epochs=None,
               with_opens=True, with_lows=True):
    n = len(closes)
    epochs = [day(i) for i in range(n)]
    if next_epochs is None:
        next_epochs = [day(i + 1) for i in range(n - 1)] + [None]
    if next_opens is None:
        base_opens = opens if opens is not None else closes
        next_opens = [base_opens[i + 1] for i in range(n - 1)] + [None]
    data = {
        "epochs": epochs,
        "closes": list(closes),
        "next_epochs": list(next_epochs),
        "next_opens": list(next_opens),
        "next_volumes": [1000.0] * n,
    }
    if with_opens:
        data["opens"] = list(opens if opens is not None else closes)
    if with_lows:
        data["lows"] = list(lows if lows is not None else closes)
    return data


def _frame(specs, n_days):
    """Build an OHLCV frame from symbol -> {day_idx: field_overrides} over a flat 100.0 base."""
    rows = []
    for sym, overrides in specs.items():
        for i in range(n_days):
            ov = overrides.get(i, {})
            op = ov.get("open", 100.0)
            cl = ov.get("close", 100.0)
            vol = ov.get("volume", 1_000_000.0)
            if "low" in ov:
                lo = ov["low"]
            else:
                lo = min(op, cl) if op is not None and cl is not None else cl
            hi = max(op, cl, lo) if op is not None and cl is not None and lo is not None else cl
            rows.append({
                "date_epoch": day(i), "open": op, "high": hi, "low": lo, "close": cl,
                "average_price": cl, "volume": vol,
                "symbol": sym, "instrument": f"NSE:{sym}", "exchange": "NSE",
            })
    return pl.DataFrame(rows)


def _knobs(**overrides):
    return {**DEFAULT_KNOBS, **overrides}


def _short_cfg(start, end, exit_cfg=None):
    cfg = {
        "static": {
            "strategy_type": "momentum_cascade",
            "start_epoch": day(start),
            "end_epoch": day(end),
            "prefetch_days": start,
        },
        "entry": dict(SHORT_ENTRY),
    }
    if exit_cfg is not None:
        cfg["exit"] = exit_cfg
    return cfg


# --- config defaults and helpers -----------------------------------------------------------------


def test_default_config_values():
    cfg = build_config({"static": {"strategy_type": "momentum_cascade"}})
    assert cfg["entry_config_input"] == {
        "fast_lookback_days": [42],
        "slow_lookback_days": [126],
        "accel_threshold_pct": [2],
        "min_momentum_pct": [20],
        "breakout_window": [63],
        "regime_instrument": [""],
        "regime_sma_period": [0],
    }
    assert cfg["exit_config_input"] == {
        "trailing_stop_pct": [12],
        "max_hold_days": [504],
        "exit_fill": ["next_open"],
        "stop_mode": ["close"],
        "trail_from_entry": [False],
        "initial_stop_pct": [0],
    }


def test_exit_knobs_converts_row():
    active = exit_knobs({
        "exit_fill": "next_open",
        "stop_mode": "gtt",
        "trail_from_entry": 1,
        "initial_stop_pct": 15,
    })
    assert active == {
        "exit_fill": "next_open",
        "stop_mode": "gtt",
        "trail_from_entry": True,
        "initial_stop_pct": 0.15,
    }
    assert type(active["trail_from_entry"]) is bool

    off = exit_knobs({
        "exit_fill": "close",
        "stop_mode": "close",
        "trail_from_entry": 0,
        "initial_stop_pct": None,
    })
    assert off == {
        "exit_fill": "close",
        "stop_mode": "close",
        "trail_from_entry": False,
        "initial_stop_pct": 0.0,
    }
    assert type(off["trail_from_entry"]) is bool


def test_exit_rows_at_open():
    fn = MomentumCascadeSignalGenerator.exit_rows_at_open
    assert fn({"exit_fill": ["next_open"], "stop_mode": ["close"]}) == {True}
    assert fn({"exit_fill": ["close"], "stop_mode": ["close"]}) == {False}
    assert fn({"exit_fill": ["next_open"], "stop_mode": ["gtt"]}) == {False}
    assert fn({"exit_fill": ["next_open"], "stop_mode": ["close", "gtt"]}) == {True, False}


def test_build_inst_data_sorts_and_handles_optional_columns():
    df_min = pl.DataFrame({
        "instrument": ["NSE:A", "NSE:A"],
        "date_epoch": [day(1), day(0)],
        "close": [110.0, 100.0],
        "next_epoch": [None, day(1)],
        "next_open": [None, 109.0],
        "next_volume": [None, 500.0],
    })
    out = build_inst_data(df_min)["NSE:A"]
    assert out == {
        "epochs": [day(0), day(1)],
        "closes": [100.0, 110.0],
        "opens": None,
        "lows": None,
        "next_epochs": [day(1), None],
        "next_opens": [109.0, None],
        "next_volumes": [500.0, None],
    }

    df_full = df_min.with_columns(
        pl.Series("open", [109.0, 99.0]),
        pl.Series("low", [108.0, 98.0]),
    )
    out_full = build_inst_data(df_full)["NSE:A"]
    assert out_full["opens"] == [99.0, 109.0]
    assert out_full["lows"] == [98.0, 108.0]

    out_open_only = build_inst_data(df_full.drop("low"))["NSE:A"]
    assert (out_open_only["opens"], out_open_only["lows"]) == ([99.0, 109.0], None)
    out_low_only = build_inst_data(df_full.drop("open"))["NSE:A"]
    assert (out_low_only["opens"], out_low_only["lows"]) == (None, [98.0, 108.0])


# --- entry_signal --------------------------------------------------------------------------------


def test_entry_signal_returns_acceleration_and_ignores_future_bars():
    # slow_lb=5: 120 -> 180 (+0.5); fast_lb=2: 144 -> 180 (+0.25), lagged 128 -> 144 (+0.125).
    closes = [120.0, 128.0, None, 144.0, 130.0, 180.0, 999.0]
    got = entry_signal(closes, 5, slow_lb=5, fast_lb=2, accel_thresh=0.05, min_mom=0.20, breakout_window=3)
    assert got == 0.125
    assert entry_signal(closes[:6], 5, slow_lb=5, fast_lb=2, accel_thresh=0.05, min_mom=0.20, breakout_window=3) == got


def test_entry_signal_thresholds_and_bounds():
    closes = [120.0, 128.0, 100.0, 144.0, 130.0, 180.0]
    # Exact slow momentum (0.5) and acceleration (0.125) thresholds pass; strictly higher reject.
    assert entry_signal(closes, 5, 5, 2, 0.125, 0.5, 3) == 0.125
    assert entry_signal(closes, 5, 5, 2, 0.05, 0.5 + 1e-12, 3) is None
    assert entry_signal(closes, 5, 5, 2, 0.125 + 1e-12, 0.20, 3) is None

    # Breakout requires a close strictly above the window high, ignoring highs outside the window.
    tied = [120.0, 128.0, 180.0, 144.0, 130.0, 180.0]
    assert entry_signal(tied, 5, 5, 2, 0.05, 0.20, 3) is None
    old_high = [120.0, 128.0, 200.0, 144.0, 130.0, 180.0]
    assert entry_signal(old_high, 5, 5, 2, 0.05, 0.20, 2) == 0.125

    # Needs 2 * fast_lb prior bars for lagged fast momentum (i=3 rejected, i=4 accepted).
    assert entry_signal([100.0, 100.0, 105.0, 140.0], 3, 2, 2, 0.0, 0.1, 2) is None
    assert entry_signal([128.0, 130.0, 144.0, 130.0, 180.0], 4, 4, 2, 0.05, 0.20, 3) == 0.125


@pytest.mark.parametrize("bad_idx", [0, 1, 3, 5])
@pytest.mark.parametrize("bad_val", [None, 0.0, -5.0])
def test_entry_signal_rejects_missing_or_non_positive_closes(bad_idx, bad_val):
    # Loose thresholds and a lower prior close (-10, breakout_window=1) ensure the <= 0 guard
    # itself rejects non-positive values rather than the momentum or breakout checks.
    closes = [120.0, 128.0, 100.0, 144.0, -10.0, 180.0]
    assert entry_signal(closes, 5, 5, 2, -1000.0, -1000.0, 1) == 0.125
    closes[bad_idx] = bad_val
    assert entry_signal(closes, 5, 5, 2, -1000.0, -1000.0, 1) is None


# --- walk_exit: exit_fill and max_hold -----------------------------------------------------------


def test_walk_exit_fill_close_vs_next_open():
    # trail_high reaches 110 on day 1; exact 10% drop to 99 triggers on day 2.
    d = _walk_data([100.0, 110.0, 99.0, 105.0], opens=[100.0, 102.0, 108.0, 97.0])
    at_close = walk_exit(d, 0, 100.0, 100.0, 0.10, 0, **_knobs(exit_fill="close"))
    assert at_close == {
        "exit_epoch": day(2), "exit_price": 99.0, "reason": "tsl",
        "trigger_epoch": day(2), "trigger_close": 99.0, "exit_at_close": True,
        "trail_high": 110.0, "armed": True, "level": None,
    }
    at_open = walk_exit(d, 0, 100.0, 100.0, 0.10, 0, **_knobs(exit_fill="next_open"))
    assert at_open == {
        "exit_epoch": day(3), "exit_price": 97.0, "reason": "tsl",
        "trigger_epoch": day(2), "trigger_close": 99.0, "exit_at_close": False,
        "trail_high": 110.0, "armed": True, "level": None,
    }
    # Just above the 10% threshold stays open.
    d_above = _walk_data([100.0, 110.0, 99.01])
    res_above = walk_exit(d_above, 0, 100.0, 100.0, 0.10, 0, **_knobs(exit_fill="close"))
    assert (res_above["reason"], res_above["trigger_epoch"], res_above["trigger_close"]) == (None, None, None)


@pytest.mark.parametrize("next_ep,next_op", [
    (None, None),
    (day(3), None),
    (day(3), 0.0),
    (day(3), -2.0),
    (day(3), float("nan")),
    (day(3), float("inf")),
    (None, 97.0),
])
def test_walk_exit_next_open_without_usable_next_bar_sets_reason_only(next_ep, next_op):
    d = _walk_data(
        [100.0, 110.0, 95.0],
        next_epochs=[day(1), day(2), next_ep],
        next_opens=[102.0, 108.0, next_op],
    )
    res = walk_exit(d, 0, 100.0, 100.0, 0.10, 0, **_knobs(exit_fill="next_open"))
    assert res["reason"] == "tsl"
    assert res["exit_epoch"] is None
    assert res["exit_price"] is None
    assert res["trigger_epoch"] == day(2)
    assert res["trigger_close"] == 95.0


def test_walk_exit_max_hold_precedence_fill_and_start_idx():
    # Prefix bars must be ignored when start_idx=2.
    d = _walk_data(
        [500.0, 1.0, 100.0, 101.0, 80.0, 82.0],
        opens=[500.0, 1.0, 100.0, 100.0, 99.0, 79.0],
    )
    # On day 4 (hold_days=2 == max_hold_days), both max_hold and TSL hold; max_hold wins.
    at_open = walk_exit(d, 2, 100.0, 100.0, 0.10, 2, **_knobs(exit_fill="next_open"))
    assert at_open == {
        "exit_epoch": day(5), "exit_price": 79.0, "reason": "max_hold",
        "trigger_epoch": day(4), "trigger_close": 80.0, "exit_at_close": False,
        "trail_high": 101.0, "armed": True, "level": None,
    }
    at_close = walk_exit(d, 2, 100.0, 100.0, 0.10, 2, **_knobs(exit_fill="close"))
    assert (at_close["exit_epoch"], at_close["exit_price"], at_close["reason"]) == (day(4), 80.0, "max_hold")

    # On the last bar, max_hold under next_open leaves exit_epoch None with reason and trigger set.
    d_last = _walk_data([100.0, 101.0, 102.0])
    pending = walk_exit(d_last, 0, 100.0, 100.0, 0.10, 2, **_knobs(exit_fill="next_open"))
    assert (
        pending["exit_epoch"], pending["exit_price"], pending["reason"],
        pending["trigger_epoch"], pending["trigger_close"],
    ) == (None, None, "max_hold", day(2), 102.0)

    # max_hold_days=0 disables the time stop.
    assert walk_exit(d_last, 0, 100.0, 100.0, 0.10, 0, **_knobs())["reason"] is None

    # A None close is skipped and the next bar still triggers max_hold.
    d_gap = _walk_data([100.0, 101.0, None, 105.0])
    res_gap = walk_exit(d_gap, 0, 100.0, 100.0, 0.10, 2, **_knobs(exit_fill="close"))
    assert (res_gap["exit_epoch"], res_gap["exit_price"], res_gap["reason"]) == (day(3), 105.0, "max_hold")

    # Under gtt, max_hold still uses exit_fill when the GTT isn't breached; a breach beats max_hold.
    d_gtt_mh = _walk_data([100.0, 101.0, 102.0, 104.0], opens=[100.0, 100.0, 101.0, 103.0], lows=[99.0, 99.0, 95.0, 102.0])
    gtt_mh_open = walk_exit(d_gtt_mh, 0, 100.0, 100.0, 0.10, 2, **_knobs(stop_mode="gtt", exit_fill="next_open"))
    assert (gtt_mh_open["exit_epoch"], gtt_mh_open["exit_price"], gtt_mh_open["reason"]) == (day(3), 103.0, "max_hold")
    gtt_mh_close = walk_exit(d_gtt_mh, 0, 100.0, 100.0, 0.10, 2, **_knobs(stop_mode="gtt", exit_fill="close"))
    assert (gtt_mh_close["exit_epoch"], gtt_mh_close["exit_price"], gtt_mh_close["reason"]) == (day(2), 102.0, "max_hold")
    d_gtt_hit = _walk_data([100.0, 100.0, 102.0, 104.0], opens=[100.0, 100.0, 95.0, 103.0], lows=[99.0, 99.0, 89.0, 102.0])
    gtt_hit = walk_exit(d_gtt_hit, 0, 100.0, 100.0, 0.10, 2, **_knobs(stop_mode="gtt", exit_fill="next_open"))
    assert (gtt_hit["exit_epoch"], gtt_hit["exit_price"], gtt_hit["reason"]) == (day(2), 90.0, "tsl")


# --- walk_exit: trail_from_entry and initial_stop_pct --------------------------------------------


def test_walk_exit_trail_from_entry_false_waits_for_peak_price():
    # Dips below 10% on day 1 while unarmed (peak_price=120), arms at 120 on day 2, exits at 108 on day 3.
    d = _walk_data([110.0, 85.0, 120.0, 108.0])
    res = walk_exit(d, 0, 100.0, 120.0, 0.10, 0, **_knobs(exit_fill="close", trail_from_entry=False))
    assert res == {
        "exit_epoch": day(3), "exit_price": 108.0, "reason": "tsl",
        "trigger_epoch": day(3), "trigger_close": 108.0, "exit_at_close": True,
        "trail_high": 120.0, "armed": True, "level": None,
    }
    d_unarmed = _walk_data([110.0, 85.0, 70.0])
    stay = walk_exit(d_unarmed, 0, 100.0, 120.0, 0.10, 0, **_knobs(exit_fill="close", trail_from_entry=False))
    assert (stay["exit_epoch"], stay["reason"], stay["armed"], stay["trail_high"]) == (None, None, False, 110.0)


def test_walk_exit_trail_from_entry_true_arms_immediately_and_trails_up():
    # Entry-bar drop: trail_high starts at entry_price (100), not close[0] (90).
    d_entry = _walk_data([90.0, 95.0], opens=[100.0, 91.0])
    res_entry = walk_exit(d_entry, 0, 100.0, 120.0, 0.10, 0, **_knobs(exit_fill="next_open", trail_from_entry=True))
    assert res_entry == {
        "exit_epoch": day(1), "exit_price": 91.0, "reason": "tsl",
        "trigger_epoch": day(0), "trigger_close": 90.0, "exit_at_close": False,
        "trail_high": 100.0, "armed": True, "level": None,
    }
    # Rises to 110 (still below peak_price=120) then pulls back 10% to 99 (above entry's 90).
    d_rise = _walk_data([110.0, 99.0, 100.0])
    res_rise = walk_exit(d_rise, 0, 100.0, 120.0, 0.10, 0, **_knobs(exit_fill="close", trail_from_entry=True))
    assert (res_rise["exit_epoch"], res_rise["exit_price"], res_rise["reason"], res_rise["trail_high"]) == (
        day(1), 99.0, "tsl", 110.0,
    )


def test_walk_exit_initial_stop_floor_before_arming_only():
    # Floor = 100 * (1 - 0.08) = 92.0 while unarmed (peak_price=120).
    d_above = _walk_data([95.0, 92.01])
    assert walk_exit(d_above, 0, 100.0, 120.0, 0.10, 0, **_knobs(initial_stop_pct=0.08))["reason"] is None

    d_hit = _walk_data([95.0, 92.0, 91.0], opens=[100.0, 94.0, 90.0])
    at_close = walk_exit(d_hit, 0, 100.0, 120.0, 0.10, 0, **_knobs(exit_fill="close", initial_stop_pct=0.08))
    assert at_close == {
        "exit_epoch": day(1), "exit_price": 92.0, "reason": "floor",
        "trigger_epoch": day(1), "trigger_close": 92.0, "exit_at_close": True,
        "trail_high": 100.0, "armed": False, "level": None,
    }
    at_open = walk_exit(d_hit, 0, 100.0, 120.0, 0.10, 0, **_knobs(exit_fill="next_open", initial_stop_pct=0.08))
    assert (at_open["exit_epoch"], at_open["exit_price"], at_open["reason"]) == (day(2), 90.0, "floor")

    # Disabled when initial_stop_pct is 0.
    assert walk_exit(d_hit, 0, 100.0, 120.0, 0.10, 0, **_knobs(initial_stop_pct=0.0))["reason"] is None

    # Floor also triggers on the entry bar itself when unarmed.
    entry_floor = walk_exit(_walk_data([92.0]), 0, 100.0, 120.0, 0.10, 0, **_knobs(exit_fill="close", initial_stop_pct=0.08))
    assert (entry_floor["exit_epoch"], entry_floor["exit_price"], entry_floor["reason"]) == (day(0), 92.0, "floor")

    # Floor stays anchored to entry_price (100 * 0.95 = 95, not 105 * 0.95 = 99.75) before arming.
    # Once armed at 110, the wider TSL (110 * 0.80 = 88) supersedes the floor (93 stays open) and fires at 87.
    d_lifecycle = _walk_data([105.0, 98.0, 110.0, 93.0, 87.0])
    lifecycle = walk_exit(d_lifecycle, 0, 100.0, 110.0, 0.20, 0, **_knobs(exit_fill="close", initial_stop_pct=0.05))
    assert lifecycle == {
        "exit_epoch": day(4), "exit_price": 87.0, "reason": "tsl",
        "trigger_epoch": day(4), "trigger_close": 87.0, "exit_at_close": True,
        "trail_high": 110.0, "armed": True, "level": None,
    }

    # trailing_stop_pct=0 disables the TSL even when armed.
    assert walk_exit(_walk_data([100.0, 50.0]), 0, 100.0, 100.0, 0.0, 0, **_knobs(exit_fill="close"))["reason"] is None


# --- walk_exit: stop_mode="gtt" ------------------------------------------------------------------


def test_walk_exit_gtt_intraday_breach_and_entry_bar_guard():
    # Day 0 low=80 does not fire (no GTT placed yet); close=100 arms level=90.
    # Day 1 low=90.01 stays open; day 2 low=90.0 hits exactly and fills at level=90 even though close=102.
    d = _walk_data(
        [100.0, 99.0, 102.0, 103.0],
        opens=[100.0, 98.0, 95.0, 101.0],
        lows=[80.0, 90.01, 90.0, 100.0],
    )
    res = walk_exit(d, 0, 100.0, 100.0, 0.10, 0, **_knobs(stop_mode="gtt", exit_fill="next_open"))
    assert res == {
        "exit_epoch": day(2), "exit_price": 90.0, "reason": "tsl",
        "trigger_epoch": None, "trigger_close": None, "exit_at_close": False,
        "trail_high": 100.0, "armed": True, "level": 90.0,
    }
    # Close mode does not trigger on the intraday breach.
    assert walk_exit(d, 0, 100.0, 100.0, 0.10, 0, **_knobs(stop_mode="close"))["reason"] is None

    # Without lows, gtt never triggers intraday and does not fall back to the close-stop check.
    d_no_low = _walk_data([100.0, 80.0], with_lows=False)
    assert walk_exit(d_no_low, 0, 100.0, 100.0, 0.10, 0, **_knobs(stop_mode="gtt"))["reason"] is None

    # A None low on a bar is skipped without raising.
    d_none_low = _walk_data([100.0, 99.0], lows=[100.0, None])
    res_none = walk_exit(d_none_low, 0, 100.0, 100.0, 0.10, 0, **_knobs(stop_mode="gtt"))
    assert (res_none["reason"], res_none["level"]) == (None, 90.0)


def test_walk_exit_gtt_gap_down_and_missing_open():
    # Gap-down open (84) below level (90) fills at min(open, level) = 84.
    d_gap = _walk_data([100.0, 86.0], opens=[100.0, 84.0], lows=[100.0, 82.0])
    gap = walk_exit(d_gap, 0, 100.0, 100.0, 0.10, 0, **_knobs(stop_mode="gtt"))
    assert (gap["exit_epoch"], gap["exit_price"], gap["reason"]) == (day(1), 84.0, "tsl")

    for bad_open in (None, 0.0, -5.0):
        d_bad = _walk_data([100.0, 86.0], opens=[100.0, bad_open], lows=[100.0, 82.0])
        res = walk_exit(d_bad, 0, 100.0, 100.0, 0.10, 0, **_knobs(stop_mode="gtt"))
        assert res["exit_price"] == 90.0

    d_no_open = _walk_data([100.0, 86.0], lows=[100.0, 82.0], with_opens=False)
    assert walk_exit(d_no_open, 0, 100.0, 100.0, 0.10, 0, **_knobs(stop_mode="gtt"))["exit_price"] == 90.0


def test_walk_exit_gtt_ratchet_never_lowers():
    # Rises to 120 (level=108), dips to 112 (level stays 108), breaches 108 on day 3.
    d_dip = _walk_data(
        [100.0, 120.0, 112.0, 111.0],
        opens=[100.0, 101.0, 119.0, 110.0],
        lows=[99.0, 100.0, 109.0, 107.0],
    )
    mid = walk_exit(_walk_data(d_dip["closes"][:3], opens=d_dip["opens"][:3], lows=d_dip["lows"][:3]),
                    0, 100.0, 100.0, 0.10, 0, **_knobs(stop_mode="gtt"))
    assert (mid["reason"], mid["trail_high"], mid["level"]) == (None, 120.0, 108.0)

    hit = walk_exit(d_dip, 0, 100.0, 100.0, 0.10, 0, **_knobs(stop_mode="gtt"))
    assert (hit["exit_epoch"], hit["exit_price"], hit["level"]) == (day(3), 108.0, 108.0)

    # Pre-arm floor (95) is tighter than the newly armed TSL (80); the ratchet keeps 95.
    d_floor = _walk_data(
        [98.0, 100.0, 99.0],
        opens=[100.0, 99.0, 98.0],
        lows=[96.0, 96.0, 94.0],
    )
    res_floor = walk_exit(
        d_floor, 0, 100.0, 100.0, 0.20, 0,
        **_knobs(stop_mode="gtt", trail_from_entry=False, initial_stop_pct=0.05),
    )
    assert res_floor == {
        "exit_epoch": day(2), "exit_price": 95.0, "reason": "tsl",
        "trigger_epoch": None, "trigger_close": None, "exit_at_close": False,
        "trail_high": 100.0, "armed": True, "level": 95.0,
    }

    # Unarmed without initial_stop_pct leaves level unset; with initial_stop_pct it stays anchored to entry_price.
    assert walk_exit(_walk_data([98.0, 97.0]), 0, 100.0, 120.0, 0.10, 0, **_knobs(stop_mode="gtt"))["level"] is None
    gtt_pre_arm = walk_exit(
        _walk_data([105.0, 100.0], opens=[100.0, 100.0], lows=[99.0, 98.0]),
        0, 100.0, 110.0, 0.20, 0, **_knobs(stop_mode="gtt", initial_stop_pct=0.05),
    )
    assert (gtt_pre_arm["reason"], gtt_pre_arm["armed"], gtt_pre_arm["trail_high"], gtt_pre_arm["level"]) == (
        None, False, 105.0, 95.0,
    )
    unarmed_gtt = walk_exit(
        _walk_data([98.0, 96.0], opens=[100.0, 97.0], lows=[96.0, 94.0]),
        0, 100.0, 120.0, 0.20, 0, **_knobs(stop_mode="gtt", initial_stop_pct=0.05),
    )
    assert (unarmed_gtt["exit_epoch"], unarmed_gtt["exit_price"], unarmed_gtt["armed"], unarmed_gtt["level"]) == (
        day(1), 95.0, False, 95.0,
    )
    assert walk_exit(_walk_data([100.0, 99.0]), 0, 100.0, 100.0, 0.0, 0, **_knobs(stop_mode="gtt"))["level"] is None


# --- MomentumCascadeSignalGenerator.generate_orders ----------------------------------------------


def test_generate_orders_default_config_pinned():
    # Default lookback_needed = max(126, 2*42, 63) + 10 = 136; day 140 is dropped by add_next_day_values.
    df = _frame({
        "UNARMED": {
            136: {"open": 100.0, "close": 125.0},
            137: {"open": 120.0, "close": 118.0, "volume": 1_200_000.0},  # below peak_price=125
            138: {"open": 115.0, "close": 95.0},
            139: {"open": 94.0, "close": 92.0},
            140: {"open": 91.0, "close": 91.0},
        },
        "ILLIQ": {i: {"volume": 100_000.0} for i in range(141)} | {
            136: {"open": 100.0, "close": 125.0, "volume": 100_000.0},
            137: {"open": 126.0, "close": 125.0, "volume": 100_000.0},
        },
        "AAA": {
            136: {"open": 100.0, "close": 125.0},
            137: {"open": 126.0, "close": 125.0, "volume": 1_500_000.0},
            138: {"open": 124.0, "close": 110.0},  # <= 126 * 0.88 = 110.88 -> tsl at day 139 open
            139: {"open": 108.0, "close": 109.0},
            140: {"open": 109.0, "close": 109.0},
        },
        "INTRADAY": {
            136: {"open": 100.0, "close": 125.0},
            137: {"open": 126.0, "close": 125.0, "volume": 1_100_000.0},
            138: {"open": 124.0, "low": 105.0, "close": 120.0},  # intraday breach ignored in close mode
            139: {"open": 120.0, "close": 121.0},
            140: {"open": 121.0, "close": 121.0},
        },
    }, n_days=141)
    cfg = {
        "static": {
            "strategy_type": "momentum_cascade",
            "start_epoch": day(136),
            "end_epoch": day(140),
            "prefetch_days": 136,
        }
    }
    orders = generate(cfg, df)
    assert orders.columns == ORDER_COLUMNS
    assert orders.to_dicts() == [
        {
            "instrument": "NSE:AAA",
            "entry_epoch": day(137), "exit_epoch": day(139),
            "entry_price": 126.0, "exit_price": 108.0,
            "entry_volume": 1_500_000.0, "exit_volume": 0,
            "scanner_config_ids": "1", "entry_config_ids": "1", "exit_config_ids": "1",
            "exit_reason": "tsl", "exit_at_close": False,
        },
        {
            "instrument": "NSE:INTRADAY",
            "entry_epoch": day(137), "exit_epoch": day(139),
            "entry_price": 126.0, "exit_price": 121.0,
            "entry_volume": 1_100_000.0, "exit_volume": 0,
            "scanner_config_ids": "1", "entry_config_ids": "1", "exit_config_ids": "1",
            "exit_reason": "end_of_data", "exit_at_close": True,
        },
        {
            "instrument": "NSE:UNARMED",
            "entry_epoch": day(137), "exit_epoch": day(139),
            "entry_price": 120.0, "exit_price": 92.0,
            "entry_volume": 1_200_000.0, "exit_volume": 0,
            "scanner_config_ids": "1", "entry_config_ids": "1", "exit_config_ids": "1",
            "exit_reason": "end_of_data", "exit_at_close": True,
        },
    ]


def test_generate_orders_empty_schema():
    str_cols = {"instrument", "scanner_config_ids", "entry_config_ids", "exit_config_ids", "exit_reason"}
    for n_days in (10, 20):
        orders = generate(_short_cfg(0, n_days - 1), _frame({"FLAT": {}}, n_days=n_days))
        assert orders.height == 0
        assert orders.columns == ORDER_COLUMNS
        for col in ORDER_COLUMNS:
            expected = pl.Boolean if col == "exit_at_close" else (pl.Utf8 if col in str_cols else pl.Float64)
            assert orders.schema[col] == expected


def test_generate_orders_skips_pre_start_and_non_positive_entry_open():
    # Short entry lookback_needed = max(4, 2*2, 3) + 10 = 14.
    df = _frame({
        "OK": {
            14: {"open": 100.0, "close": 125.0},
            15: {"open": 126.0, "close": 125.0},
        },
        "ZERO_OPEN": {
            14: {"open": 100.0, "close": 125.0},
            15: {"open": 0.0, "close": 125.0},
        },
    }, n_days=18)
    assert generate(_short_cfg(15, 17), df).height == 0
    orders = generate(_short_cfg(14, 17), df)
    assert orders["instrument"].to_list() == ["NSE:OK"]


def test_generate_orders_forwards_exit_knobs():
    df = _frame({
        "ARMED": {
            14: {"open": 100.0, "close": 125.0},
            15: {"open": 126.0, "close": 125.0},
            16: {"open": 124.0, "low": 105.0, "close": 110.0},
            17: {"open": 108.0, "close": 109.0},
            18: {"open": 109.0, "close": 109.0},
        },
        "UNARMED": {
            14: {"open": 100.0, "close": 125.0},
            15: {"open": 120.0, "close": 118.0},
            16: {"open": 115.0, "close": 100.0},
            17: {"open": 99.0, "close": 98.0},
            18: {"open": 98.0, "close": 98.0},
        },
        "RECOVER": {
            14: {"open": 100.0, "close": 125.0},
            15: {"open": 126.0, "close": 125.0},
            16: {"open": 124.0, "low": 105.0, "close": 120.0},
            17: {"open": 120.0, "close": 121.0},
            18: {"open": 121.0, "close": 121.0},
        },
    }, n_days=19)

    def row(orders, sym):
        r = orders.filter(pl.col("instrument") == f"NSE:{sym}").to_dicts()[0]
        return r["exit_epoch"], r["exit_price"], r["exit_reason"]

    # exit_fill="close" fills on trigger bar 16 instead of next open on bar 17.
    assert row(generate(_short_cfg(14, 18, {"exit_fill": ["close"]}), df), "ARMED") == (day(16), 110.0, "tsl")

    # stop_mode="gtt" catches RECOVER's intraday low=105 at level = 126 * 0.88 = 110.88.
    ep, px, reason = row(generate(_short_cfg(14, 18, {"stop_mode": ["gtt"]}), df), "RECOVER")
    assert (ep, reason) == (day(16), "tsl") and px == pytest.approx(110.88)

    # trail_from_entry=True exits UNARMED (100 <= 120 * 0.88) at day 17 open.
    assert row(generate(_short_cfg(14, 18, {"trail_from_entry": [True]}), df), "UNARMED") == (day(17), 99.0, "tsl")

    # initial_stop_pct=10 exits UNARMED (100 <= 120 * 0.90) with reason="floor".
    assert row(generate(_short_cfg(14, 18, {"initial_stop_pct": [10]}), df), "UNARMED") == (day(17), 99.0, "floor")


@pytest.mark.parametrize("bad_open", [None, 0.0, -5.0, float("nan"), float("inf")])
@pytest.mark.parametrize("reason,exit_cfg,day15,day16,expected_close", [
    ("tsl", None, {"open": 126.0, "close": 125.0}, {"open": 124.0, "close": 110.0}, 110.0),
    ("floor", {"initial_stop_pct": [10]}, {"open": 120.0, "close": 118.0}, {"open": 115.0, "close": 100.0}, 100.0),
    ("max_hold", {"max_hold_days": [1]}, {"open": 126.0, "close": 125.0}, {"open": 125.0, "close": 124.0}, 124.0),
])
def test_generate_orders_fallback_on_unusable_next_open(bad_open, reason, exit_cfg, day15, day16, expected_close):
    # Mid-series trigger on day 16 faces an unusable next_open on day 17; generate_orders falls
    # back to the trigger bar's epoch and close instead of jumping to the final kept bar (day 18).
    df = _frame({
        "SYM": {
            14: {"open": 100.0, "close": 125.0},
            15: day15,
            16: day16,
            17: {"open": bad_open, "close": 115.0},
            18: {"open": 112.0, "close": 113.0},
            19: {"open": 113.0, "close": 114.0},
        },
    }, n_days=20)
    rows = generate(_short_cfg(14, 19, exit_cfg), df).to_dicts()
    assert len(rows) == 1
    r = rows[0]
    assert (r["exit_epoch"], r["exit_price"], r["exit_reason"], r["exit_at_close"]) == (
        day(16), expected_close, reason, True,
    )


def test_generate_orders_mid_series_valid_next_open_and_untriggered_end_of_data():
    df = _frame({
        "TRIGGERED": {
            14: {"open": 100.0, "close": 125.0},
            15: {"open": 126.0, "close": 125.0},
            16: {"open": 124.0, "close": 110.0},  # triggers TSL mid-series
            17: {"open": 108.0, "close": 115.0},  # valid next_open > 0
            18: {"open": 112.0, "close": 113.0},  # last kept bar
            19: {"open": 113.0, "close": 114.0},
        },
        "HELD": {
            14: {"open": 100.0, "close": 125.0},
            15: {"open": 126.0, "close": 125.0},
            16: {"open": 125.0, "close": 124.0},  # no exit triggered
            17: {"open": 0.0, "close": 123.0},    # unusable open without a trigger stays open
            18: {"open": 122.0, "close": 121.0},  # last kept bar -> end_of_data
            19: {"open": 121.0, "close": 120.0},
        },
    }, n_days=20)
    rows = {r["instrument"]: r for r in generate(_short_cfg(14, 19), df).to_dicts()}
    assert set(rows) == {"NSE:TRIGGERED", "NSE:HELD"}
    trig = rows["NSE:TRIGGERED"]
    assert (trig["exit_epoch"], trig["exit_price"], trig["exit_reason"], trig["exit_at_close"]) == (
        day(17), 108.0, "tsl", False,
    )
    held = rows["NSE:HELD"]
    assert (held["exit_epoch"], held["exit_price"], held["exit_reason"], held["exit_at_close"]) == (
        day(18), 121.0, "end_of_data", True,
    )


@pytest.mark.parametrize("bad_close", [float("nan"), float("inf"), 0.0, -10.0])
def test_generate_orders_drops_unusable_trigger_close_on_next_open_fallback(bad_close):
    # A max_hold trigger on day 16 with a non-finite or non-positive close followed by an
    # unusable next_open must neither emit the bad price nor jump to day 18.
    df = _frame({
        "BAD_CLOSE": {
            14: {"open": 100.0, "close": 125.0},
            15: {"open": 126.0, "close": 125.0},
            16: {"open": 125.0, "close": bad_close},
            17: {"open": None, "close": 115.0},
            18: {"open": 112.0, "close": 113.0},
            19: {"open": 113.0, "close": 114.0},
        },
    }, n_days=20)
    orders = generate(_short_cfg(14, 19, {"max_hold_days": [1]}), df)
    assert orders.height == 0


@pytest.mark.parametrize("day17_open,expect_at_close,expect_exit_day,expect_exit_px", [
    (108.0, False, 17, 108.0),
    (None, True, 16, 110.0),
    (0.0, True, 16, 110.0),
    (float("nan"), True, 16, 110.0),
])
def test_close_fallback_does_not_free_slot_for_same_day_entry_in_simulator(
    day17_open, expect_at_close, expect_exit_day, expect_exit_px
):
    # Constrained 1-position portfolio with exit_before_entry=True (the momentum_cascade default).
    # A enters on day 15 open and triggers a close TSL exit on day 16 (close=110 <= 126*0.88).
    # B generates an entry signal on day 15 close -> enters on day 16 open.
    # C generates an entry signal on day 16 close -> enters on day 17 open.
    # Changing A's day 17 open from 108.0 to None/0/NaN moves A's fill back to day 16 close
    # (exit_at_close=True), and must NOT allow B to take the slot at day 16 open.
    df = _frame({
        "A": {
            14: {"open": 100.0, "close": 125.0},
            15: {"open": 126.0, "close": 125.0},
            16: {"open": 124.0, "close": 110.0},
            17: {"open": day17_open, "close": 112.0},
            18: {"open": 112.0, "close": 113.0},
            19: {"open": 113.0, "close": 114.0},
        },
        "B": {
            15: {"open": 100.0, "close": 125.0},
            16: {"open": 126.0, "close": 125.0},
            17: {"open": 126.0, "close": 126.0},
            18: {"open": 126.0, "close": 126.0},
            19: {"open": 126.0, "close": 126.0},
        },
        "C": {
            16: {"open": 100.0, "close": 125.0},
            17: {"open": 126.0, "close": 125.0},
            18: {"open": 126.0, "close": 126.0},
            19: {"open": 126.0, "close": 126.0},
        },
    }, n_days=20)
    orders = generate(_short_cfg(14, 19), df)
    by_inst = {r["instrument"]: r for r in orders.to_dicts()}
    assert set(by_inst) == {"NSE:A", "NSE:B", "NSE:C"}
    assert (by_inst["NSE:A"]["exit_epoch"], by_inst["NSE:A"]["exit_price"],
            by_inst["NSE:A"]["exit_at_close"]) == (day(expect_exit_day), expect_exit_px, expect_at_close)
    assert by_inst["NSE:B"]["entry_epoch"] == day(16)
    assert by_inst["NSE:C"]["entry_epoch"] == day(17)

    stats = {}
    for row in df.to_dicts():
        stats.setdefault(row["date_epoch"], {})[row["instrument"]] = {
            "close": row["close"], "avg_txn": 1_000_000_000.0,
        }
    context = {
        "start_margin": 1_000_000.0,
        "start_epoch": day(14),
        "end_epoch": day(19),
        "slippage_rate": 0.0,
    }
    sim_cfg = {
        "max_positions": 1,
        "max_positions_per_instrument": 1,
        "exit_before_entry": True,
        "order_value": {"type": "fixed", "value": 100_000.0},
    }
    *_, trade_log = sim_process(context, orders, stats, {}, sim_cfg, "constrained_mc")
    traded = [t["instrument"] for t in trade_log]
    assert "NSE:B" not in traded, f"B must not enter on day 16 open (got {traded})"
    # A always enters on day 15 and exits as expected; C enters on day 17 open in both cases
    # (either after A's day 16 close fallback or after A's day 17 open exit under exit_before_entry=True).
    assert traded == ["NSE:A", "NSE:C"]
    assert (trade_log[0]["exit_epoch"], trade_log[0]["exit_price"]) == (day(expect_exit_day), expect_exit_px)
    assert trade_log[1]["entry_epoch"] == day(17)
