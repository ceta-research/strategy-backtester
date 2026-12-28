"""Check the study's warm-up windows against the engine on synthetic bars."""
import polars as pl

import arms
import harness
from engine import scanner
from engine.config_loader import build_config
from tests import synth


def test_eod_technical_gain_counts_calendar_days_even_when_bars_are_missing():
    cfg = arms.base("eod_technical")
    rows, days = arms.WARMUP["eod_technical"]
    assert rows == cfg["simulation"]["order_ranking_window_days"][0] == 30
    assert days == cfg["scanner"]["n_day_gain_threshold"][0]["n"] == 360

    # Only three real bars. The gain first exists on the 360th calendar day.
    bars = synth.bars(n_days=days).filter(
        (pl.col("symbol") == "S0") & pl.col("date_epoch").is_in([synth.day(i) for i in (0, 358, 359)]))
    scanned = scanner.process(build_config(cfg), bars)
    assert scanned["scanner_config_ids"].is_not_null().to_list() == [False, False, True]


def test_first_entry_waits_for_the_quality_screens_756_rows(tmp_path):
    rows = arms.WARMUP["enhanced_breakout"][0]
    champion = arms.base("enhanced_breakout")
    cfg = synth.tune(arms.base("enhanced_breakout"), "enhanced_breakout", 400, 1199, 400)  # fetch from day 0
    for key in synth.TUNING["enhanced_breakout"]["entry"]:  # back to the champion's own screen
        cfg["entry"][key] = champion["entry"][key]
    # Plant a breakout on 22 March 2021, the first scheduled screen with 756 prior bars.
    screen = 811
    bars = synth.bars({("S6", screen): 1.1}, n_days=1200)
    orders = harness.run_config(cfg, synth.Provider(bars), tmp_path)[1]["orders"]
    first = (orders["entry_epoch"].min() - synth.EPOCH0) // synth.DAY
    rescreen = cfg["entry"]["rescreen_interval_days"][0]
    assert rows <= screen < rows + rescreen
    assert first == screen + 1
    assert orders.filter(pl.col("entry_epoch") <= synth.day(rows)).height == 0
