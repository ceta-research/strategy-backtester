"""Inspect the saved universe on decision dates, including dates without trades."""

import polars as pl
import pytest

from engine import rule_signals
from tests.api_stub import parquet_bytes, stub_queries
from tests.rule_bars import cash_rule, epoch, frame, request, weekdays
from tests.test_python_pipeline import RECORDER, request as python_request, seen, small_market
from tests.test_rule_decision import asset, branch, cash, compare, pick
from tests.test_rule_pipeline import detail, market, run_rule  # noqa: F401 (fixtures)


def test_exchange_history_keeps_a_delisted_stock_without_announcing_a_future_listing(market, run_rule):
    mon, tue, wed, thu = weekdays("2025-03-03", 4)
    market(frame({
        "OLD": [(mon, 50, 50), (tue, 51, 51)],  # delisted before Wednesday
        "STAY": [(at, 30, 30) for at in (mon, tue, wed, thu)],
        "NEW": [(wed, 40, 40), (thu, 41, 41)],
    }).reverse())
    rule = cash_rule(signals={"mom": {"indicator": "close"}}, allocation=pick(1))
    result = detail(run_rule(request(rule, "2025-03-03", "2025-03-06")))
    before = {"eligible": ["NSE:OLD", "NSE:STAY"], "excluded": []}
    after = {"eligible": ["NSE:NEW", "NSE:STAY"],
             "excluded": [{"reason": "missing_close", "instruments": ["NSE:OLD"]}]}
    assert result["universe"] == {"2025-03-03": before, "2025-03-04": before, "2025-03-05": after, "2025-03-06": after}
    assert {t["symbol"] for t in result["trades"]} == {"NSE:OLD", "NSE:NEW"}
    short = detail(run_rule(request(rule, "2025-03-03", "2025-03-04"), "short"))
    assert short["universe"] == {"2025-03-03": before, "2025-03-04": before}


def test_exchange_counts_warmup_and_unpriced_listings_but_ignores_stray_bars(market, run_rule):
    fri, mon, tue = weekdays("2025-02-28", 3)
    market(frame({
        "OLD": [(fri, 50, 50)],
        "STRAY": [(epoch("2025-03-02"), 30, 30)],  # Sunday
        "NEW": [(mon, 40, None), (tue, 41, 41)],
    }, exchange="US"))
    rule = cash_rule(universe={"exchange": "NYSE"})
    assert detail(run_rule(request(rule, "2025-03-03", "2025-03-04")))["universe"] == {
        "2025-03-03": {"eligible": [],
                       "excluded": [{"reason": "missing_close", "instruments": ["US:NEW", "US:OLD"]}]},
        "2025-03-04": {"eligible": ["US:NEW"],
                       "excluded": [{"reason": "missing_close", "instruments": ["US:OLD"]}]},
    }


def test_explicit_us_symbols_can_include_a_delisted_name_absent_from_the_current_profile(monkeypatch, run_rule):
    mon, tue = weekdays("2025-03-03", 2)
    bars = frame({"OLD": [(mon, 20, 20)], "STAY": [(mon, 10, 10), (tue, 10, 10)]}, "US")
    sessions = pl.DataFrame({"epoch": [mon, tue], "n": [100, 100]})

    def answer(sql, fmt):
        if "COUNT(*)" in sql:
            return parquet_bytes(sessions)
        assert "fmp.stock_eod" in sql and "fmp.profile" not in sql
        return parquet_bytes(bars.drop("exchange", "instrument"))

    stub_queries(monkeypatch, answer)
    rule = cash_rule(universe={"exchange": "NYSE", "symbols": ["OLD", "STAY"]},
                     signals={"mom": {"indicator": "close"}}, allocation=pick(1))
    result = detail(run_rule(request(rule, "2025-03-03", "2025-03-04")))
    assert result["universe"]["2025-03-03"]["eligible"] == ["US:OLD", "US:STAY"]
    assert result["universe"]["2025-03-04"]["excluded"] == [{"reason": "missing_close", "instruments": ["US:OLD"]}]
    assert result["trades"][0]["symbol"] == "US:OLD"


def test_first_failed_or_unknown_filter_explains_each_exclusion_before_ranking(market, run_rule):
    mon, tue, wed = weekdays("2025-03-03", 3)
    market(frame({
        "WIN": [(at, 80, 80) for at in (mon, tue, wed)],
        "NEXT": [(at, 70, 70) for at in (mon, tue, wed)],
        "LOW": [(tue, 9, 9), (wed, 9, 9)],
        "THIN": [(at, 60, 60, 1) for at in (mon, tue, wed)],
        "IPO": [(tue, 90, 90), (wed, 95, 95)],
        "INDEX": [(at, 10, 10) for at in (mon, tue, wed)],
    }))
    filters = [compare({"signal": "mom"}, "gt", {"signal": "mom", "symbol": "INDEX"}),
               compare({"signal": "turnover"}, "gte", 1000)]
    rule = cash_rule(universe={"exchange": "NSE", "symbols": ["WIN", "LOW", "THIN", "NEXT", "IPO", "ABSENT"],
                               "filters": filters},
                     signals={"mom": {"indicator": "close"}, "turnover": {"indicator": "average_turnover", "lookback": 2}},
                     allocation=pick(1))
    result = run_rule(request(rule, "2025-03-04", "2025-03-05"))
    history = detail(result)["universe"]
    assert history["2025-03-04"] == {
        "eligible": ["NSE:NEXT", "NSE:WIN"],
        "excluded": [
            {"reason": "filter_failed", "filter_index": 0, "instruments": ["NSE:LOW"]},
            {"reason": "filter_failed", "filter_index": 1, "instruments": ["NSE:THIN"]},
            {"reason": "filter_unknown", "filter_index": 1, "instruments": ["NSE:IPO"]},
            {"reason": "missing_close", "instruments": ["NSE:ABSENT"]},
        ]}
    assert history["2025-03-05"]["eligible"] == ["NSE:IPO", "NSE:NEXT", "NSE:WIN"]
    thin = next(group for group in history["2025-03-04"]["excluded"] if "NSE:THIN" in group["instruments"])
    assert result["provenance"]["config"]["rule"]["universe"]["filters"][thin["filter_index"]] == filters[1]
    assert {t["symbol"] for t in detail(result)["trades"]} == {"NSE:WIN", "NSE:IPO"}


