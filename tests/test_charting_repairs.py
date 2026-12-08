"""Tests for engine/charting_repairs.py on a small synthetic charting frame.

AAA prints a raw 2:1 split, DDD three stacked splits, BBB and EEE one stray bar each from a
second price series, and CCC's history has a gap of more than a year (a recycled ticker).
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import polars as pl

from engine import charting_repairs as R
from engine.constants import SECONDS_IN_ONE_DAY

T0 = 1_600_000_000
SPLIT_DAY, STRAY_DAY = 70, 75


def _bars(symbol, days, closes):
    return [{"symbol": symbol, "date_epoch": T0 + d * SECONDS_IN_ONE_DAY, "open": c, "high": c,
             "low": c, "close": c, "average_price": c, "volume": 1000.0} for d, c in zip(days, closes)]


STACKED = [(62, 3.0, 2.0), (74, 7.0, 5.0), (86, 11.0, 10.0)]  # (day, num, den) on DDD


def _stacked_closes():
    closes, level = [], 100.0
    for d in range(100):
        level *= next((den / num for day, num, den in STACKED if day == d), 1.0)
        closes.append(level)
    return closes


def _frame():
    rows = _bars("AAA", range(100), [100.0 if d < SPLIT_DAY else 50.0 for d in range(100)])
    rows += _bars("DDD", range(100), _stacked_closes())
    rows += _bars("BBB", range(100), [7.0 if d == STRAY_DAY else 100.0 for d in range(100)])
    rows += _bars("EEE", range(100), [7.0 if d == STRAY_DAY + 5 else 100.0 for d in range(100)])
    rows += _bars("CCC", list(range(20)) + list(range(420, 440)), [100.0] * 40)
    return pl.DataFrame(rows)


def _splits():
    rows = [("AAA", SPLIT_DAY, 2.0, 1.0)] + [("DDD", day, num, den) for day, num, den in STACKED]
    return pl.DataFrame([{"symbol": s, "ex_epoch": T0 + d * SECONDS_IN_ONE_DAY, "ex_date": "2020-11-23",
                          "num": num, "den": den} for s, d, num, den in rows])


class TestRepair(unittest.TestCase):

    def setUp(self):
        self.df, self.info = R.repair(_frame(), _splits())

    def test_raw_split_is_back_adjusted(self):
        aaa = self.df.filter(pl.col("symbol") == "AAA").sort("date_epoch")
        self.assertEqual(set(aaa["close"].to_list()), {50.0})
        self.assertEqual(aaa["volume"][0], 2000.0)
        aaa_events = self.info["events"].filter(pl.col("symbol") == "AAA")
        self.assertEqual(aaa_events["kind"].to_list(), ["raw"])

    def test_stacked_splits_are_all_back_adjusted(self):
        ddd = self.df.filter(pl.col("symbol") == "DDD").sort("date_epoch")["close"].to_list()
        self.assertEqual(self.info["events"].filter(pl.col("symbol") == "DDD").height, 3)
        for c in ddd:
            self.assertAlmostEqual(c, ddd[-1], places=9)

    def test_stray_bar_is_dropped(self):
        bbb = self.df.filter(pl.col("symbol") == "BBB")
        self.assertEqual(bbb.height, 99)
        self.assertNotIn(7.0, bbb["close"].to_list())
        self.assertEqual(self.info["dropped"]["symbol"].to_list(), ["BBB", "EEE"])

    def test_gap_splits_the_symbol(self):
        ccc = self.df.filter(pl.col("symbol").str.starts_with("CCC"))
        self.assertEqual(ccc.group_by("symbol", maintain_order=True).len().sort("symbol").rows(),
                         [("CCC", 20), ("CCC~0", 20)])
        self.assertEqual(self.info["stitches"].height, 2)

    def test_row_order_does_not_change_the_result(self):
        """Bit for bit, including DDD's product of three stacked ratios."""
        key = ["symbol", "date_epoch"]
        for seed in range(5):
            df = _frame().sample(fraction=1.0, shuffle=True, seed=seed)
            splits = _splits().sample(fraction=1.0, shuffle=True, seed=seed)
            shuffled, info = R.repair(df, splits)
            self.assertTrue(shuffled.sort(key).equals(self.df.sort(key)), seed)
            self.assertTrue(info["stitches"].equals(self.info["stitches"]), seed)
            self.assertTrue(info["dropped"].equals(self.info["dropped"]), seed)

    def test_dropped_rows_come_out_in_symbol_order(self):
        rows = []
        for k in range(12):
            rows += _bars(f"S{k:02d}", range(100), [7.0 if d == 70 + k else 100.0 for d in range(100)])
        _, dropped = R.drop_interleaved(pl.DataFrame(rows))
        self.assertEqual(dropped["symbol"].to_list(), [f"S{k:02d}" for k in range(12)])

    def test_back_adjust_ignores_event_order(self):
        """repair() never shows back_adjust another event order, since detect_raw_events sorts
        its result, so shuffle the events here. DDD's three ratios multiply to different floats
        in different orders."""
        df = _frame()
        events = R.detect_raw_events(df, _splits())
        key = ["symbol", "date_epoch"]
        want = R.back_adjust(df, events).sort(key)
        for seed in range(20):
            got = R.back_adjust(df, events.sample(fraction=1.0, shuffle=True, seed=seed)).sort(key)
            self.assertTrue(got.equals(want), seed)


