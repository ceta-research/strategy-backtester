"""The study-time variants: the next-open stop fill patches and the fundamentals lag."""
import copy

import polars as pl
import pytest

import harness
import oracle
import patches
import synth
from engine.signals import base
from engine.signals import factor_composite, low_pe, trending_value
from scripts.benchmark.cases import load_base

D = synth.day
# Planted drops. Quarterly rebalances fall on days 365, 456, 547 and 639; monthly ones on the 1st.
CRASHES = {
    ("S0", 400): 0.85,  # low_pe: a 10% stop mid-quarter
    ("S1", 456): 0.85,  # low_pe: a stop on the cohort's own exit day (1 Apr)
    ("S2", 410): 0.6,   # factor_composite: a 30% stop mid-month
    ("S3", 486): 0.6,   # factor_composite: a stop on the cohort's exit day (1 May)
    ("S4", 500): 0.7,   # trending_value: a 20% trailing stop mid-quarter
    ("S5", 547): 0.7,   # trending_value: a trailing stop on a rebalance day (1 Jul)
    ("S6", 700): 0.7,   # trending_value: a trailing stop in the walk after the last rebalance
    ("S0", 650): 0.85,  # quality_dip_tiered: drops after recoveries
    ("S1", 620): 0.85,
}


def cfg_for(strategy, **section_values):
    cfg = load_base(strategy)
    cfg["static"].update(start_epoch=D(365), end_epoch=D(729), prefetch_days=365)
    if strategy == "quality_dip_tiered":
        cfg["static"].update(start_epoch=D(520), prefetch_days=520)
        cfg["entry"]["regime_sma_period"] = [0]
        cfg["exit"]["max_hold_days"] = [40]  # the 504-day default can't end inside this window
    if strategy == "low_pe":
        cfg["entry"].update(min_stocks=[1], max_stocks=[7])
    if strategy == "trending_value":
        cfg["exit"]["min_hold_days"] = [30]
    for dotted, value in section_values.items():
        section, key = dotted.split("__")
        cfg[section][key] = value
    return cfg


