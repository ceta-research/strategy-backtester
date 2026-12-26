"""A hosted run whose warm-up crosses a split nse_charting_day prints raw reads adjusted prices.

The splits' names, dates, ratios and own-day moves are real, each inside the default warm-up it is used for; the price
levels are made up. Runs go through run.main() as test_hosted.py's do, with only the HTTP calls stubbed.
"""

import json
import re

import polars as pl
import pytest

from engine import pipeline
from engine.charting_repairs import PRICE_COLS
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.data_provider import NseChartingRepairedProvider
from scripts.benchmark.cases import load_base as form_default
from tests import synth
from tests.api_stub import parquet_bytes, stub_queries
from tests.test_hosted import CATALOG, printed_raw, run_main

# (symbol, ex-date, ratio, the stock's own move that day)
RAIN = ("RAIN", 1308096000, 5.0, 0.949)  # 5:1, 2011-06-15
BEL = ("BEL", 1489622400, 10.0, 1.052)  # 10:1, 2017-03-16, after the other defaults' warm-ups
SPLITS = {strategy: BEL if strategy == "low_pe" else RAIN for strategy in CATALOG}
LEVEL = 100.0  # the price from the ex-date on
SHARES = 1000.0


def raw_table(split, first, last):
    """One bar a weekday, first to last, with the split printed raw on top of the stock's own move."""
    symbol, ex, ratio, move = split
    days = [e for e in range(first, last + 1, DAY) if (e // DAY + 3) % 7 < 5]  # epoch day 0 was a Thursday
    level = pl.when(pl.col("date_epoch") < ex).then(LEVEL / move).otherwise(LEVEL)
    adjusted = pl.DataFrame({"symbol": symbol, "date_epoch": days}).with_columns(
        *[level.alias(c) for c in PRICE_COLS], pl.lit(SHARES).alias("volume"))
    return printed_raw(adjusted, symbol, ex, ratio)


def serve(monkeypatch, table, symbol, ex, ratio):
    """Answer the price query with table's rows inside the query's own dates, and the calendar query with one split."""
    calendar = pl.DataFrame({"symbol": [symbol], "ex_epoch": [ex], "ex_date": ["ex-date"], "num": [ratio], "den": [1.0]})

    def answer(sql, format):
        if "fmp.splits_calendar" in sql:
            return parquet_bytes(calendar)
        assert "nse.nse_charting_day" in sql, sql
        bounds = {op: int(epoch) for op, epoch in re.findall(r"date_epoch ([<>])= (\d+)", sql)}
        return parquet_bytes(table.filter((pl.col("date_epoch") >= bounds.get(">", 0))
                                          & (pl.col("date_epoch") <= bounds.get("<", 2**40))))
    stub_queries(monkeypatch, answer)


def warm_up_the_strategy_gets(cfg, tmp_path, monkeypatch):
    """The bars before start_epoch that a hosted run hands cfg's signal generator."""
    got = []

    class Generator:
        def generate_orders(self, context, df):
            got.append(df)
            return pl.DataFrame()
    monkeypatch.setattr(pipeline, "get_signal_generator", lambda strategy: Generator())
    code, _ = run_main(tmp_path, monkeypatch, cfg)
    assert code == 1 and len(got) == 1  # no orders, so no result
    return got[0].filter(pl.col("date_epoch") < cfg["static"]["start_epoch"]).sort("date_epoch")


@pytest.mark.parametrize("strategy", CATALOG)
@pytest.mark.parametrize("provider", [None, "nse_charting"], ids=["default", "nse_charting"])
def test_a_catalog_defaults_warm_up_is_split_adjusted(provider, strategy, tmp_path, monkeypatch):
    """nse_charting is the control: it hands over the jump, so the table really holds one."""
    symbol, ex, ratio, move = SPLITS[strategy]
    cfg = form_default(strategy)
    if provider:
        cfg["static"]["data_provider"] = provider
    start = cfg["static"]["start_epoch"]
    first = start - cfg["static"]["prefetch_days"] * DAY
    table = raw_table(SPLITS[strategy], first - 30 * DAY, start + 30 * DAY)
    serve(monkeypatch, table, symbol, ex, ratio)

    bars = warm_up_the_strategy_gets(cfg, tmp_path, monkeypatch)
    assert bars["date_epoch"].to_list() == [e for e in table["date_epoch"].to_list() if first <= e < start]
    old, new = bars.filter(pl.col("date_epoch") < ex), bars.filter(pl.col("date_epoch") >= ex)
    assert old.height >= 5 and new.height >= 5
    scale = ratio if provider else 1.0
    for part, level, k in ((old, LEVEL / move, scale), (new, LEVEL, 1.0)):
        for column in PRICE_COLS:
            assert part[column].to_list() == pytest.approx([level * k] * part.height), column
        assert part["volume"].to_list() == pytest.approx([SHARES / k] * part.height)


def test_a_split_after_the_window_adjusts_the_warm_up_too(monkeypatch):
    """The repair runs on the whole table, then the window is cut: cut first, these bars would stay raw."""
    symbol, ex, ratio, move = RAIN
    end = ex - DAY
    start, first = end - 10 * DAY, end - 40 * DAY
    table = raw_table(RAIN, first, ex + 30 * DAY)
    serve(monkeypatch, table, symbol, ex, ratio)
    bars = NseChartingRepairedProvider().fetch_ohlcv(["NSE"], None, start, end, 30)
    assert bars["date_epoch"].to_list() == [e for e in table["date_epoch"].to_list() if e <= end]
    assert bars["close"].to_list() == pytest.approx([LEVEL / move] * bars.height)
    assert bars["volume"].to_list() == pytest.approx([SHARES] * bars.height)


@pytest.mark.parametrize("split", [RAIN, BEL], ids=["fell that day", "rose that day"])
def test_a_listed_split_the_table_already_has_right_is_left_alone(split, monkeypatch):
    symbol, ex, ratio, move = split
    table = raw_table((symbol, ex, 1.0, move), ex - 40 * DAY, ex + 30 * DAY)  # printed at a ratio of 1: adjusted
    serve(monkeypatch, table, symbol, ex, ratio)
    bars = NseChartingRepairedProvider().fetch_ohlcv(["NSE"], None, ex, ex + 30 * DAY, 40)
    for column in ["date_epoch", *PRICE_COLS, "volume"]:
        assert bars[column].to_list() == pytest.approx(table[column].to_list()), column


def test_a_run_over_a_raw_split_trades_as_on_an_adjusted_table(tmp_path, monkeypatch):
    """A 50% gain filter over 360 days: S6 passes it on adjusted prices, and a raw 2:1 split hides the gain."""
    symbol, ex, ratio = "S6", synth.day(350), 2.0  # 15 days before the first tradeable one
    adjusted = synth.bars().drop("instrument", "exchange")
    raw = printed_raw(adjusted, symbol, ex, ratio)

    def result(name, table, provider):
        cfg = synth.default_config("eod_technical")
        cfg["static"]["data_provider"] = provider
        cfg["scanner"]["n_day_gain_threshold"] = [{"n": 360, "threshold": 50}]
        serve(monkeypatch, table, symbol, ex, ratio)
        folder = tmp_path / name
        folder.mkdir()
        code, out = run_main(folder, monkeypatch, cfg)
        assert code == 0
        best = json.loads(out.read_text())["detailed"][0]
        entries = sorted((t["symbol"], t["entry_date"], t["quantity"]) for t in best["trades"])
        return entries, [point["value"] for point in best["equity_curve"]]

    entries, curve = result("adjusted", adjusted, "nse_charting")
    first_day = min(day for _, day, _ in entries)
    assert (f"NSE:{symbol}", first_day) in [e[:2] for e in entries]
    assert result("repaired", raw, "nse_charting_repaired") == (entries, curve)
    raw_entries, raw_curve = result("raw", raw, "nse_charting")
    assert (f"NSE:{symbol}", first_day) not in [e[:2] for e in raw_entries] and raw_curve != curve
