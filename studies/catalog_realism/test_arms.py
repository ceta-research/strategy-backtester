"""Arm specs: each arm changes only the keys it names, with int epochs, for the cases it covers."""
import os

import pytest

import arms
from engine import config_loader
from scripts.benchmark import cases

ALL = arms.CASES
SEVEN = ["eod_breakout", "eod_technical", "factor_composite", "low_pe", "momentum_cascade", "quality_dip_tiered",
         "trending_value"]
Y2011 = 1293840000  # pinned here on its own, not read from arms
DAY = arms.DAY


def fetch_start(cfg):
    return arms.fetch_start(cfg["static"])


@pytest.mark.parametrize("strategy", ALL)
def test_baseline_is_the_case_config_untouched(strategy):
    spec = arms.build(strategy, "B")
    assert spec.cfg == arms.base(strategy)
    assert spec.lag is None and not spec.next_open_patch and not spec.plain


@pytest.mark.parametrize("strategy", ALL)
def test_g1a_is_the_baseline_config_run_plain(strategy):
    spec = arms.build(strategy, "G1A")
    assert spec.cfg == arms.base(strategy) and spec.plain


@pytest.mark.parametrize("arm", ["W", "P"])
def test_window_arms_cover_every_strategy_that_fetches_before_2011(arm):
    assert set(arms.applicable(arm)) == set(ALL) - {"low_pe"}
    with pytest.raises(arms.NotApplicable):
        arms.build("low_pe", arm)


@pytest.mark.parametrize("strategy", sorted(set(ALL) - {"low_pe", "enhanced_breakout"}))
def test_w_fetches_from_2011_with_the_form_prefetch(strategy):
    base, w = arms.base(strategy), arms.build(strategy, "W").cfg
    assert fetch_start(w) == Y2011
    assert w["static"]["prefetch_days"] == base["static"]["prefetch_days"]
    assert isinstance(w["static"]["start_epoch"], int)


def test_w_extends_the_prefetch_where_the_form_prefetch_is_shorter_than_the_warm_up():
    w = arms.build("enhanced_breakout", "W").cfg["static"]
    assert (arms.fetch_start(w), w["prefetch_days"], w["end_epoch"]) == (Y2011, 1143, 1735689600)
    assert w["start_epoch"] == 1392595200  # 2014-02-17
    assert arms.changed_keys(arms.base("enhanced_breakout"), arms.build("enhanced_breakout", "W").cfg) == {
        "static.start_epoch", "static.prefetch_days"}


@pytest.mark.parametrize("strategy", sorted(set(ALL) - {"low_pe"}))
def test_p_starts_with_w_but_fetches_where_b_does(strategy):
    b, w, p = (arms.build(strategy, a).cfg for a in ("B", "W", "P"))
    assert p["static"]["start_epoch"] == w["static"]["start_epoch"]
    assert fetch_start(p) == fetch_start(b)
    assert isinstance(p["static"]["prefetch_days"], int)


def test_p_dates_for_eod_breakout():
    p = arms.build("eod_breakout", "P").cfg
    assert (p["static"]["start_epoch"], p["static"]["prefetch_days"]) == (1337040000, 1365)


@pytest.mark.parametrize("strategy", arms.applicable("WMIN"))
def test_wmin_fetches_from_2011_with_a_shorter_prefetch(strategy):
    w, m = arms.build(strategy, "W").cfg, arms.build(strategy, "WMIN").cfg
    assert fetch_start(m) == Y2011
    assert m["static"]["prefetch_days"] < w["static"]["prefetch_days"]


def test_wmin_skips_strategies_whose_warm_up_needs_the_full_prefetch():
    assert set(arms.applicable("WMIN")) == {"eod_breakout", "factor_composite", "momentum_cascade",
                                           "quality_dip_tiered", "trending_value"}


def test_enhanced_breakouts_warm_up_is_longer_than_its_form_prefetch():
    assert arms.WARMUP["enhanced_breakout"] == (756, 0)
    assert arms.wmin_prefetch("enhanced_breakout") == 1143 > arms.base("enhanced_breakout")["static"]["prefetch_days"]


