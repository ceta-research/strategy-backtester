# Changelog

What changed in the engine between releases, for someone who compares results or installs its shared metrics. Versions follow [Semantic Versioning](https://semver.org). Before 1.0.0, a minor version can change results or config.

A release is an engine commit that the platform's backtest image already builds from. To release one:

1. Read the version from `pyproject.toml` at that commit. Put an annotated tag `v<version>` on the commit itself, not on a later one. Never move or reuse a tag: fix a bad release with a new version.
2. In one pull request to `main`, change the entry's `(unreleased)` to the tag's date and add a line under its heading: ``Engine commit: `<full 40-character SHA>` ``. If `main` has moved past that commit, move what came after it into the next entry.
3. In the same pull request, raise the version in `pyproject.toml` and add its `(unreleased)` entry at the top.

`tests/test_package.py` checks that the two files agree.

## 0.1.0 (unreleased)

The first version with a package. The changes are those since engine commit `d518102d3cb868a97fba3db35827d5ec8eea864f`.

### Package

- `compute_annual_returns`, `compute_drawdown_series` and `compute_rolling_cagr` can be installed on their own as `ceta-backtest-metrics` and imported from `ceta_backtest_metrics`. They need only Python 3.12 or later. `lib.metrics` still has them.

### Changes to results

- End-of-day runs leave out days on which most of the exchange has no bars. (#37)
- The equity curve ends after the end-of-run sale, so final value, total return and CAGR include that sale's costs. (#38)
- NSE and BSE end-of-day runs use a 6.5% annual risk-free rate. Set `static.risk_free_rate: 0.02` for the old figure. (#68)
- An end-of-day run on one of the catalog's exchanges with no `static.benchmark` is compared with that exchange's price index. Set `benchmark: ""` for none. (#59)
- Research strategies sell at the next open when a closing price triggers the exit. Set `exit_fill: [close]` under `exit` for the old fill. (#57)
- Exits filled at the close no longer free cash or a position slot for that morning's entries. (#22)
- `momentum_cascade` sells at the trigger's close when the next open is unusable, and drops the order when that close is unusable too. (#21)
- Order sort `top_performer` leaves orders unranked when no earlier one falls in its window. It crashed before. (#40)
- Ties in rank or score are settled by instrument name. (#54)
- Quality screens and breakout momentum rankings follow a fixed calendar, whatever the start date. (#56)
- A regime filter with no bullish days blocks every entry, and a missing regime instrument stops the run. (#62)
- A rebalance exit can't use a price from before its entry. (#64)
- `nse_charting_repaired` also repairs the scale break of 3 January 2000, splits on days with a big move, and splits listed under a Bombay or older ticker. (#39, #43)
- Scanners that share a fetch no longer change each other's results, and each exchange's symbol list applies to that exchange alone. (#66)
- `trending_value` checks stops through skipped screens. Intraday sweeps follow hold limits and payouts. (#66)
- Intraday trade profit is reported on the full amount invested. (#67)
- A result reports the slippage rate the run used. It always said 5 basis points before. (#41)

### Runs that now stop

- A config key that no strategy reads, and an unsupported option in a hosted catalog run, are refused before any data is fetched. (#35, #66)
- A failed read of data the simulation needs ends the run, and no partial result is saved. A benchmark that can't be read still leaves the run without a comparison, with the reason in the result. (#33, #60)
- An `eod_technical` run ends when one of its workers dies. (#45)

### Added

- JSON strategy rules and stored Python signals run as daily backtests, with the eligible instruments recorded at each rebalance. (#32, #34, #49, #63)
- End-of-day experiments can use rolling walk-forward windows. (#48)
- Named execution profiles, `delivery_v1` and `stress_v1`. (#29)
- Portfolio turnover in results, and `compute_forward_metrics` for a dated curve and its fills. (#61)
- Drawdown percentiles from resampled returns, implementation shortfall, and factor scores against forward returns. (#50, #51, #52)
- The multi-day pairs backtest can charge borrow fees and limit shares, and lists the days it has no rate for. (#53)
- US end-of-day runs can use a benchmark. (#23)
- The daily breakout runner keeps holdings whose only exit is the end of the data. (#73)
- Exchange calendars for NSE, BSE, the US exchanges and LSE, with NSE's and BSE's 2027 holidays. (#24, #72)
- `provenance.warnings` lists what went wrong with a run's data. (#33)
