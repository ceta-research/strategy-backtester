"""Factor rankings and price histories shared by the configs in one sweep."""

from itertools import product
from unittest.mock import patch

import polars as pl
from polars.testing import assert_frame_equal

from engine.config_loader import build_config
from engine.pipeline import build_context
from engine.signals import factor_composite as fc
from tests import synth


def test_exit_sweep_scores_once_per_entry_and_month_and_matches_single_runs(monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    bars = synth.bars({("S6", 410): 0.6, ("S5", 500): 0.75})
    cfg = synth.default_config("factor_composite")
    cfg["static"]["end_epoch"] = synth.day(525)  # January through June, five holding periods
    sizes = [3, 4, 5, 6, 7]
    targets = [0.001, 0.25]  # In May the first target scales down and the second needs the full list.
    stops = [0.1, 0.2, 0.3, 0.4, 0.5]
    cfg["entry"]["top_n_stocks"] = sizes
    cfg["exit"].update(vol_target_annual=targets, stop_loss_pct=stops)

    with (patch.object(fc, "compute_momentum_scores", wraps=fc.compute_momentum_scores) as momentum,
          patch.object(fc, "compute_fundamental_scores", wraps=fc.compute_fundamental_scores) as fundamentals,
          patch.object(fc, "compute_composite_scores", wraps=fc.compute_composite_scores) as composite):
        orders = synth.generate(cfg, bars)
    assert momentum.call_count == fundamentals.call_count == composite.call_count == len(sizes) * 5

    for entry_id, size in enumerate(sizes, 1):
        cfg["entry"]["top_n_stocks"] = [size]
        for exit_id, (target, stop) in enumerate(product(targets, stops), 1):
            cfg["exit"].update(vol_target_annual=[target], stop_loss_pct=[stop])
            expected = synth.generate(cfg, bars).with_columns(
                entry_config_ids=pl.lit(str(entry_id)), exit_config_ids=pl.lit(str(exit_id)))
            actual = orders.filter((pl.col("entry_config_ids") == str(entry_id)) &
                                   (pl.col("exit_config_ids") == str(exit_id)))
            assert_frame_equal(actual, expected, check_exact=True)


def test_entry_sweep_builds_prices_once_and_respects_each_lookback(monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    bars = synth.bars()
    cfg = synth.default_config("factor_composite")
    cfg["entry"]["momentum_lookback_days"] = [350, 425, 900]
    context = build_context(build_config(cfg))
    with patch.object(bars, "group_by", wraps=bars.group_by) as groups:
        orders = fc.FactorCompositeSignalGenerator().generate_orders(context, bars)
    groups.assert_called_once_with("instrument", maintain_order=True)
    assert set(orders["entry_config_ids"]) == {"1", "2"}
    assert orders.filter(pl.col("entry_config_ids") == "1")["entry_epoch"].min() == synth.day(366)
    assert orders.filter(pl.col("entry_config_ids") == "2")["entry_epoch"].min() == synth.day(426)


def test_failed_momentum_screen_isnt_retried_for_each_exit(monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    # Three recent listings pass the scanner but lack a price at the start of the momentum window.
    bars = synth.bars().filter(pl.col("symbol").is_in(synth.SYMBOLS[:4]) | (pl.col("date_epoch") >= synth.day(200)))
    cfg = synth.default_config("factor_composite")
    cfg["static"]["end_epoch"] = synth.day(455)
    cfg["exit"]["stop_loss_pct"] = [0.1, 0.3]
    with patch.object(fc, "compute_momentum_scores", wraps=fc.compute_momentum_scores) as momentum:
        orders = synth.generate(cfg, bars)
    assert orders.is_empty()
    assert [call.args[1] for call in momentum.call_args_list] == [synth.day(365), synth.day(396)]


def test_exits_size_before_skipping_missing_bars_and_fill_stops_independently(monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    bars = synth.bars({("S5", 500): 0.6})
    bars = bars.filter((pl.col("symbol") != "S6") | (pl.col("date_epoch") != synth.day(487)))
    cfg = synth.default_config("factor_composite")
    cfg["static"]["end_epoch"] = synth.day(525)
    cfg["scanner"]["price_threshold"] = [50, 200]
    cfg["entry"]["momentum_lookback_days"] = [425]  # Skip January and February.
    cfg["exit"].update(vol_target_annual=[0.001], vol_lookback_days=[10, 126], exit_fill=["close", "next_open"])
    cfg["simulation"]["exit_before_entry"] = [True]
    with patch.object(fc, "compute_composite_scores", wraps=fc.compute_composite_scores) as scores:
        orders = synth.generate(cfg, bars)
    assert scores.call_count == 6  # Three months per scanner, shared across all exit configs.

    # May is month five. Only the longer volatility window scales down to one stock.
    # Its top pick S6 has no entry bar, so S5 mustn't take its place.
    may = orders.filter(pl.col("entry_epoch") == synth.day(487))
    assert set(may["exit_config_ids"]) == {"1", "2"}
    assert may["scanner_config_ids"].to_list().count("1") == 12
    assert may["scanner_config_ids"].to_list().count("2") == 8
    stopped = may.filter(pl.col("instrument") == "NSE:S5").sort("scanner_config_ids", "exit_config_ids")
    assert stopped.select("scanner_config_ids", "exit_epoch", "exit_price", "exit_at_close").rows() == [
        (scanner, synth.day(i), synth.at(bars, "S5", i, column), column == "close")
        for scanner in ("1", "2") for i, column in ((500, "close"), (501, "open"))
    ]


def test_market_filter_uses_prefetch_and_waits_for_a_full_average(monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    cfg = synth.default_config("factor_composite")
    cfg["static"]["end_epoch"] = synth.day(400)  # Only the January rebalance can open positions.
    cfg["entry"]["regime_filter_sma"] = [0, 200, 400]
    rising = synth.generate(cfg, synth.bars())
    assert set(rising["entry_config_ids"]) == {"1", "2"}
    assert set(rising["entry_epoch"]) == {synth.day(366)}

    # A market-wide drop just before the start puts the first close below its 200-day average.
    falling = synth.generate(cfg, synth.bars({(symbol, 364): 0.55 for symbol in synth.SYMBOLS}))
    assert set(falling["entry_config_ids"]) == {"1"}
    assert set(falling["entry_epoch"]) == {synth.day(366)}
