"""enhanced_breakout's warm-up, read off the engine: no entry before its quality screen has 756 rows of history."""
import polars as pl

import arms
import harness
import synth


def test_first_entry_waits_for_the_quality_screens_756_rows(tmp_path):
    rows = arms.WARMUP["enhanced_breakout"][0]
    cfg = synth.tune(arms.base("enhanced_breakout"), "enhanced_breakout", 400, 1199, 400)  # fetch from day 0
    cfg["entry"]["momentum_percentile"] = [0.25]  # the champion's own screen, three positive years
    cfg["entry"]["consecutive_positive_years"] = [3]
    orders = harness.run_config(cfg, synth.Provider(synth.bars(n_days=1200)), tmp_path)[1]["orders"]
    first = (orders["entry_epoch"].min() - synth.EPOCH0) // synth.DAY
    rescreen = cfg["entry"]["rescreen_interval_days"][0]
    assert rows < first <= rows + rescreen + 1  # the next open after the first screen that sees row 756
    assert orders.filter(pl.col("entry_epoch") <= synth.day(rows)).height == 0