def test_lag_arms_cover_the_three_fy_strategies_only():
    for arm, lag in (("L60", 60), ("L120", 120), ("L180", 180)):
        assert set(arms.applicable(arm)) == {"low_pe", "trending_value", "factor_composite"}
        spec = arms.build("low_pe", arm)
        assert spec.lag == lag and spec.cfg == arms.base("low_pe")


@pytest.mark.parametrize("strategy", ALL)
def test_x_turns_on_exits_first_only(strategy):
    spec = arms.build(strategy, "X")
    assert spec.cfg["simulation"]["exit_before_entry"] == [True]
    assert arms.changed_keys(arms.base(strategy), spec.cfg) == {"simulation.exit_before_entry"}


def test_n_uses_momentum_cascades_own_key_and_patches_five_others():
    mc = arms.build("momentum_cascade", "N")
    assert mc.cfg["exit"]["exit_fill"] == ["next_open"] and not mc.next_open_patch
    for s in ("low_pe", "factor_composite", "trending_value", "quality_dip_tiered", "enhanced_breakout"):
        spec = arms.build(s, "N")
        assert spec.next_open_patch and spec.cfg == arms.base(s)
    for s in ("eod_breakout", "eod_technical", "eod_technical_atsl"):
        with pytest.raises(arms.NotApplicable):
            arms.build(s, "N")


def test_all_together_composes_per_strategy():
    a = arms.build("factor_composite", "A")
    assert a.lag == 120 and a.next_open_patch
    assert fetch_start(a.cfg) == Y2011 and a.cfg["simulation"]["exit_before_entry"] == [True]
    lp = arms.build("low_pe", "A")
    assert lp.lag == 120 and lp.next_open_patch and lp.cfg["static"] == arms.base("low_pe")["static"]
    eb = arms.build("eod_breakout", "A")
    assert eb.lag is None and not eb.next_open_patch and fetch_start(eb.cfg) == Y2011
    mc = arms.build("momentum_cascade", "A")
    assert mc.cfg["exit"]["exit_fill"] == ["next_open"] and mc.lag is None
    assert arms.build("trending_value", "A60").lag == 60
    assert set(arms.applicable("A60")) == {"low_pe", "trending_value", "factor_composite"}
    en = arms.build("enhanced_breakout", "A")
    assert en.lag is None and en.next_open_patch and en.cfg["simulation"]["exit_before_entry"] == [True]
    assert en.cfg["static"] == arms.build("enhanced_breakout", "W").cfg["static"]
    ea = arms.build("eod_technical_atsl", "A")
    assert ea.lag is None and not ea.next_open_patch and fetch_start(ea.cfg) == Y2011
    assert ea.cfg["simulation"]["exit_before_entry"] == [True]


def test_comparators():
    assert arms.comparator("factor_composite", "A") == "W"
    assert arms.comparator("low_pe", "A") == "B"
    assert arms.comparator("low_pe", "A60") == "B"
    assert arms.comparator("eod_breakout", "NX") == "B"
    assert arms.comparator("enhanced_breakout", "A") == arms.comparator("eod_technical_atsl", "A") == "W"
    assert arms.comparator("enhanced_breakout", "RX") == "R"
    assert arms.comparator("low_pe", "AE") == arms.comparator("enhanced_breakout", "AE") == "A"
    assert arms.comparator("eod_breakout", "NOW") == "B"


@pytest.mark.parametrize("strategy", ALL)
def test_ae_is_as_window_alone_so_the_engine_supplies_its_fills_order_and_lag(strategy):
    a, ae = arms.build(strategy, "A"), arms.build(strategy, "AE")
    assert ae.lag is None and not ae.next_open_patch and not ae.plain
    assert ae.cfg["static"] == a.cfg["static"]
    assert arms.changed_keys(a.cfg, ae.cfg) <= {"simulation.exit_before_entry", "exit.exit_fill"}
    assert "exit_before_entry" not in ae.cfg["simulation"] and "exit_fill" not in ae.cfg["exit"]


