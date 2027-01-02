# Changelog

What changed in the engine between releases, for someone who compares results or installs its shared metrics. Versions follow [Semantic Versioning](https://semver.org). Before 1.0.0, a minor version can change results or config.

A release is an engine commit that the platform's backtest image already builds from. To release one:

1. Read the version from `pyproject.toml` at that commit. Put an annotated tag `v<version>` on the commit itself, not on a later one. Never move or reuse a tag: fix a bad release with a new version.
2. In one pull request to `main`, change the entry's `(unreleased)` to the tag's date and add a line under its heading: ``Engine commit: `<full 40-character SHA>` ``. If `main` has moved past that commit, move what came after it into the next entry.
3. In the same pull request, raise the version in `pyproject.toml` and add its `(unreleased)` entry at the top.

`tests/test_package.py` checks that the two files agree.

## 0.1.0 (unreleased)

The first version with a package. The changes are those since engine commit `d518102d3cb868a97fba3db35827d5ec8eea864f`. Each line is a summary of a change we know of. A run can also change in ways the list misses, so rerun an older backtest before you compare it with a new one. Where no setting is named, none brings the old behaviour back.

### Package

- `compute_annual_returns`, `compute_drawdown_series` and `compute_rolling_cagr` can be installed on their own as `ceta-backtest-metrics` and imported from `ceta_backtest_metrics`. They need only Python 3.12 or later. `lib.metrics` still has them.

### End-of-day results, any strategy

- Runs leave out days with fewer than half the usual number of stocks. With an API provider they also leave out the closed days in the exchange calendar, which covers 2025 to 2027. A local provider with listed symbols keeps every day. (#37)
- The equity curve ends after the end-of-run sale, so final value, total return and CAGR include that sale's costs. (#38)
- Runs on NSE or BSE alone use a 6.5% annual risk-free rate. Set `static.risk_free_rate: 0.02` for the old figure. Other runs, JSON rules and Python signals use 2%. (#68)
- A run on one known exchange with no `static.benchmark` is compared with that exchange's price index. Set `static.benchmark: ""` for none. (#59)
- When its session query finds trading days, a symbol benchmark keeps only bars on those days. On NSE it also has more splits adjusted. (#37, #39, #43)
- A sale marked as filled at the close no longer frees cash or a position slot for that day's entries. (#22)
- Orders and stocks that tie after the existing ranking rules are taken in order of instrument name. (#54)
- In `eod_technical`, `eod_breakout`, `momentum_cascade`, `trending_value` and the strategies that use the shared exit walk `walk_forward_exit`, a trade whose last bars have no price ends at its last usable close since entry. It could be lost before. (#66)
- Order sort `top_performer` no longer crashes when its window holds no earlier order. Those orders keep their previous rank. (#40)
- An active regime filter with no bullish days blocks every entry. The regime instrument's average skips unusable closes, and no entry is allowed until it is full. (#62)
- A day with no reading for the regime instrument can't force a sale or count as a flip on its own. (#62)
- Each exchange and scanner in a sweep trades only its own symbol list, and one with no list covers its whole exchange. It was limited to the symbols listed elsewhere in the sweep before. `momentum_dip`, `momentum_rebalance`, `momentum_top_gainers` and `forced_selling_dip` still rank or average across the whole sweep, so a scanner with no list can change what the others pick. (#66)
- With the `cr` provider, scanners on `NASDAQ`, `NYSE` or `AMEX` match stocks by listing venue. They found no orders before. (#66)
- A start time other than midnight UTC is read as the exchange's local date. (#24)

### End-of-day results, catalog strategies

- Scanners in one sweep that share a fetch rank and hold stocks separately. (#66)
- `low_pe`, `factor_composite` and `trending_value` can't price a sale from before the entry. A position with no usable close is left out and counted in `provenance.warnings`. (#64)
- `factor_composite` builds its market average from prices before the start date, and skips a rebalance until the average is full. (#62)
- `trending_value` checks stops through skipped screens, and skips a stock with no bar on the entry day. (#66)
- `quality_dip_tiered` screens for quality on a fixed calendar, whatever the start date. (#56)
- `momentum_cascade` sells at the trigger's close when the next open is unusable, and drops the order when that close is unusable too. (#21)
- `eod_breakout` with `force_exit_on_regime_flip` obeys a separate exit regime even when no entry regime is set. It had no effect before. (#62)
- `eod_technical` obeys `entry.disable_close_gt_ma: [true]`, which had no effect before. (#35)
- `eod_technical` takes a regime sale at the open over another sale at the same day's close. In a sweep, an open sale and a close sale on one day each keep their own price. (#22)

### End-of-day results, research strategies

- Strategies that sold at the close that triggers an exit now sell at the next open. Set `exit.exit_fill: [close]` for the old fill. (#57)
- `connors_rsi` and `ibs_mean_reversion` already sold at the next open. They now use the trigger's close when that open is unusable. (#57)
- Sales at the open settle before the day's purchases, also in `momentum_top_gainers`, `momentum_dip_quality` and `overnight_hold`. Set `simulation.exit_before_entry: [false]` for the old order. `gap_fill` and `momentum_rebalance` still buy first. (#57)
- In most of these strategies, exit rules also read the last bar of the data, which can change the last trades. (#57)
- `enhanced_breakout` screens for quality and ranks momentum on a fixed calendar, whatever the start date. (#56)

### Prices from `nse_charting_repaired`

- The scale break of 3 January 2000 is repaired. A run that reads bars from before 2001 also needs the bhavcopy closes around that day. (#39)
- More splits are adjusted: those on days with a big move, and those listed under a Bombay or older ticker. (#39, #43)
- When a ticker was reused, a later company's splits no longer change the older company's prices. (#43)

### Intraday results

- Runs follow the exchange's calendar: no trades on closed days, and shorter hours on half days and special sessions. ORB and VWAP trades carry session times instead of midnight. (#24)
- The intraday breakout pipeline trades a signal from a month's last session on the next month's first session. It skipped it before. For years before 2025, which the exchange calendar doesn't cover, it now skips a signal when the next weekday was a holiday. (#24)
- ORB and VWAP runs on BSE, LSE or `US` select that exchange's stocks. LSE pays UK charges, and `US` pays US charges. (#24)
- ORB and VWAP sweeps follow hold limits and payouts, screen the first session of each date chunk, and keep a last chunk of one day. A configuration with no entries stays in the sweep with no trades. (#60, #66)
- Entries that tie are taken in order of symbol. (#54)
- Trade profit is reported on the full amount invested. Trades carry fractional quantities and unrounded prices. (#67)
- Saved sweeps record the curve's frequency, so an ensemble annualizes them on trading days. (#66)

### Runs that now stop

- An end-of-day config with an unknown section, strategy or key is refused, and so is a slippage rate that isn't a number between -1 and 1. (#35, #41)
- A hosted catalog run also refuses unsupported options and exchanges, and providers other than `cr` outside NSE. (#66)
- The intraday breakout pipeline refuses exchanges other than NSE. ORB and VWAP runs refuse reversed dates and unknown payout types. (#24, #60, #66)
- A failed read of data the simulation needs ends the run, and no partial result is saved. A benchmark that can't be read still leaves the run without a comparison, with the reason in the result. (#33, #60)
- A fundamentals query with no rows ends a `factor_composite`, `low_pe` or `trending_value` run. `factor_composite` went on with momentum alone before. (#33)
- A regime instrument with no usable price in the run's window ends the run when its filter is on. (#62)
- An `eod_technical` run ends when one of its workers dies. (#45)

### Output and added features

- JSON strategy rules and stored Python signals run as daily backtests, with the eligible instruments recorded at each rebalance. (#32, #34, #49, #63)
- End-of-day experiments can use rolling walk-forward windows. (#48)
- Local end-of-day runs, JSON rules and Python signals can use the execution profiles `delivery_v1` and `stress_v1`. (#29)
- Results include portfolio turnover, and `compute_forward_metrics` takes a dated curve and its fills. (#61)
- End-of-day results report the slippage rate the run used. They always said 5 basis points before. (#41)
- `provenance.warnings` lists what went wrong with a run's data. (#33)
- US end-of-day runs on `cr` can use a benchmark. (#23)
- Drawdown percentiles from resampled returns, implementation shortfall, and factor scores against forward returns. (#50, #51, #52)
- The multi-day pairs backtest can charge borrow fees and limit shares, and its report lists the days it has no rate for. (#53)
- The daily runners date orders on the next trading session, and the breakout runner keeps holdings whose only exit is the end of the data. (#72, #73)
- Exchange calendars for NSE, BSE, the US exchanges and LSE, with NSE's and BSE's 2027 holidays. (#24, #72)
- The API client waits a limited time for each request and retries more failures. (#33, #41)
- A symbol with an apostrophe no longer breaks a local run's query. (#36)
- Standalone runners read parquet files under `BACKTEST_DATA_DIR` or `./data`. (#27)
- `run.py --output` creates missing folders. (#30)
