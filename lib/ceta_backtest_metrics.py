"""Other repos install these metrics on their own, so this module imports nothing."""


def compute_drawdown_series(cumulative_values):
    """Compute rolling drawdown series from cumulative values.

    Args:
        cumulative_values: list[float] - cumulative growth values (e.g. [1.0, 1.05, 1.02, ...])

    Returns:
        list[float] - drawdown at each point (e.g. [0.0, 0.0, -0.0286, ...])
    """
    if not cumulative_values:
        return []

    peak = cumulative_values[0]
    drawdowns = []
    for v in cumulative_values:
        if v > peak:
            peak = v
        # peak<=0 (curve starts at 0 and never grows): emit 0 since
        # drawdown is undefined without a positive reference.
        dd = (v - peak) / peak if peak > 0 else 0
        drawdowns.append(dd)
    return drawdowns


def compute_annual_returns(period_returns, benchmark_returns, period_dates,
                           periods_per_year):
    """Aggregate period returns to annual returns.

    Args:
        period_returns: list[float] - portfolio returns per period
        benchmark_returns: list[float] - benchmark returns per period
        period_dates: list[str] - ISO date strings (e.g. "2020-01-01")
        periods_per_year: int

    Returns:
        list[dict] with keys: year, portfolio, benchmark, excess
    """
    annual = {}
    for pr, br, d in zip(period_returns, benchmark_returns, period_dates):
        year = d[:4]
        if year not in annual:
            annual[year] = {"port_cum": 1.0, "bench_cum": 1.0, "n": 0}
        annual[year]["port_cum"] *= (1 + pr)
        annual[year]["bench_cum"] *= (1 + br)
        annual[year]["n"] += 1

    result = []
    for year in sorted(annual.keys()):
        d = annual[year]
        # Only include years with enough periods
        min_periods = max(1, periods_per_year // 2)
        if d["n"] >= min_periods:
            port_annual = d["port_cum"] - 1
            bench_annual = d["bench_cum"] - 1
            result.append({
                "year": int(year),
                "portfolio": port_annual,
                "benchmark": bench_annual,
                "excess": port_annual - bench_annual,
            })
    return result


def compute_rolling_cagr(period_returns, periods_per_year, window_years=3):
    """Compute rolling N-year CAGR.

    Args:
        period_returns: list[float]
        periods_per_year: int
        window_years: int - rolling window in years (default 3)

    Returns:
        list[tuple(int, float)] - (period_index, rolling_cagr) pairs
    """
    window = window_years * periods_per_year
    if len(period_returns) < window:
        return []

    result = []
    for i in range(window, len(period_returns) + 1):
        window_returns = period_returns[i - window:i]
        cum = 1.0
        for r in window_returns:
            cum *= (1 + r)
        if cum > 0:
            cagr = cum ** (1.0 / window_years) - 1
        else:
            cagr = -1.0
        result.append((i - 1, cagr))
    return result
