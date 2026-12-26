"""Each rule indicator against a hand-worked series, and that none reads a later bar."""

import math

import polars as pl
import pytest

from engine import rule_signals
from engine.rule_signals import signal_column
from tests.rule_bars import cash_rule, closes, frame, momentum, rotation, weekdays

SERIES = [10.0, 11.0, 9.9, 9.9, 12.0]  # daily returns +10%, -10%, 0%, +21.2121...%


def column(bars, indicator, lookback=None, symbol=None):
    out = rule_signals.signal_rows(bars, {"x": (indicator, lookback)}).sort("symbol", "date_epoch")
    return out.filter(pl.col("symbol") == symbol)["x"].to_list() if symbol else out["x"].to_list()


def approx(values):
    return [None if v is None else pytest.approx(v, rel=1e-12, abs=1e-12) for v in values]


R4 = 12.0 / 9.9 - 1

HAND_WORKED = [
    ("close", None, SERIES),
    ("sma", 3, [None, None, 30.9 / 3, 30.8 / 3, 31.8 / 3]),
    # Seeded with 10.3, the first three closes' mean, then half of each new close.
    ("ema", 3, [None, None, 10.3, 10.1, 11.05]),
    ("total_return", 2, [None, None, 9.9 / 10 - 1, 9.9 / 11 - 1, 12 / 9.9 - 1]),
    # Two returns a and b: their sample deviation is |a - b| / sqrt(2).
    ("volatility", 2, [None, None, 0.2 / math.sqrt(2) * math.sqrt(252), 0.1 / math.sqrt(2) * math.sqrt(252),
                       R4 / math.sqrt(2) * math.sqrt(252)]),
    ("volatility", 1, [None] * 5),
    # Changes +1, -1.1, 0, +2.1. First averages: gain 1/2, loss 1.1/2. Then each is (old + new) / 2.
    ("rsi", 2, [None, None, 100 * 0.5 / 1.05, 100 * 0.25 / 0.525, 100 * 1.175 / 1.3125]),
    ("drawdown", 3, [None, None, 9.9 / 11 - 1, 9.9 / 11 - 1, 0.0]),
]


@pytest.mark.parametrize("indicator,lookback,want", HAND_WORKED)
def test_an_indicator_matches_its_hand_worked_values(indicator, lookback, want):
    assert column(closes("AAA", SERIES), indicator, lookback) == approx(want)


def test_average_turnover_is_the_mean_of_price_times_volume():
    days = weekdays("2025-01-01", 3)
    bars = frame({"AAA": [(days[0], 10.0, 10.0, 100), (days[1], 10.0, 20.0, 100), (days[2], 10.0, 30.0, 10)]})
    bars = bars.with_columns((pl.col("close") + 1).alias("average_price"), pl.col("close"))
    assert column(bars, "average_turnover", 2) == approx([None, (1100 + 2100) / 2, (2100 + 310) / 2])


@pytest.mark.parametrize("gap", [None, float("nan")])
def test_average_turnover_is_unknown_while_a_volume_is_missing(gap):
    bars = closes("AAA", SERIES).with_columns(pl.Series("volume", [100.0, gap, 100.0, 100.0, 100.0]))
    assert column(bars, "average_turnover", 2) == approx([None, None, None, 990.0, 1095.0])


def test_rsi_at_its_ends():
    assert column(closes("AAA", [1.0, 2.0, 3.0, 4.0]), "rsi", 2) == approx([None, None, 100.0, 100.0])
    assert column(closes("AAA", [4.0, 3.0, 2.0, 1.0]), "rsi", 2) == approx([None, None, 0.0, 0.0])
    assert column(closes("AAA", [5.0, 5.0, 5.0, 5.0]), "rsi", 2) == approx([None, None, 50.0, 50.0])


def test_a_flat_series_has_zero_volatility():
    """Exactly zero, with no residue of an earlier jump: a tiny one would take the whole inverse-volatility share."""
    assert column(closes("AAA", [5.0] * 4), "volatility", 2)[2:] == [0.0, 0.0]
    assert column(closes("AAA", [0.1, 7.3, 2.9, 1.7] + [3.3] * 8), "volatility", 3)[-5:] == [0.0] * 5