@pytest.mark.parametrize("strategy", SEVEN)
def test_now_is_todays_form_default(strategy):
    now = arms.build(strategy, "NOW").cfg
    assert now == cases.load_base(strategy) and fetch_start(now) >= Y2011


@pytest.mark.parametrize("strategy,keys", [
    ("low_pe", {"simulation.exit_before_entry", "exit.exit_fill"}),
    ("momentum_cascade", {"simulation.exit_before_entry", "exit.exit_fill"}),
    ("enhanced_breakout", {"simulation.exit_before_entry", "exit.exit_fill"}),
    ("eod_breakout", {"simulation.exit_before_entry"}),
    ("eod_technical_atsl", {"simulation.exit_before_entry"}),
])
def test_bc_sets_the_old_fills_and_order_and_nothing_else(strategy, keys):
    bc = arms.build(strategy, "BC")
    assert arms.changed_keys(arms.base(strategy), bc.cfg) == arms.expected_keys(strategy, "BC") == keys
    assert bc.cfg["simulation"]["exit_before_entry"] == [False]
    assert bc.cfg["exit"].get("exit_fill", ["close"]) == ["close"] and bc.lag is None and not bc.next_open_patch


def test_now_skips_the_champions_and_pre_default_arms_are_named():
    assert set(arms.applicable("NOW")) == set(SEVEN)
    assert arms.PRE_DEFAULTS == {"L60", "L120", "L180", "X", "N", "NX", "A", "A60", "RX"}


@pytest.mark.parametrize("strategy", ALL)
def test_placebos_share_bs_fetch_and_move_one_thing(strategy):
    b = arms.base(strategy)
    pl7 = arms.build(strategy, "PL7").cfg
    assert fetch_start(pl7) == fetch_start(b)
    assert pl7["static"]["start_epoch"] == b["static"]["start_epoch"] + 7 * DAY
    plm = arms.build(strategy, "PLM").cfg
    assert arms.changed_keys(b, plm) == {"static.start_margin"}
    assert plm["static"]["start_margin"] == int(b["static"]["start_margin"] * 1.01)


@pytest.mark.parametrize("strategy", ALL)
@pytest.mark.parametrize("arm", arms.ARMS)
def test_every_arm_changes_only_its_expected_keys(strategy, arm):
    if strategy not in arms.applicable(arm):
        return
    spec = arms.build(strategy, arm)
    assert arms.changed_keys(arms.base(strategy), spec.cfg) == arms.expected_keys(strategy, arm)


@pytest.mark.parametrize("strategy,arm,keys", [
    ("eod_breakout", "W", {"static.start_epoch"}),
    ("enhanced_breakout", "A", {"static.start_epoch", "static.prefetch_days", "simulation.exit_before_entry"}),
    ("enhanced_breakout", "RX", {"static.data_provider", "simulation.exit_before_entry"}),
    ("momentum_cascade", "RX", {"static.data_provider", "simulation.exit_before_entry", "exit.exit_fill"}),
    ("enhanced_breakout", "END", {"static.end_epoch"}),
    ("low_pe", "NX", {"simulation.exit_before_entry"}),
    ("momentum_cascade", "NX", {"simulation.exit_before_entry", "exit.exit_fill"}),
    ("factor_composite", "A", {"static.start_epoch", "simulation.exit_before_entry"}),
    ("low_pe", "A60", {"simulation.exit_before_entry"}),
    ("trending_value", "L120", set()),
])
def test_expected_keys_are_written_out_not_recorded_by_build(strategy, arm, keys):
    assert arms.expected_keys(strategy, arm) == keys


def test_a_key_written_to_the_wrong_section_fails_the_check():
    cfg = arms.build("low_pe", "NX").cfg
    cfg["exit"]["exit_before_entry"] = cfg["simulation"].pop("exit_before_entry")
    assert arms.changed_keys(arms.base("low_pe"), cfg) != arms.expected_keys("low_pe", "NX")