def test_membership_survives_an_undecided_branch_and_an_unfilled_last_decision(market, run_rule):
    days = weekdays("2025-03-03", 3)
    market(frame({"A": [(at, 20, 20) for at in days], "B": [(at, 5, 5) for at in days],
                  "REF": [(at, 1, 1) for at in days]}, exchange="US"), listed=["A", "B"])
    rule = cash_rule(universe={"exchange": "NYSE", "filters": [compare({"signal": "price"}, "gt", 10)]},
                     signals={"price": {"indicator": "close"}, "avg": {"indicator": "sma", "lookback": 2}},
                     allocation=branch(compare({"signal": "avg", "symbol": "REF"}, "gt", 0), cash(), cash("other")),
                     rebalance={"frequency": "daily", "execution": "next_open"})
    result = run_rule(request(rule, "2025-03-03", "2025-03-05"))
    assert result["meta"]["rule"]["rebalances"] == {"due": 3, "made": 1, "undecided": ["2025-03-03"]}
    assert detail(result)["universe"] == dict.fromkeys(["2025-03-03", "2025-03-04", "2025-03-05"], {
        "eligible": ["US:A"], "excluded": [{"reason": "filter_failed", "filter_index": 0, "instruments": ["US:B"]}]})


@pytest.mark.parametrize("close", [None, 0.0, -1.0, float("nan"), float("inf")])
def test_an_unusable_close_prevents_selection_even_when_a_named_reading_carries(close, market, run_rule):
    mon, tue, wed = weekdays("2025-03-03", 3)
    market(frame({"A": [(mon, 10, 10), (tue, 10, close), (wed, 10, 10)], "B": [(at, 20, 20) for at in (mon, tue, wed)]}))
    rule = cash_rule(universe={"exchange": "NSE", "filters": [compare({"signal": "mom", "symbol": "A"}, "gt", 1)]},
                     signals={"mom": {"indicator": "close"}}, allocation=pick())
    history = detail(run_rule(request(rule, "2025-03-04", "2025-03-05")))["universe"]
    assert history["2025-03-04"] == {"eligible": ["NSE:B"],
                                     "excluded": [{"reason": "missing_close", "instruments": ["NSE:A"]}]}
    assert history["2025-03-05"] == {"eligible": ["NSE:A", "NSE:B"], "excluded": []}


def test_python_membership_matches_observations_through_carry_expiry_and_reentry(market, run_rule, seen):
    days = weekdays("2025-03-03", 8)
    market(small_market().filter((pl.col("symbol") != "AAA") | pl.col("date_epoch").is_in([days[0], days[-1]])))
    cfg = python_request(RECORDER, "2025-03-04", "2025-03-12", symbols=["ZZZ", "BBB", "AAA"])
    history = detail(run_rule(cfg))["universe"]
    assert len(history) == len(seen) == 7
    for snapshot, inputs in zip(history.values(), seen):
        assert snapshot["eligible"] == [o.instrument for o in inputs.observations]
    for date, snapshot in history.items():
        missing = ["US:AAA", "US:ZZZ"] if date == "2025-03-11" else ["US:ZZZ"]
        assert snapshot["excluded"] == [{"reason": "no_recent_close", "instruments": missing}]


def test_weekly_universe_remembers_listings_seen_only_between_decisions(market, run_rule):
    days = weekdays("2025-03-03", 8)
    brief = frame({"BRIEF": [(days[1], 10, 10)]}, exchange="US")
    market(pl.concat([small_market(), brief]))
    schedule = {"frequency": "weekly", "on": "monday", "execution": "close"}
    rule = cash_rule(universe={"exchange": "NYSE"}, rebalance=schedule)
    assert detail(run_rule(request(rule, "2025-03-03", "2025-03-12")))["universe"] == {
        "2025-03-03": {"eligible": ["US:AAA", "US:BBB"], "excluded": []},
        "2025-03-10": {"eligible": ["US:AAA", "US:BBB", "US:CCC"],
                       "excluded": [{"reason": "missing_close", "instruments": ["US:BRIEF"]}]}}


def test_only_named_symbols_need_indicators_when_a_rule_never_screens_or_ranks(market, run_rule, monkeypatch):
    market(small_market())
    computed = set()
    original = rule_signals.signal_rows

    def observe(bars, *args, **kwargs):
        computed.update(bars["symbol"])
        return original(bars, *args, **kwargs)

    monkeypatch.setattr(rule_signals, "signal_rows", observe)
    condition = compare({"signal": "avg", "symbol": "AAA"}, "gt", 0)
    rule = cash_rule(universe={"exchange": "NYSE"}, signals={"avg": {"indicator": "sma", "lookback": 2}},
                     allocation=branch(condition, asset("AAA"), cash()))
    result = detail(run_rule(request(rule, "2025-03-03", "2025-03-12")))
    assert result["universe"]["2025-03-12"]["eligible"] == ["US:AAA", "US:BBB", "US:CCC"]
    assert computed == {"AAA"}
