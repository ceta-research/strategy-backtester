"""Research generators on bars with a gap between the trigger close and the next open."""

import polars as pl
import pytest

from engine.config_loader import ConfigError, build_config, get_simulation_config_iterator
from engine.pipeline import build_context
from engine.signals import earnings_dip, forced_selling_dip
from engine.simulator import process
from tests.synth import day, generate


def bars(closes, symbol="A", last_open=77.0):
    """The last supplied close triggers the exit. One more session is available to sell."""
    prices = [float(c) for c in closes] + [79.0]
    opens = [prices[0], *prices[:-2], last_open]
    return pl.DataFrame({
        "instrument": f"NSE:{symbol}", "symbol": symbol, "exchange": "NSE",
        "date_epoch": [day(i) for i in range(len(prices))],
        "open": opens, "close": prices, "average_price": prices, "volume": 3_000_000.0,
        "high": [max(o, c) + 1 for o, c in zip(opens, prices)],
        "low": [min(o, c) - 1 for o, c in zip(opens, prices)],
    })


def config(strategy, n, entry, exits):
    return {
        "static": {"strategy_type": strategy, "start_epoch": day(0), "end_epoch": day(n)},
        "entry": {k: [v] for k, v in entry.items()},
        "exit": {k: [v] for k, v in exits.items()},
    }


def sale(cfg, frame, entry_day):
    orders = generate(cfg, frame)
    trade = orders.filter((pl.col("instrument") == "NSE:A") & (pl.col("entry_epoch") == day(entry_day)))
    assert trade.height == 1, orders
    row = trade.row(0, named=True)
    return row["exit_epoch"], row["exit_price"], row.get("exit_at_close")


DIP = dict(consecutive_positive_years=0, peak_lookback_days=3, roe_threshold=0, pe_threshold=0)
SUPER = dict(lookback_years=1, min_positive_years=0, peak_lookback_days=3, max_osc_position=1.0,
             supertrend_mode="off", bounce_threshold_pct=-30)


@pytest.mark.parametrize("strategy, closes, entry_day, entry, exits", [
    ("earnings_dip", [120] * 28 + [100, 120, 96], 29, DIP, {}),
    ("forced_selling_dip", [120] * 6 + [100, 107, 103], 7,
     dict(DIP, sector_lookback_days=1, volume_multiplier=1), dict(max_hold_days=1)),
    ("ml_supertrend", [120] * 70 + [100, 121, 96], 71, SUPER, {}),
    ("ml_supertrend", [120] * 70 + [100, 105, 80], 71, SUPER, dict(supertrend_exit=True)),
    # The band holds through the dip and breaks on day 72 with the trailing stop disabled.
    ("ml_supertrend", [120] * 70 + [106, 107, 86], 71,
     dict(SUPER, supertrend_mode="breakout", atr_period=1, atr_multiplier=8),
     dict(supertrend_exit=True, trailing_stop_pct=0)),
    ("quality_dip_buy", [120, 120, 100, 123], 3, dict(consecutive_positive_years=0, peak_lookback_days=3), {}),
    ("bb_mean_reversion", [80, 80, 110, 100, 120], 4, dict(bb_period=2, bb_std=0.5, sma_trend_period=4), {}),
    ("connors_rsi", [90, 100, 110, 105, 114], 4, dict(rsi_entry_threshold=60, sma_trend_period=4), {}),
    ("ibs_mean_reversion", [90, 110, 104, 115], 3, dict(sma_trend_period=3), {}),
    ("darvas_box", [100, 100, 110, 90], 3, dict(box_min_days=2, volume_breakout_mult=0.5), {}),
    ("extended_ibs", [110] * 24 + [90, 80], 25, {}, dict(stop_loss_pct=0.05)),
    ("holp_lohp", [104, 90, 91, 110, 82], 4, dict(lookback_period=2), {}),
    ("momentum_dip", [100] * 13 + [110, 100, 112], 15,
     dict(rsi_threshold=90, momentum_lookback_days=2, rerank_interval_days=1), {}),
    ("squeeze", [100, 100, 100, 115, 90], 4, dict(bb_period=2, kc_period=2, kc_mult=1, mom_period=1), {}),
    ("swing_master", list(range(100, 116)) + [113, 111, 97], 18,
     dict(sma_short=12, sma_long=16, pullback_days=1), {}),
    ("index_breakout", [100, 105, 90], 2, dict(lookback_days=1), {}),
    ("index_dip_buy", [80, 80, 110, 100, 115], 4, dict(sma_short=2, sma_long=4), {}),
    ("index_green_candle", [100, 102, 104, 103, 95], 3, {}, {}),
    ("index_sma_crossover", [100, 90, 110, 80], 3, dict(sma_short=1, sma_long=2), {}),
])
def test_close_triggered_exit(monkeypatch, strategy, closes, entry_day, entry, exits):
    monkeypatch.setattr(earnings_dip, "_fetch_earnings_surprises",
                        lambda *args: {"A": [{"epoch": day(23), "surprise_pct": 10}]})
    monkeypatch.setattr(forced_selling_dip, "_fetch_sector_map", lambda exchanges: {"A": "Tech", "B": "Tech"})
    n = len(closes)
    frame = bars(closes)
    if strategy == "forced_selling_dip":
        frame = pl.concat([frame, bars([120] * n, "B")])
    cfg = config(strategy, n, entry, exits)
    assert sale(cfg, frame, entry_day) == (day(n), 77.0, False)
    default = build_config(cfg)
    assert default["exit_config_input"]["exit_fill"] == ["next_open"]
    assert default["simulation_config_input"]["exit_before_entry"] == [True]

    cfg["exit"]["exit_fill"] = ["close"]
    assert sale(cfg, frame, entry_day) == (day(n - 1), closes[-1], True)
    assert build_config(cfg)["simulation_config_input"]["exit_before_entry"] == [False]


