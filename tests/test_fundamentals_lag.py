"""The fundamentals report lag: static.fundamentals_lag_days, 120 by default, refused under 60, read by every screen.

A fiscal year's figures count from its period end plus the lag. NSE rows carry no usable filing date (the
period end stands in for it), and SEBI gives listed companies 60 days for audited annual results.
"""
import ast
import importlib
import os
import sys

import polars as pl
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from engine.config_loader import ConfigError, build_config  # noqa: E402
from engine.signals import base, factor_composite, low_pe, trending_value  # noqa: E402
from tests import synth  # noqa: E402

DAY = synth.DAY
REB = 1_600_000_000
FY = pl.DataFrame({
    "instrument": ["NSE:A", "NSE:A"], "period_epoch": [float(REB - 465 * DAY), float(REB - 100 * DAY)],
    "fiscal_year": [2018, 2019], "pe_ratio": [500.0, 6.0], "roe": [0.2, 0.3], "de_ratio": [0.5, 0.5],
    "market_cap": [2e10, 2e10], "net_income": [1e9, 2e9], "revenue": [1e10, 2e10], "total_debt": [1e9, 1e9],
    "total_assets": [1e10, 1e10], "equity": [5e9, 5e9], "gross_profit": [3e9, 4e9], "ebitda": [2e9, 2e9],
    "enterprise_value": [2e10, 2e10], "earnings_yield": [0.1, 0.1], "price_to_book": [2.0, 2.0]})
LATEST = FY.filter(pl.col("fiscal_year") == 2019)  # ended 100 days before the rebalance


def screens(lag):
    """What each screen sees at the rebalance when the newest year ended 100 days earlier."""
    return {
        "low_pe": low_pe.screen_at_date(FY, REB, {"NSE:A"}, 0, 100, 0, 10, 0, 5, lag_days=lag),
        "quality_screen": trending_value.quality_screen(LATEST, REB, {"NSE:A"}, 1, 0, lag_days=lag),
        "growth_rank": trending_value.growth_rank(FY, REB, {"NSE:A"}, 1, {"revenue": 0.5, "earnings": 0.5},
                                                  lag_days=lag),
        "factor_composite": list(factor_composite.compute_fundamental_scores(LATEST, REB, {"NSE:A"}, lag_days=lag)),
    }


def test_a_year_100_days_old_counts_at_lag_60():
    assert screens(60) == {"low_pe": ["NSE:A"], "quality_screen": {"NSE:A"}, "growth_rank": ["NSE:A"],
                           "factor_composite": ["NSE:A"]}


def test_a_year_100_days_old_is_unpublished_at_lag_120():
    assert screens(120) == {"low_pe": [], "quality_screen": set(), "growth_rank": [], "factor_composite": []}


def test_get_fundamental_at_takes_the_newest_row_the_lag_allows():
    fund = {"A": [{"epoch": REB - 465 * DAY, "pe": 500.0}, {"epoch": REB - 100 * DAY, "pe": 6.0}]}
    assert base.get_fundamental_at(fund, "A", REB, lag_days=60)["pe"] == 6.0
    assert base.get_fundamental_at(fund, "A", REB, lag_days=120)["pe"] == 500.0
    filter_at = lambda lag: base.passes_fundamental_filter(fund, "A", REB, 0, 100, 0, "skip", lag_days=lag)
    assert filter_at(60) and not filter_at(120)


def test_the_default_is_120_days():
    assert build_config({})["static_config"]["fundamentals_lag_days"] == 120


def test_60_days_loads():
    assert build_config({"static": {"fundamentals_lag_days": 60}})["static_config"]["fundamentals_lag_days"] == 60


@pytest.mark.parametrize("strategy,screen", [
    ("low_pe", "screen_at_date"), ("trending_value", "quality_screen"), ("trending_value", "growth_rank"),
    ("factor_composite", "compute_fundamental_scores"), ("enhanced_breakout", "passes_fundamental_filter"),
])
def test_each_generator_hands_its_configs_lag_to_its_screens(strategy, screen, monkeypatch):
    synth.serve_fundamentals(monkeypatch)
    module, seen = importlib.import_module(f"engine.signals.{strategy}"), []
    real = getattr(module, screen)

    def spy(*args, lag_days, **kw):
        seen.append(lag_days)
        return real(*args, lag_days=lag_days, **kw)

    monkeypatch.setattr(module, screen, spy)
    cfg = synth.default_config(strategy)
    cfg["static"]["fundamentals_lag_days"] = 77
    if strategy == "enhanced_breakout":  # its champion reads no fundamentals; a ROE floor makes it
        cfg["entry"]["roe_threshold"] = [5]
        monkeypatch.setattr(module, "fetch_fundamentals", lambda exchanges: {
            s: [{"epoch": synth.day(-275), "roe": 20.0, "de": 0.5, "pe": 5.0}] for s in synth.SYMBOLS})
    synth.generate(cfg, synth.bars())
    assert seen and set(seen) == {77}


def _is_lag_call(node):
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "fundamentals_lag"


def test_every_generator_passes_the_configs_lag():
    """Source check, for the generators the test above can't run on synthetic bars (earnings_dip,
    forced_selling_dip, momentum_dip_quality): every lag_days= argument a generator passes is
    fundamentals_lag(...) or a name assigned in that file, only from it."""
    signals = os.path.join(ROOT, "engine", "signals")
    passed, bad = set(), []
    for name in sorted(os.listdir(signals)):
        if not name.endswith(".py") or name == "base.py":
            continue
        tree = ast.parse(open(os.path.join(signals, name)).read())
        assigned = [(t.id, n.value) for n in ast.walk(tree) if isinstance(n, ast.Assign)
                    for t in n.targets if isinstance(t, ast.Name)]
        for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
            for kw in (k for k in call.keywords if k.arg == "lag_days"):
                v = kw.value
                values = [value for target, value in assigned if isinstance(v, ast.Name) and target == v.id]
                ok = _is_lag_call(v) or bool(values) and all(map(_is_lag_call, values))
                (passed.add(name) if ok else bad.append(f"{name}:{kw.value.lineno}"))
    assert not bad
    assert {"earnings_dip.py", "forced_selling_dip.py", "momentum_dip_quality.py", "enhanced_breakout.py",
            "low_pe.py", "factor_composite.py", "trending_value.py"} <= passed


@pytest.mark.parametrize("lag", [59, 0, -1, "120", True, None, float("nan"), float("inf")])
def test_a_lag_under_60_or_not_a_number_is_refused(lag):
    with pytest.raises(ConfigError) as e:
        build_config({"static": {"fundamentals_lag_days": lag}})
    assert e.value.field == "static.fundamentals_lag_days"
