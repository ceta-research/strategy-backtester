"""Arm specs: each arm changes only the keys it names, with int epochs, for the strategies it covers."""
import pytest

import arms
from scripts.benchmark.cases import load_base

ALL = arms.STRATEGIES
Y2011 = 1293840000  # pinned here on its own, not read from arms
DAY = arms.DAY


def fetch_start(cfg):
    return arms.fetch_start(cfg["static"])


@pytest.mark.parametrize("strategy", ALL)
def test_baseline_is_the_form_default_untouched(strategy):
    spec = arms.build(strategy, "B")
    assert spec.cfg == load_base(strategy)
    assert spec.lag is None and not spec.next_open_patch and not spec.plain


@pytest.mark.parametrize("strategy", ALL)
def test_g1a_is_the_baseline_config_run_plain(strategy):
    spec = arms.build(strategy, "G1A")
    assert spec.cfg == load_base(strategy) and spec.plain


@pytest.mark.parametrize("arm", ["W", "P"])
def test_window_arms_cover_every_strategy_that_fetches_before_2011(arm):
    assert set(arms.applicable(arm)) == set(ALL) - {"low_pe"}
    with pytest.raises(arms.NotApplicable):
        arms.build("low_pe", arm)


@pytest.mark.parametrize("strategy", sorted(set(ALL) - {"low_pe"}))
def test_w_fetches_from_2011_with_the_form_prefetch(strategy):
    base, w = load_base(strategy), arms.build(strategy, "W").cfg
    assert fetch_start(w) == Y2011
    assert w["static"]["prefetch_days"] == base["static"]["prefetch_days"]
    assert isinstance(w["static"]["start_epoch"], int)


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


def test_lag_arms_cover_the_three_fy_strategies_only():
    for arm, lag in (("L60", 60), ("L120", 120), ("L180", 180)):
        assert set(arms.applicable(arm)) == {"low_pe", "trending_value", "factor_composite"}
        spec = arms.build("low_pe", arm)
        assert spec.lag == lag and spec.cfg == load_base("low_pe")


@pytest.mark.parametrize("strategy", ALL)
def test_x_turns_on_exits_first_only(strategy):
    spec = arms.build(strategy, "X")
    assert spec.cfg["simulation"]["exit_before_entry"] == [True]
    assert arms.changed_keys(load_base(strategy), spec.cfg) == {"simulation.exit_before_entry"}


def test_n_uses_momentum_cascades_own_key_and_patches_four_others():
    mc = arms.build("momentum_cascade", "N")
    assert mc.cfg["exit"]["exit_fill"] == ["next_open"] and not mc.next_open_patch
    for s in ("low_pe", "factor_composite", "trending_value", "quality_dip_tiered"):
        spec = arms.build(s, "N")
        assert spec.next_open_patch and spec.cfg == load_base(s)
    for s in ("eod_breakout", "eod_technical"):
        with pytest.raises(arms.NotApplicable):
            arms.build(s, "N")


def test_all_together_composes_per_strategy():
    a = arms.build("factor_composite", "A")
    assert a.lag == 120 and a.next_open_patch
    assert fetch_start(a.cfg) == Y2011 and a.cfg["simulation"]["exit_before_entry"] == [True]
    lp = arms.build("low_pe", "A")
    assert lp.lag == 120 and lp.next_open_patch and lp.cfg["static"] == load_base("low_pe")["static"]
    eb = arms.build("eod_breakout", "A")
    assert eb.lag is None and not eb.next_open_patch and fetch_start(eb.cfg) == Y2011
    mc = arms.build("momentum_cascade", "A")
    assert mc.cfg["exit"]["exit_fill"] == ["next_open"] and mc.lag is None
    assert arms.build("trending_value", "A60").lag == 60
    assert set(arms.applicable("A60")) == {"low_pe", "trending_value", "factor_composite"}


def test_comparators():
    assert arms.comparator("factor_composite", "A") == "W"
    assert arms.comparator("low_pe", "A") == "B"
    assert arms.comparator("low_pe", "A60") == "B"
    assert arms.comparator("eod_breakout", "NX") == "B"


@pytest.mark.parametrize("strategy", ALL)
def test_placebos_share_bs_fetch_and_move_one_thing(strategy):
    b = load_base(strategy)
    pl7 = arms.build(strategy, "PL7").cfg
    assert fetch_start(pl7) == fetch_start(b)
    assert pl7["static"]["start_epoch"] == b["static"]["start_epoch"] + 7 * DAY
    plm = arms.build(strategy, "PLM").cfg
    assert arms.changed_keys(b, plm) == {"static.start_margin"}
    assert plm["static"]["start_margin"] == int(b["static"]["start_margin"] * 1.01)


@pytest.mark.parametrize("strategy", ALL)
@pytest.mark.parametrize("arm", arms.ARMS)
def test_every_arm_changes_only_the_keys_its_spec_names(strategy, arm):
    if strategy not in arms.applicable(arm):
        return
    spec = arms.build(strategy, arm)
    assert arms.changed_keys(load_base(strategy), spec.cfg) == arms.expected_keys(strategy, arm)


@pytest.mark.parametrize("strategy,arm,keys", [
    ("eod_breakout", "W", {"static.start_epoch"}),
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
    assert arms.changed_keys(load_base("low_pe"), cfg) != arms.expected_keys("low_pe", "NX")


def test_build_never_mutates_the_loaded_default():
    before = load_base("quality_dip_tiered")
    arms.build("quality_dip_tiered", "A")
    assert load_base("quality_dip_tiered") == before


def test_repaired_arm_switches_the_provider():
    assert arms.build("low_pe", "R").cfg["static"]["data_provider"] == "nse_charting_repaired"