class TestGroupByKeepsOrder(unittest.TestCase):

    def test_every_group_by_passes_the_audit(self):
        """test_determinism.py's engine-wide audit already fails on another file, so this
        module gets its own check."""
        from tests.test_determinism import TestGroupByMaintainOrderAudit
        self.assertEqual(TestGroupByMaintainOrderAudit()._scan_file(R.__file__), [])


class TestRepairWindow(unittest.TestCase):
    """repair_window: repair() in symbol batches, each cut to the window as it is done, from a lazy source."""

    def check(self, frame, splits, keep, batches):
        key = ["symbol", "date_epoch"]
        want, want_info = R.repair(frame, splits)
        got, info = R.repair_window(frame.lazy(), splits, keep, batches=batches)
        self.assertEqual(got.schema, want.schema)
        self.assertTrue(got.sort(key).equals(want.filter(keep).sort(key)), batches)
        for name in ("events", "dropped", "stitches"):
            cols = info[name].columns
            self.assertTrue(info[name].sort(cols).equals(want_info[name].sort(cols)), (name, batches))

    def test_every_batch_count_and_window_gives_repairs_rows(self):
        windows = [pl.lit(True), pl.col("date_epoch") >= T0 + 72 * SECONDS_IN_ONE_DAY,
                   pl.col("date_epoch").is_between(T0 + 10 * SECONDS_IN_ONE_DAY, T0 + 430 * SECONDS_IN_ONE_DAY)]
        for keep in windows:
            for batches in (1, 2, 3, 5, 50):
                self.check(_frame(), _splits(), keep, batches)

    def test_whole_number_volumes_come_out_as_repair_gives_them(self):
        """back_adjust turns volume into floats wherever an event is; repair() does it to the whole table."""
        frame = _frame().with_columns(pl.col("volume").cast(pl.Int64))
        for batches in (1, 5):
            self.check(frame, _splits(), pl.lit(True), batches)

    def test_shuffled_rows_give_the_same_frame(self):
        key = ["symbol", "date_epoch"]
        want, _ = R.repair_window(_frame().lazy(), _splits(), pl.lit(True), batches=2)
        for seed in range(3):
            got, _ = R.repair_window(_frame().sample(fraction=1.0, shuffle=True, seed=seed).lazy(), _splits(),
                                     pl.lit(True), batches=2)
            self.assertTrue(got.sort(key).equals(want.sort(key)), seed)

    def test_an_empty_table_gives_an_empty_frame(self):
        got, info = R.repair_window(_frame().clear().lazy(), _splits(), pl.lit(True))
        self.assertTrue(got.is_empty() and info["events"].is_empty())


class TestDoubleAdjusted(unittest.TestCase):
    """BALKRISIND's 2:1 on 2017-12-21: the feed divided the pre-ex history by the ratio twice, so the ex-date
    close is twice the day before's. The repair must scale the history back up and record a double event."""

    def setUp(self):
        frame = pl.DataFrame(_bars("BKD", range(100), [50.0 if d < SPLIT_DAY else 100.0 for d in range(100)]))
        splits = pl.DataFrame([{"symbol": "BKD", "ex_epoch": T0 + SPLIT_DAY * SECONDS_IN_ONE_DAY,
                                "ex_date": "2017-12-21", "num": 2.0, "den": 1.0}])
        self.df, self.info = R.repair(frame, splits)

    def test_the_history_comes_back_flat(self):
        self.assertEqual(set(self.df["close"].to_list()), {100.0})

    def test_it_is_recorded_as_a_double_event(self):
        self.assertEqual(self.info["events"].select(["symbol", "kind"]).rows(), [("BKD", "double")])

    def test_the_summary_counts_it(self):
        self.assertEqual(R.summary(self.info), {"split_events": {"raw": 0, "double": 1}, "dropped_bars": 0,
                                                "split_symbols": 0})


class TestSummary(unittest.TestCase):

    def test_counts_each_repair(self):
        _, info = R.repair(_frame(), _splits())
        self.assertEqual(R.summary(info), {"split_events": {"raw": 4, "double": 0}, "dropped_bars": 2,
                                           "split_symbols": 1})


class TestLooksLikeSplit(unittest.TestCase):

    def test_clean_factors_in_either_direction(self):
        self.assertTrue(R.looks_like_split(0.5))
        self.assertTrue(R.looks_like_split(2.0))
        self.assertTrue(R.looks_like_split(1 / 1.1))

    def test_ordinary_moves_are_not_splits(self):
        self.assertFalse(R.looks_like_split(0.97))
        self.assertFalse(R.looks_like_split(0.55))
        self.assertFalse(R.looks_like_split(0))


if __name__ == "__main__":
    unittest.main()
