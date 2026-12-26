"""Tests for engine/charting_repairs.py on the scale break of 3 Jan 2000 and on splits whose day also moved a lot."""

from datetime import datetime, timezone

import polars as pl
import pytest

from engine import charting_repairs as R
from engine import errors
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.data_provider import NseChartingRepairedProvider
from tests.api_stub import parquet_bytes, stub_queries

KEY = ["symbol", "date_epoch"]
IST_LAG = 19800  # bhavcopy stamps a session at 18:30 UTC the day before
NO_SPLITS = pl.DataFrame(schema={"symbol": pl.Utf8, "ex_epoch": pl.UInt32, "ex_date": pl.Utf8, "num": pl.Float64,
                                 "den": pl.Float64})


def epoch(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())


BREAK = epoch("2000-01-03")


def bars(symbol, start, closes, volume=1000.0):
    """One bar a calendar day from start (a date string)."""
    first = epoch(start)
    return pl.DataFrame([{"symbol": symbol, "date_epoch": first + d * DAY, "open": c, "high": c, "low": c, "close": c,
                          "average_price": c, "volume": volume} for d, c in enumerate(closes)])


def prints(symbol, start, closes, volume=1000):
    first = epoch(start)
    return pl.DataFrame([{"symbol": symbol, "date_epoch": first + d * DAY - IST_LAG, "close": c, "volume": volume}
                         for d, c in enumerate(closes)])


def splits(*rows):
    return pl.DataFrame([{"symbol": s, "ex_epoch": epoch(d), "ex_date": d, "num": float(n), "den": float(m)}
                         for s, d, n, m in rows], schema=NO_SPLITS.schema)


def closes(df, symbol):
    return df.filter(pl.col("symbol") == symbol).sort("date_epoch")["close"].to_list()


def events(df, calendar):
    return R.detect_raw_events(df, calendar).select("symbol", "kind", "raw_ratio").rows()


# Ten raw bars at 100, then 3 Jan 2000: charting restated at half, the day itself up 8%.
RAW = [100.0] * 10 + [108.0] * 10
CHARTED = [100.0] * 10 + [54.0] * 10
START = "1999-12-24"


