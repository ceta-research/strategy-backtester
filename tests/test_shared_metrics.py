"""Known values for the three metrics other repos install, and their old import path."""

import pytest

from lib import metrics

APPROX = {"rel": 1e-12, "abs": 1e-12}


@pytest.mark.parametrize("name", ["compute_annual_returns", "compute_drawdown_series", "compute_rolling_cagr"])
def test_lib_metrics_gives_the_same_function(name):
    from lib import ceta_backtest_metrics as shared

    assert getattr(metrics, name) is getattr(shared, name)


@pytest.mark.parametrize("values, expected", [
    ([], []),
    ([1.0], [0.0]),
    ([1.0, 1.25, 1.0, 1.5], [0.0, 0.0, -0.2, 0.0]),
    ([2.0, 0.0], [0.0, -1.0]),
    ([0.0, 0.0, 2.0, 1.0], [0, 0, 0.0, -0.5]),
    ([-1.0, -2.0], [0, 0]),
])
def test_drawdown_series(values, expected):
    assert metrics.compute_drawdown_series(values) == pytest.approx(expected, **APPROX)


def test_annual_returns_compound_within_each_year():
    rows = metrics.compute_annual_returns(
        [0.5, 0.5, -0.5, 0.0], [0.0, 0.25, 0.5, 0.0],
        ["2020-01-01", "2020-07-01", "2021-01-01", "2021-07-01"], 2)
    assert [r["year"] for r in rows] == [2020, 2021]
    assert [r["portfolio"] for r in rows] == pytest.approx([1.25, -0.5], **APPROX)
    assert [r["benchmark"] for r in rows] == pytest.approx([0.25, 0.5], **APPROX)
    assert [r["excess"] for r in rows] == pytest.approx([1.0, -1.0], **APPROX)


@pytest.mark.parametrize("periods_per_year, periods, kept", [
    (1, 1, True),
    (4, 1, False),
    (4, 2, True),
    (5, 2, True),
    (12, 5, False),
    (12, 6, True),
])
def test_annual_returns_need_half_a_year(periods_per_year, periods, kept):
    returns = [0.0] * periods
    rows = metrics.compute_annual_returns(returns, returns, ["2020-03-31"] * periods, periods_per_year)
    assert [r["year"] for r in rows] == ([2020] if kept else [])


def test_annual_returns_sort_years_and_stop_at_the_shortest_input():
    rows = metrics.compute_annual_returns([0.1, 0.2, 0.3], [0.0, 0.0, 0.0], ["2021-01-01", "2020-01-01"], 1)
    assert [(r["year"], r["portfolio"]) for r in rows] == [
        (2020, pytest.approx(0.2, **APPROX)), (2021, pytest.approx(0.1, **APPROX))]
    assert metrics.compute_annual_returns([], [], [], 1) == []


@pytest.mark.parametrize("returns, expected", [
    ([], []),
    ([1.0], []),
    ([1.0, 1.0], [(1, 1.0)]),
    ([1.0, 1.0, -0.75], [(1, 1.0), (2, 0.5 ** 0.5 - 1)]),
    ([-1.0, 1.0], [(1, -1.0)]),
    ([-1.5, 1.0], [(1, -1.0)]),
])
def test_rolling_cagr_over_two_years(returns, expected):
    rows = metrics.compute_rolling_cagr(returns, 1, window_years=2)
    assert [i for i, _ in rows] == [i for i, _ in expected]
    assert [v for _, v in rows] == pytest.approx([v for _, v in expected], **APPROX)


def test_rolling_cagr_defaults_to_three_years():
    assert metrics.compute_rolling_cagr([0.0] * 5, 2) == []
    assert metrics.compute_rolling_cagr([0.0] * 6, 2) == [(5, 0.0)]