ALL = {name: (name, n) for name, n in [("close", None), ("sma", 3), ("ema", 3), ("total_return", 2),
                                       ("volatility", 3), ("average_turnover", 2), ("rsi", 2), ("drawdown", 3)]}


def test_no_indicator_reads_a_later_bar():
    calm = [100.0 + (i * 7) % 5 for i in range(30)]
    shocked = calm[:20] + [v * 3 for v in calm[20:]]
    a, b = (rule_signals.signal_rows(closes("AAA", s), ALL).sort("date_epoch").select(list(ALL)) for s in (calm, shocked))
    assert a[:20].rows() == b[:20].rows()
    assert a[20:].rows() != b[20:].rows()


def test_instruments_do_not_read_each_other():
    alone = rule_signals.signal_rows(closes("BBB", SERIES), ALL)
    both = rule_signals.signal_rows(pl.concat([closes("AAA", [50.0, 40.0, 70.0, 20.0, 90.0]), closes("BBB", SERIES)]), ALL)
    assert both.filter(pl.col("symbol") == "BBB").sort("date_epoch").rows() == alone.sort("date_epoch").rows()


def test_a_signal_named_like_a_price_column_changes_no_price():
    names = ["open", "close", "volume", "symbol", "instrument", "date_epoch"]
    rule = cash_rule(signals={n: {"indicator": "sma", "lookback": 2} for n in names}, universe={
        "exchange": "NSE", "filters": [{"compare": {"left": {"signal": n}, "op": "gt", "right": {"value": 0}}} for n in names]})
    needed = rule_signals.needed(rule, {})
    out = rule_signals.signal_rows(closes("AAA", SERIES), needed).sort("date_epoch")
    assert len(needed) == 6 and out["symbol"].to_list() == ["AAA"] * 5
    assert out["date_epoch"].to_list() == closes("AAA", SERIES)["date_epoch"].to_list()
    assert out[signal_column("open")].to_list() == approx([None, 10.5, 10.45, 9.9, 10.95])


def test_only_the_rows_asked_for_come_back_with_their_full_history():
    bars = closes("AAA", SERIES)
    last = bars["date_epoch"].max()
    got = rule_signals.signal_rows(bars, ALL, keep=pl.col("date_epoch") == last)
    assert got.rows() == rule_signals.signal_rows(bars, ALL).filter(pl.col("date_epoch") == last).rows()


def test_the_bars_order_does_not_matter():
    bars = closes("AAA", SERIES)
    assert column(bars.reverse(), "ema", 3) == column(bars, "ema", 3)


def test_only_the_signals_a_rule_uses_are_needed():
    params = {"lookback_days": 60, "top_n": 10, "min_turnover": 1}
    assert rule_signals.needed(momentum(), params) == {
        signal_column("price"): ("close", None), signal_column("avg_turnover"): ("average_turnover", 63),
        signal_column("momentum"): ("total_return", 60), signal_column("trend_fast"): ("sma", 50),
        signal_column("trend_slow"): ("sma", 200)}
    rule = momentum()
    rule["signals"]["spare"] = {"indicator": "rsi", "lookback": 1260}
    assert signal_column("spare") not in rule_signals.needed(rule, params)


def test_inverse_volatility_needs_its_own_columns():
    got = rule_signals.needed(rotation(), {})
    assert got[rule_signals.volatility_column(21)] == ("volatility", 21)
    assert got[rule_signals.volatility_column(63)] == ("volatility", 63)
    assert set(got) == {*map(signal_column, ("trend", "rsi", "drawdown")), rule_signals.volatility_column(21), rule_signals.volatility_column(63)}


@pytest.mark.parametrize("needed,bars", [
    ({}, 0), ({"x": ("sma", 200)}, 200), ({"x": ("total_return", 252)}, 253), ({"x": ("ema", 200)}, 800),
    ({"x": ("rsi", 14)}, 113), ({"x": ("volatility", 1260)}, 1261),
])
def test_the_history_covers_the_longest_lookback(needed, bars):
    days = rule_signals.history_days(needed)
    assert days >= 120  # a quarter's first session is known even with no lookback
    # NSE holds about 245 sessions a year; the thinnest year in its table holds 240.
    assert days * 240 / 365 >= bars

