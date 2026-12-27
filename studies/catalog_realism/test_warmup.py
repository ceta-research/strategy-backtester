"""enhanced_breakout's warm-up, read off the engine: no entry before its quality screen has 756 rows of history."""
import polars as pl

import arms
import harness
from tests import synth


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