def test_build_never_mutates_the_loaded_default():
    before = arms.base("quality_dip_tiered")
    arms.build("quality_dip_tiered", "A")
    assert arms.base("quality_dip_tiered") == before


def test_repaired_arm_switches_the_provider():
    assert arms.build("low_pe", "R").cfg["static"]["data_provider"] == "nse_charting_repaired"


# --- cases -----------------------------------------------------------------------------------------

def test_cases_are_the_seven_defaults_then_the_two_champions():
    assert arms.CASES == SEVEN + ["enhanced_breakout", "eod_technical_atsl"]


@pytest.mark.parametrize("case", SEVEN)
def test_a_default_is_the_one_measured_on_3_dec_which_differs_from_todays_in_its_window_alone(case):
    measured, today = arms.base(case), cases.load_base(case)
    assert arms.changed_keys(measured, today) == ({"static.start_epoch", "static.prefetch_days"}
                                                  if case != "low_pe" else set())
    assert measured["static"]["start_epoch"] == (1514764800 if case == "low_pe" else 1262304000)  # 2018, 2010


@pytest.mark.parametrize("case", sorted(arms.CHAMPIONS))
def test_a_champion_loads_its_yaml_from_strategies(case):
    path = os.path.join(arms.ROOT, arms.CHAMPIONS[case])
    assert path.startswith(os.path.join(arms.ROOT, "strategies") + os.sep)
    assert arms.base(case) == config_loader.read_config(path)


def test_strategy_types():
    assert {c: arms.strategy_type(c) for c in arms.CHAMPIONS} == {"enhanced_breakout": "enhanced_breakout",
                                                                  "eod_technical_atsl": "eod_technical"}
    assert all(arms.strategy_type(c) == c for c in SEVEN)


def test_the_adaptive_champion_is_the_catalog_default_plus_the_adaptive_stop():
    def loaded(case):
        return config_loader.sections(config_loader.build_config(arms.base(case)))
    atsl = loaded("eod_technical_atsl")
    assert arms.changed_keys(atsl, loaded("eod_technical")) == {"exit.tsl_tighten_after_pct", "exit.tsl_tight_pct"}
    assert (atsl["exit"]["tsl_tighten_after_pct"], atsl["exit"]["tsl_tight_pct"]) == ([30], [3])


def test_the_champions_skip_the_lag_arms():
    for arm in ("L60", "L120", "L180", "A60"):
        assert not set(arms.applicable(arm)) & set(arms.CHAMPIONS)


# --- RX and END ------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", ALL)
def test_rx_is_the_repaired_provider_with_the_tradeable_exit_order(case):
    spec, r = arms.build(case, "RX"), arms.build(case, "R")
    assert spec.cfg["static"]["data_provider"] == "nse_charting_repaired"
    assert spec.cfg["simulation"]["exit_before_entry"] == [True]
    assert spec.next_open_patch == (case in arms.PATCHED_NEXT_OPEN) and spec.lag is None
    assert spec.cfg["static"] == r.cfg["static"]


def test_rx_keeps_the_eod_strategies_own_next_open_fills():
    for case in ("eod_breakout", "eod_technical", "eod_technical_atsl"):
        assert not arms.build(case, "RX").next_open_patch
    assert arms.build("momentum_cascade", "RX").cfg["exit"]["exit_fill"] == ["next_open"]


def test_end_moves_only_enhanced_breakouts_end_to_the_catalog_end_date():
    assert arms.applicable("END") == ["enhanced_breakout"]
    assert all(arms.base(c)["static"]["end_epoch"] == arms.CATALOG_END for c in SEVEN)
    end = arms.build("enhanced_breakout", "END").cfg
    assert end["static"]["end_epoch"] == arms.CATALOG_END == 1773878400
    assert fetch_start(end) == fetch_start(arms.base("enhanced_breakout"))