class TestScaleBreak:

    def test_the_history_is_rebased_and_the_days_own_move_stays(self):
        df, info = R.repair(bars("AAA", START, CHARTED), NO_SPLITS, prints("AAA", START, RAW))
        assert closes(df, "AAA") == pytest.approx([50.0] * 10 + [54.0] * 10)
        assert df.sort("date_epoch")["volume"].to_list() == [1000.0] * 20  # printed raw on both sides
        assert info["rebased"].select("symbol", "jump_epoch", "raw_ratio").rows() == [("AAA", BREAK, 0.5)]

    def test_a_renamed_symbol_is_found_by_its_print(self):
        """Another stock with its volume, and one with its price, are not it."""
        others = [prints("ZZZ", START, [70.0] * 20), prints("YYY", START, CHARTED, volume=77)]
        df, _ = R.repair(bars("NEWNAME", START, CHARTED), NO_SPLITS, pl.concat(others + [prints("OLDNAME", START, RAW)]))
        assert closes(df, "NEWNAME") == pytest.approx([50.0] * 10 + [54.0] * 10)

    def test_the_first_bar_after_the_break_can_come_weeks_later(self):
        late = pl.concat([bars("AAA", START, CHARTED[:10]), bars("AAA", "2000-02-14", [54.0] * 5)])
        old = pl.concat([prints("AAA", START, RAW[:10]), prints("AAA", "2000-02-14", [108.0] * 5)])
        df, _ = R.repair(late, NO_SPLITS, old)
        assert closes(df, "AAA") == pytest.approx([50.0] * 10 + [54.0] * 5)

    def test_symbols_with_no_break_or_one_side_only_are_left_alone(self):
        whole, before, after = bars("AAA", START, RAW), bars("BBB", START, RAW[:10]), bars("CCC", "2000-01-03", [54.0] * 9)
        df = pl.concat([whole, before, after])
        old = pl.concat([prints(s, START, RAW) for s in ("AAA", "BBB", "CCC")])
        got, info = R.repair(df, NO_SPLITS, old)
        assert got.sort(KEY).equals(R.repair(df, NO_SPLITS)[0].sort(KEY))
        assert info["rebased"].is_empty()

    def test_no_print_on_the_first_day_after_the_break_leaves_the_symbol_alone(self):
        old = prints("AAA", START, RAW).filter(pl.col("date_epoch") != BREAK - IST_LAG)
        _, info = R.repair(bars("AAA", START, CHARTED), NO_SPLITS, old)
        assert info["rebased"].is_empty()

    @pytest.mark.parametrize("side", ["last", "first"])
    def test_a_zero_price_beside_the_break_is_passed_over(self, side):
        """The nearest bar with a price stands in for it, so no factor is zero or infinite."""
        charted = list(CHARTED)
        charted[9 if side == "last" else 10] = 0.0
        breaks = R.scale_breaks(bars("AAA", START, charted), prints("AAA", START, RAW))
        assert breaks["raw_ratio"].to_list() == [0.5]

    def test_a_gap_that_splits_the_symbol_is_never_bridged(self):
        """Over a year apart the two sides are separate instruments."""
        df = pl.concat([bars("AAA", "1999-07-10", [100.0] * 5), bars("AAA", "2000-12-20", [54.0] * 5)])
        old = pl.concat([prints("AAA", "1999-07-10", [100.0] * 5), prints("AAA", "2000-12-20", [108.0] * 5)])
        assert R.scale_breaks(df, old).is_empty()

    def test_bars_before_an_earlier_gap_are_left_alone(self):
        """A ticker's older company is a separate instrument, so the factor isn't its own."""
        df = pl.concat([bars("AAA", "1997-03-03", [80.0] * 5), bars("AAA", START, CHARTED)])
        got, _ = R.repair(df, NO_SPLITS, prints("AAA", START, RAW))
        assert closes(got, "AAA~0") == [80.0] * 5
        assert closes(got, "AAA") == pytest.approx([50.0] * 10 + [54.0] * 10)

    @pytest.mark.parametrize("stray", [1, 4, 9])
    def test_stray_bars_right_after_the_break_give_no_factor(self, stray):
        charted = [100.0] * 10 + [40.0] * stray + [100.0] * 15
        got, info = R.repair(bars("AAA", START, charted), NO_SPLITS, prints("AAA", START, [100.0] * 30))
        assert info["rebased"].is_empty() and closes(got, "AAA") == [100.0] * 25

    def test_ten_sessions_with_a_print_are_compared(self):
        """Nine stray bars and a session with no print: the tenth print shows the stray scale."""
        charted = [100.0] * 10 + [50.0] * 10 + [100.0] * 10
        old = prints("AAA", START, [100.0] * 30).filter(pl.col("date_epoch") != BREAK + DAY - IST_LAG)
        assert R.scale_breaks(bars("AAA", START, charted), old).is_empty()

    @pytest.mark.parametrize("second,found", [(108.0, 1), (108.8, 0)])
    def test_a_repeated_print_counts_once_and_a_conflicting_one_gives_no_factor(self, second, found):
        old = pl.concat([prints("AAA", START, RAW), prints("AAA", "2000-01-03", [second])])
        for order in (old, old.reverse()):
            assert R.scale_breaks(bars("AAA", START, CHARTED), order).height == found

    def test_a_move_the_prints_made_too_is_no_stray(self):
        """A thin stock can double within days of the break; the ratio to its print stays the same."""
        move = [1.0, 1.7, 2.6] + [2.2] * 7
        charted, raw = [100.0] * 10 + [50.0 * m for m in move], [100.0] * 10 + [100.0 * m for m in move]
        breaks = R.scale_breaks(bars("AAA", START, charted), prints("AAA", START, raw))
        assert breaks["raw_ratio"].to_list() == [0.5]

    def test_the_prints_reach_back_to_the_oldest_last_bar_a_repair_can_use(self):
        """Its print is stamped the evening before, a year before the first bar after the break."""
        assert R.PRINTS_FROM <= BREAK - R.STITCH_GAP_DAYS * DAY - IST_LAG

    @pytest.mark.parametrize("factor,found", [(1 / 1.02, 1), (1.002, 0)])
    def test_a_small_factor_is_repaired_and_rounding_is_not(self, factor, found):
        charted = [100.0] * 10 + [100.0 * factor] * 10
        assert R.scale_breaks(bars("AAA", START, charted), prints("AAA", START, [100.0] * 20)).height == found

    def test_two_other_names_with_the_same_print_are_no_match(self):
        old = pl.concat([prints("OLD1", START, RAW), prints("OLD2", START, [100.0] * 10 + [54.0] * 10)])
        _, info = R.repair(bars("NEWNAME", START, CHARTED), NO_SPLITS, old)
        assert info["rebased"].is_empty()

    def test_its_own_name_wins_over_another_with_the_same_print(self):
        old = pl.concat([prints("AAA1", START, [100.0] * 10 + [54.0] * 10), prints("AAA", START, RAW)])
        _, info = R.repair(bars("AAA", START, CHARTED), NO_SPLITS, old)
        assert info["rebased"]["raw_ratio"].to_list() == [0.5]

    def test_a_calendar_split_on_each_side_of_the_break_is_applied_once(self):
        """PIDILITIND's shape: raw 2:1 splits before and after the break, and the break itself."""
        charted = [400.0] * 20 + [200.0] * 20 + [100.0] * 20 + [50.0] * 20
        raw = [400.0] * 20 + [200.0] * 20 + [200.0] * 20 + [100.0] * 20
        start = "1999-11-24"  # 40 bars before the break
        calendar = splits(("AAA", "1999-12-14", 2, 1), ("AAA", "2000-01-23", 2, 1))
        df, info = R.repair(bars("AAA", start, charted), calendar, prints("AAA", start, raw))
        assert closes(df, "AAA") == pytest.approx([50.0] * 80)
        assert info["events"].height == 2 and info["rebased"].height == 1

    def test_a_split_on_the_break_day_itself_is_not_taken_twice(self):
        """The print halves too, so the break is 1/5 and the 2:1 is the calendar's."""
        charted, raw = [100.0] * 10 + [10.0] * 10, [100.0] * 10 + [50.0] * 10
        df, info = R.repair(bars("AAA", START, charted), splits(("AAA", "2000-01-03", 2, 1)), prints("AAA", START, raw))
        assert closes(df, "AAA") == pytest.approx([10.0] * 20)
        assert info["rebased"]["raw_ratio"].to_list() == pytest.approx([0.2]) and info["events"].height == 1

    def test_the_summary_counts_rebased_symbols_only_when_prints_were_given(self):
        df = bars("AAA", START, CHARTED)
        assert R.summary(R.repair(df, NO_SPLITS, prints("AAA", START, RAW))[1])["rebased_symbols"] == 1
        assert "rebased_symbols" not in R.summary(R.repair(df, NO_SPLITS)[1])

    def test_batches_and_row_order_give_the_same_rows(self):
        names = ["AAA", "BBB", "CCC", "DDD"]
        df = pl.concat([bars(s, START, [c * (k + 1) for c in CHARTED]) for k, s in enumerate(names)])
        old = pl.concat([prints("OLD" + s, START, [c * (k + 1) for c in RAW]) for k, s in enumerate(names)])
        want, want_info = R.repair(df, NO_SPLITS, old)
        assert want_info["rebased"].height == 4
        for batches in (1, 2, 5):
            for seed in range(3):
                shuffled = df.sample(fraction=1.0, shuffle=True, seed=seed)
                got, info = R.repair_window(shuffled.lazy(), NO_SPLITS, pl.lit(True), batches=batches,
                                            prints=old.sample(fraction=1.0, shuffle=True, seed=seed))
                assert got.sort(KEY).equals(want.sort(KEY))
                assert info["rebased"].sort("symbol").equals(want_info["rebased"].sort("symbol"))

    def test_an_empty_table_with_prints_gives_an_empty_frame(self):
        got, info = R.repair_window(bars("AAA", START, CHARTED).clear().lazy(), NO_SPLITS, pl.lit(True),
                                    prints=prints("AAA", START, RAW))
        assert got.is_empty() and info["rebased"].is_empty()


