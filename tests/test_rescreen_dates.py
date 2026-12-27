"""A change in the simulation window mustn't reset a strategy's screening calendar."""

import polars as pl
import pytest

from engine.signals import enhanced_breakout
from tests import synth


def orders(strategy, bars, start, *, prefetch=None, **entry):
    cfg = {
        "static": {"strategy_type": strategy, "start_epoch": synth.day(start),
                   "end_epoch": bars["date_epoch"].max(), "prefetch_days": start if prefetch is None else prefetch},
        "scanner": {"avg_day_transaction_threshold": [{"period": 1, "threshold": 1}]},
        "entry": {"consecutive_positive_years": [1], **entry},
        "exit": {"max_hold_days": [2]},
    }
    return synth.generate(cfg, bars)


def quality_bars(*failed_days):
    """Flat closes break out daily and the high on day 270 keeps a dip active."""
    bars = synth.bars(n_days=504).filter(pl.col("symbol") == "S0")
    epoch = pl.col("date_epoch")
    # Raise the comparison close 252 bars earlier to fail the yearly return on chosen days.
    highs = [synth.day(i - 252) for i in failed_days] + [synth.day(270)]
    close = (pl.when(epoch.is_in(highs)).then(150.0)
             .when(epoch < synth.day(252)).then(100.0).otherwise(120.0))
    return bars.with_columns(close=close, open=close, average_price=close)


def quality_fills(strategy, bars, start):
    entry = {"peak_lookback_days": [250]} if strategy == "quality_dip_tiered" else {"rerank_interval_days": [1]}
    return orders(strategy, bars, start, **entry)["entry_epoch"].to_list()


@pytest.mark.parametrize("strategy", ["enhanced_breakout", "quality_dip_tiered"])
def test_month_apart_starts_share_quality_screens_even_across_a_market_closure(strategy):
    # The 63-day periods start on days 307, 370, 433 and 496. The first screen
    # fails quality. The exchange is closed on 370 and 371. On day 433 the
    # scanner excludes the only stock for one session, clearing the whole pool.
    epoch = pl.col("date_epoch")
    bars = quality_bars(307).filter(~epoch.is_in([synth.day(370), synth.day(371)])).with_columns(
        volume=pl.when(epoch == synth.day(433)).then(0.0).otherwise(3e6)
    )
    for start in (320, 350):
        # Reopen on day 372, fill on 373. The next screen stays on 433.
        assert quality_fills(strategy, bars, start) == [
            synth.day(i) for i in [*range(373, 434), *range(497, 503)]
        ]


@pytest.mark.parametrize("strategy", ["enhanced_breakout", "quality_dip_tiered"])
def test_a_failed_daily_check_doesnt_remove_a_stock_from_the_previous_screen(strategy):
    # The day 307 screen passed. Both starts fail the daily check, so the
    # first signal is the next day and the first fill is two days after start.
    bars = quality_bars(320, 350).filter(pl.col("date_epoch") < synth.day(370))
    for start in (320, 350):
        assert quality_fills(strategy, bars, start) == [
            synth.day(i + 1) for i in range(start, 368) if i not in (320, 350)
        ]


@pytest.mark.parametrize("interval, screens", [
    (63, [307, 370, 433, 496]),
    (42, [286, 328, 370, 412, 454, 496]),
])
def test_breakout_reranks_on_the_same_dates_and_carries_in_the_previous_leader(monkeypatch, interval, screens):
    # S1 beats S0 on the first screen only. On the start dates they tie, so a
    # fresh ranking would pick S0. Both pass the daily breakout and quality gates.
    bars = synth.bars(n_days=504).filter(pl.col("symbol").is_in(["S0", "S1"]))
    epoch = pl.col("date_epoch")
    close = (pl.when(epoch < synth.day(252)).then(100.0)
             .when((pl.col("symbol") == "S1") & (epoch >= synth.day(screens[0]))).then(130.0)
             .otherwise(120.0))
    bars = bars.with_columns(close=close, open=close, average_price=close)
    ranked = []
    rank = enhanced_breakout.rank_by_momentum

    def record(day):
        ranked.append(day["date_epoch"][0])
        return rank(day)

    monkeypatch.setattr(enhanced_breakout, "rank_by_momentum", record)
    # Repeat the later start with a shorter fetch too. All lookbacks still fit.
    for start, prefetch in [(320, 320), (350, 350), (350, 320)]:
        ranked.clear()
        result = orders("enhanced_breakout", bars, start, prefetch=prefetch, momentum_lookback_days=[1],
                        momentum_percentile=[0.5], rerank_interval_days=[interval])
        active = max(i for i in screens if i <= start)
        assert ranked == [synth.day(i) for i in screens if i >= active]
        assert result.sort("entry_epoch").select("entry_epoch", "instrument").rows() == [
            (synth.day(i + 1), "NSE:S1" if i < screens[1] else "NSE:S0") for i in range(start, 502)
        ]


def test_sweep_keeps_daily_and_weekly_quality_membership_separate():
    # The stock is illiquid on Monday 314. Trading starts on day 317, so
    # only the daily config can buy before the next Monday (day 321).
    epoch = pl.col("date_epoch")
    bars = synth.bars(n_days=330).filter(pl.col("symbol") == "S0")
    close = pl.when(epoch < synth.day(252)).then(100.0).otherwise(120.0)
    bars = bars.with_columns(close=close, open=close, average_price=close,
                             volume=pl.when(epoch == synth.day(314)).then(0.0).otherwise(3e6))
    result = orders("enhanced_breakout", bars, 317, rescreen_interval_days=[0, 7], rerank_interval_days=[1])
    for config, first in [("1", 318), ("2", 322)]:
        fills = result.filter(pl.col("entry_config_ids") == config)["entry_epoch"]
        assert fills.to_list() == [synth.day(i) for i in range(first, 329)]