@pytest.mark.parametrize("strategy, closes, entry_day, entry", [
    ("momentum_top_gainers", [100, 110, 90], 2, dict(momentum_lookback_days=1, rebalance_interval_days=1)),
    ("momentum_dip_quality", [120, 120, 100, 120, 96], 3,
     dict(DIP, momentum_lookback_days=1, rerank_interval_days=1)),
    ("index_breakout", [100, 110, 90], 2, dict(lookback_days=1)),
])
def test_missing_open_marks_a_close_so_it_cant_free_a_slot_at_the_open(strategy, closes, entry_day, entry):
    n = len(closes)
    cfg = config(strategy, n, entry, {})
    assert sale(cfg, bars(closes), entry_day) == (day(n), 77.0, False)
    assert sale(cfg, bars(closes, last_open=0.0), entry_day) == (day(n - 1), closes[-1], True)


def test_no_trigger_keeps_the_final_close():
    cfg = config("index_breakout", 3, dict(lookback_days=1), {})
    assert sale(cfg, bars([70, 71, 72]), 2) == (day(3), 79.0, True)


def test_mixed_sweep_can_take_a_new_signal_at_the_close_after_an_open_sale():
    cfg = config("index_breakout", 6, dict(lookback_days=1), {})
    cfg["exit"]["exit_fill"] = ["next_open", "close"]
    with pytest.raises(ConfigError) as error:
        build_config(cfg)
    assert error.value.field == "simulation.exit_before_entry"

    cfg["simulation"] = {"exit_before_entry": [True]}
    frame = bars([100, 110, 115, 90, 121, 85]).with_columns(
        pl.when(pl.col("date_epoch") == day(4)).then(92.0).otherwise(pl.col("open")).alias("open")
    )
    orders = generate(cfg, frame).sort("entry_epoch", "exit_config_ids")
    assert orders.select("entry_epoch", "exit_config_ids", "exit_epoch", "exit_price", "exit_at_close").rows() == [
        (day(2), "1", day(4), 92.0, False),
        (day(2), "2", day(3), 90.0, True),
        (day(5), "1", day(6), 77.0, False),
        (day(5), "2", day(5), 85.0, True),
    ]


@pytest.mark.parametrize("closes, last_open, expected", [
    ([100, 110, 90, 89], 77.0, ["NSE:A", "NSE:B"]),
    ([100, 110, 111, 90], 0.0, ["NSE:A"]),
])
def test_momentum_reuses_one_slot_only_after_an_open_sale(closes, last_open, expected):
    # A sells on day 3 in both cases. B ranks first on day 2 and wants to buy at day 3's open.
    cfg = config("momentum_top_gainers", 4, dict(momentum_lookback_days=1, rebalance_interval_days=1), {})
    cfg["simulation"] = {"max_positions": [1], "order_value_multiplier": [0.5]}
    frame = pl.concat([bars(closes, last_open=last_open), bars([100, 100, 135, 95], "B")])
    orders = generate(cfg, frame).filter(pl.col("entry_epoch") <= day(3))
    assert orders.select("instrument", "entry_epoch", "exit_epoch").rows() == [
        ("NSE:A", day(2), day(3)), ("NSE:B", day(3), day(4)),
    ]
    ctx = build_context(build_config(cfg))
    sim = next(get_simulation_config_iterator(ctx))
    assert sim["exit_before_entry"] is True
    stats = {day(d): {inst: {"close": 100.0, "avg_txn": 1e9} for inst in orders["instrument"]} for d in range(5)}
    *_, trades = process(ctx, orders, stats, {}, sim, "one_slot")
    assert [trade["instrument"] for trade in trades] == expected