def jump(ratio, symbol="AAA", start="2015-01-01", at=20, after=20):
    return bars(symbol, start, [100.0] * at + [100.0 * ratio] * after)  # the jump lands on 21 Jan 2015


class TestWiderMatch:

    @pytest.mark.parametrize("num,ratio", [(5, 0.18), (10, 0.115), (2, 0.6), (2, 0.41)])
    def test_a_split_on_a_day_the_stock_moved_a_lot_is_matched(self, num, ratio):
        assert events(jump(ratio), splits(("AAA", "2015-01-21", num, 1))) == [("AAA", "raw", 1 / num)]

    @pytest.mark.parametrize("num,ratio", [(2, 0.65), (2, 0.75), (3, 0.44)])
    def test_a_fall_too_far_from_the_split_is_not_matched(self, num, ratio):
        assert events(jump(ratio), splits(("AAA", "2015-01-21", num, 1))) == []

    @pytest.mark.parametrize("num,den,ratio", [(3, 2, 0.75), (5, 4, 0.7), (3, 2, 0.58)])
    def test_a_split_smaller_than_two_for_one_keeps_the_tight_match(self, num, den, ratio):
        """A crash can fall this far, so such a bar near a 3:2 or 5:4 is no proof the feed left it raw."""
        assert events(jump(ratio), splits(("AAA", "2015-01-21", num, den))) == []

    @pytest.mark.parametrize("ex_date,found", [("2015-01-28", 1), ("2015-01-29", 0), ("2015-01-16", 1), ("2015-01-15", 0)])
    def test_the_jump_can_come_seven_days_before_the_ex_date_and_five_after(self, ex_date, found):
        assert len(events(jump(0.5), splits(("AAA", ex_date, 2, 1)))) == found

    @pytest.mark.parametrize("ex_date,found", [("2015-01-26", 1), ("2015-01-27", 0)])
    def test_a_small_split_is_looked_for_only_five_days_back(self, ex_date, found):
        assert len(events(jump(0.8), splits(("AAA", ex_date, 5, 4)))) == found

    @pytest.mark.parametrize("dip,after", [(1, 20), (1, 1), (4, 20), (9, 20)])
    def test_a_fall_that_reverts_is_a_stray_price(self, dip, after):
        """The split is already adjusted. Taking the dip for it would halve the history and invent a gain."""
        df = bars("AAA", "2015-01-01", [100.0] * 20 + [41.0] * dip + [100.0] * after)
        assert events(df, splits(("AAA", "2015-01-21", 2, 1))) == []

    @pytest.mark.parametrize("halt,found", [(7, 1), (8, 0)])
    def test_a_fall_over_a_halt_is_not_matched(self, halt, found):
        """The feed adjusted the split, and the stock came back 40% lower on its own."""
        last = epoch("2015-01-21") - halt * DAY
        df = pl.concat([bars("AAA", datetime.fromtimestamp(last - 19 * DAY, timezone.utc).strftime("%Y-%m-%d"), [100.0] * 20),
                        bars("AAA", "2015-01-21", [60.0] * 20)])
        assert len(events(df, splits(("AAA", "2015-01-21", 2, 1)))) == found

    def test_a_split_the_stock_then_rallies_from_is_matched(self):
        """A 3:1 whose next bars trade 65% above the split's own level, still nearer it than the old price."""
        df = bars("AAA", "2015-01-01", [100.0] * 20 + [38.0] + [58.0] * 20)
        assert events(df, splits(("AAA", "2015-01-21", 3, 1))) == [("AAA", "raw", 1 / 3)]

    def test_a_fall_that_goes_back_above_the_old_price_is_a_stray_price(self):
        df = bars("AAA", "2015-01-01", [100.0] * 20 + [60.0] * 4 + [135.0] * 20)
        assert events(df, splits(("AAA", "2015-01-21", 2, 1))) == []

    def test_a_split_on_the_last_bar_is_matched(self):
        assert events(jump(0.41, after=1), splits(("AAA", "2015-01-21", 2, 1))) == [("AAA", "raw", 0.5)]

    def test_a_tight_match_wins_over_a_nearer_wide_one(self):
        """The 0.48 fall is 5 days before the ex-date. The exact 0.5, 7 days before it, is only in the wide window."""
        df = bars("AAA", "2015-01-01", [100.0] * 18 + [50.0] * 2 + [50.0 * 0.48] * 20)
        hit = R.detect_raw_events(df, splits(("AAA", "2015-01-26", 2, 1)))
        assert hit["jump_epoch"].to_list() == [epoch("2015-01-21")]

    def test_a_double_adjusted_split_keeps_the_tight_match(self):
        assert events(jump(2.0 * 1.15), splits(("AAA", "2015-01-21", 2, 1))) == []
        assert events(jump(2.0 * 1.05), splits(("AAA", "2015-01-21", 2, 1))) == [("AAA", "double", 2.0)]