@pytest.fixture
def data(monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    return synth.bars(CRASHES)


def orders(strategy, cfg, df, tmp_path, patched):
    if patched:
        with patches.next_open(strategy):
            return harness.run_config(cfg, synth.Provider(df), tmp_path)[1]["orders"]
    return harness.run_config(cfg, synth.Provider(df), tmp_path)[1]["orders"]


def exit_of(df_orders, symbol, entry_after, entry_before):
    rows = df_orders.filter((pl.col("instrument") == f"NSE:{symbol}") & (pl.col("entry_epoch") > entry_after)
                            & (pl.col("entry_epoch") < entry_before))
    assert rows.height == 1, rows
    return rows["exit_epoch"][0], rows["exit_price"][0]


def close_on(df, symbol, i):
    return df.filter((pl.col("symbol") == symbol) & (pl.col("date_epoch") == D(i)))["close"][0]


def open_on(df, symbol, i):
    return df.filter((pl.col("symbol") == symbol) & (pl.col("date_epoch") == D(i)))["open"][0]


# --- applying ------------------------------------------------------------------------------------

@pytest.mark.parametrize("strategy", sorted(patches.SNIPPETS))
def test_each_patch_applies_and_the_registry_comes_back(strategy):
    before = dict(base._STRATEGY_REGISTRY)
    with patches.next_open(strategy) as mod:
        gen_cls = base._STRATEGY_REGISTRY[strategy]
        assert gen_cls.__module__ == mod.__name__ != before[strategy].__module__
    assert base._STRATEGY_REGISTRY == before


def test_apply_refuses_a_missing_or_doubled_snippet():
    with pytest.raises(patches.PatchError):
        patches.apply("a b c", [("x", "zz", "yy")])
    with pytest.raises(patches.PatchError):
        patches.apply("a b a", [("x", "a", "y")])
    assert patches.apply("a b c", [("x", "b", "y")]) == "a y c"


def test_source_hashes_name_the_engine_files():
    hashes = patches.source_hashes()
    assert set(hashes) == set(patches.SNIPPETS) and all(len(h) == 64 for h in hashes.values())


# --- next-open behaviour -------------------------------------------------------------------------

@pytest.mark.parametrize("strategy", sorted(patches.SNIPPETS))
def test_patched_orders_differ_only_by_close_triggered_exits_moved_one_bar(strategy, data, tmp_path):
    cfg = cfg_for(strategy)
    before = orders(strategy, cfg, data, tmp_path / "a", patched=False)
    after = orders(strategy, cfg, data, tmp_path / "b", patched=True)
    diff = oracle.compare(before, after, data)
    assert diff["other"] == diff["only_base"] == diff["only_new"] == 0, diff
    assert diff["moved"] > 0


def test_low_pe_stop_mid_quarter_fills_next_open_and_exit_day_stop_keeps_close(data, tmp_path):
    cfg = cfg_for("low_pe")
    before = orders("low_pe", cfg, data, tmp_path / "a", patched=False)
    after = orders("low_pe", cfg, data, tmp_path / "b", patched=True)
    assert exit_of(before, "S0", D(365), D(456)) == (D(400), close_on(data, "S0", 400))
    assert exit_of(after, "S0", D(365), D(456)) == (D(401), open_on(data, "S0", 401))
    assert exit_of(before, "S1", D(365), D(456)) == exit_of(after, "S1", D(365), D(456)) == (
        D(456), close_on(data, "S1", 456))


def test_factor_composite_stop_mid_month_moves_and_exit_day_stop_stays(data, tmp_path):
    cfg = cfg_for("factor_composite")
    after = orders("factor_composite", cfg, data, tmp_path / "b", patched=True)
    assert exit_of(after, "S2", D(396), D(425)) == (D(411), open_on(data, "S2", 411))
    assert exit_of(after, "S3", D(456), D(486)) == (D(486), close_on(data, "S3", 486))


def test_trending_value_rebalance_day_stop_stays_and_final_walk_stop_moves(data, tmp_path):
    cfg = cfg_for("trending_value")
    before = orders("trending_value", cfg, data, tmp_path / "a", patched=False)
    after = orders("trending_value", cfg, data, tmp_path / "b", patched=True)
    s4 = after.filter(pl.col("instrument") == "NSE:S4")
    assert (D(501), open_on(data, "S4", 501)) in list(zip(s4["exit_epoch"], s4["exit_price"]))
    s5_before = before.filter(pl.col("instrument") == "NSE:S5").sort("entry_epoch")
    s5_after = after.filter(pl.col("instrument") == "NSE:S5").sort("entry_epoch")
    assert D(547) in s5_before["exit_epoch"].to_list() and s5_before.equals(s5_after)
    s6 = after.filter(pl.col("instrument") == "NSE:S6")
    assert (D(701), open_on(data, "S6", 701)) in list(zip(s6["exit_epoch"], s6["exit_price"]))


def test_quality_dip_tiered_moves_max_hold_exits_too(data, tmp_path):
    cfg = cfg_for("quality_dip_tiered")
    before = orders("quality_dip_tiered", cfg, data, tmp_path / "a", patched=False)
    after = orders("quality_dip_tiered", cfg, data, tmp_path / "b", patched=True)
    diff = oracle.compare(before, after, data)
    held = before.filter(pl.col("exit_epoch") - pl.col("entry_epoch") >= 40 * synth.DAY)
    assert held.height > 0 and diff["moved"] >= held.height and diff["other"] == 0


# --- lag -----------------------------------------------------------------------------------------

REB = D(400)
ROW_AT_50_DAYS = pl.DataFrame({
    "instrument": ["NSE:S0", "NSE:S0"], "period_epoch": [float(REB - 415 * synth.DAY), float(REB - 50 * synth.DAY)],
    "fiscal_year": [2018, 2019], "pe_ratio": [500.0, 6.0], "roe": [0.2, 0.3], "de_ratio": [0.5, 0.5],
    "market_cap": [2e10, 2e10], "net_income": [1e9, 2e9], "revenue": [1e10, 2e10], "total_debt": [1e9, 1e9],
    "total_assets": [1e10, 1e10], "equity": [5e9, 5e9], "gross_profit": [3e9, 4e9], "ebitda": [2e9, 2e9],
    "enterprise_value": [2e10, 2e10], "earnings_yield": [0.1, 0.1], "price_to_book": [2.0, 2.0]})


def newest_period_seen(lag):
    with patches.lag(lag):
        lp = low_pe.screen_at_date(ROW_AT_50_DAYS, REB, {"NSE:S0"}, 0, 100, 0, 10, 0, 5)
        tv = trending_value.quality_screen(ROW_AT_50_DAYS.filter(pl.col("fiscal_year") == 2019), REB, {"NSE:S0"}, 1, 0)
        fc = factor_composite.compute_fundamental_scores(ROW_AT_50_DAYS.filter(pl.col("fiscal_year") == 2019),
                                                         REB, {"NSE:S0"})
        gr = trending_value.growth_rank(ROW_AT_50_DAYS, REB, {"NSE:S0"}, 1, {"revenue": 0.5, "earnings": 0.5})
    return lp, tv, fc, gr


def test_a_row_50_days_after_period_end_is_in_at_lag_45_and_out_at_60():
    lp, tv, fc, gr = newest_period_seen(45)
    assert lp == ["NSE:S0"] and tv == {"NSE:S0"} and "NSE:S0" in fc and gr == ["NSE:S0"]
    lp, tv, fc, gr = newest_period_seen(60)
    assert lp == [] and tv == set() and fc == {} and gr == []  # only the 2018 row is left, and it fails


def test_lag_restores_every_binding():
    before = (low_pe.FILING_LAG_DAYS, trending_value.FILING_LAG_DAYS, factor_composite.FILING_LAG_DAYS)
    with patches.lag(120):
        assert patches.lag_in_effect("low_pe") == {"generate_orders": 120, "screen_at_date": 120}
    assert (low_pe.FILING_LAG_DAYS, trending_value.FILING_LAG_DAYS, factor_composite.FILING_LAG_DAYS) == before


def test_lag_reaches_a_patched_copy():
    with patches.next_open("low_pe") as mod, patches.lag(120, extra=[mod]):
        assert set(patches.lag_in_effect("low_pe").values()) == {120}
    with patches.next_open("trending_value") as mod, patches.lag(60, extra=[mod]):
        assert set(patches.lag_in_effect("trending_value").values()) == {60}


def test_lag_in_effect_reads_the_registered_generator():
    with patches.next_open("factor_composite") as mod:
        with patches.lag(180):
            assert set(patches.lag_in_effect("factor_composite").values()) == {45}  # the copy's own binding
        with patches.lag(180, extra=[mod]):
            assert set(patches.lag_in_effect("factor_composite").values()) == {180}