class TestProvider:

    def fetch(self, monkeypatch, start, old):
        df = bars("AAA", START, CHARTED)

        def answer(sql, fmt):
            if "splits_calendar" in sql:
                return parquet_bytes(splits(("OTHER", "2015-01-21", 2, 1)))
            if "bhavcopy" in sql:
                return old if isinstance(old, bytes) else parquet_bytes(old)
            return parquet_bytes(df)
        sent = stub_queries(monkeypatch, answer)
        provider = NseChartingRepairedProvider()
        got = provider.fetch_ohlcv(["NSE"], None, epoch(start), epoch("2015-01-01"), 0)
        return got, provider, sent

    def test_a_run_that_reaches_back_past_the_break_reads_the_old_prints(self, monkeypatch):
        got, provider, sent = self.fetch(monkeypatch, "1999-06-01", prints("AAA", START, RAW))
        assert len(sent) == 3 and "nse.nse_bhavcopy_historical" in sent[2]
        assert closes(got, "AAA") == pytest.approx([50.0] * 10 + [54.0] * 10)
        assert R.summary(provider.info)["rebased_symbols"] == 1

    def test_a_later_run_sends_no_extra_query(self, monkeypatch):
        _, provider, sent = self.fetch(monkeypatch, "2010-01-01", None)
        assert len(sent) == 2 and "rebased" not in provider.info

    @pytest.mark.parametrize("answer", ["no bytes", "no rows", "not parquet", "no volume", "before only", "after only"])
    def test_old_prints_that_cant_be_used_end_the_run(self, monkeypatch, answer):
        old = prints("AAA", START, RAW)
        body = {"no bytes": b"", "no rows": parquet_bytes(old.clear()), "not parquet": b"<html>",
                "no volume": parquet_bytes(old.drop("volume")), "before only": parquet_bytes(old[:10]),
                "after only": parquet_bytes(old[10:])}[answer]
        with pytest.raises(errors.DataFetchError, match="old exchange prices"):
            self.fetch(monkeypatch, "1999-06-01", body)
