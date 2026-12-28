# Backtest Development Guide

How to write, run, and analyze backtests in this repo.

## Quick Start

Follow the [setup instructions](../README.md#setup) and run these commands from the repository root. Only the first command works without an API key.

```bash
python run.py --list
python run.py --config templates/eod/config.yaml --output result.json
python run_remote.py templates/eod/config.yaml -o results/eod.json
```

The local command writes a sweep with detailed results. The remote command downloads a list of configuration summaries. Use the local file for analyses that need individual trades or equity curves.

## Sweep settings

Hosted catalog runs reject unknown options before fetching data. An error such as `exit.stop_mode[1]` identifies the second value in the sweep.

Each scanner ranks its own stocks and tracks its own positions. An empty symbol list selects the whole exchange even when another scanner lists symbols. For US stocks, use the `cr` provider. Select `NASDAQ`, `NYSE` or `AMEX` for one listing venue, or `US` for all three. Trades keep the `US:` prefix.

In local ORB and VWAP runs, `max_hold_bars` and `time_stop_bars` count bars after entry. The earlier positive limit wins. Zero disables that limit. The `payout` setting withdraws a fixed amount or a percentage of available margin on the configured schedule. The date range includes both endpoints. Each chunk uses the prior session's volume and range for its first screen.

## Architecture

The EOD template uses the default `eod_technical` signal generator. Follow the [engine strategy guide](ENGINE_STRATEGY_GUIDE.md) to add your own generator.

```
templates/eod/config.yaml       Sweep inputs
engine/pipeline.py              Data fetch, order ranking and simulation
engine/signals/eod_technical.py Entry and exit logic
lib/backtest_result.py          BacktestResult and SweepResult
lib/metrics.py                  Risk and return metrics
engine/charges.py               Exchange-specific transaction costs
lib/cr_client.py                Data and cloud APIs
```

## Evaluate a factor against forward returns

Use `evaluate_factor` offline to check whether higher scores tend to precede higher returns. Supply one row per instrument and observation date in a Polars DataFrame. Use the date when the score was known as `period` and measure each `forward_return` over the same horizon after that date. The example uses fractional returns, so `0.03` means 3%.

```python
import polars as pl
from lib.factor_validation import evaluate_factor

observations = pl.DataFrame({
    "period": ["2025-01-31"] * 4 + ["2025-02-28"] * 2,
    "score": [1, 2, 2, 4, 10, 20],
    "forward_return": [-0.01, 0.07, -0.01, 0.03, 0.02, -0.01],
})
print(evaluate_factor(observations, n_buckets=4))
```

January's two scores of 2 share bucket 2. Its `count` is 2 and its `mean_forward_return` is 0.03. Bucket 3 stays visible with zero observations and a null mean. Each row for January shows the same `rank_correlation` of 0.5. February's is -1.

The function ranks scores from low to high within each period. It uses five buckets by default. Ties take their average rank. For a period with N valid pairs, multiply the one-based rank minus 0.5 by the bucket count, divide by N and round up. The mean is the arithmetic average in the input's units.

Both statistics use only pairs with a finite score and return. A period with no valid pairs keeps all its empty buckets. Spearman correlation uses the ranks of the individual scores and returns. It's null when either is constant or fewer than two pairs remain.

## Writing a standalone strategy

For a custom simulator, record completed trades and the portfolio value at each sampling point. This example runs offline from the repository root. It uses three trading days of synthetic data to show how one trade flows into the result. For a full simulator using local parquet data, see [the intraday runner](../prod_runner/intraday_breakout_prod.py).

### Record a trade and an equity curve

The strategy buys at the second day's open after a signal on the first close. It sells at the third day's open. Cash and portfolio values include charges and five basis points of slippage per side.

```python
from engine.charges import calculate_charges
from lib.backtest_result import BacktestResult, SweepResult
from lib.equity_curve import Frequency

capital = 100_000
epochs = [1704153600, 1704240000, 1704326400]
closes = [100, 103, 105]

def simulate(quantity):
    result = BacktestResult(
        "example", {"quantity": quantity}, "NIFTYBEES", "NSE", capital,
        slippage_bps=5, equity_curve_frequency=Frequency.DAILY_TRADING,
    )
    entry, exit_price = 101, 102
    buy, sell = entry * quantity, exit_price * quantity
    buy_fee = calculate_charges("NSE", buy, which_side="BUY_SIDE")
    sell_fee = calculate_charges("NSE", sell, which_side="SELL_SIDE")
    cash = capital - buy - buy_fee - buy * 0.0005

    result.add_equity_point(epochs[0], capital)
    result.add_equity_point(epochs[1], cash + closes[1] * quantity)
    result.add_equity_point(epochs[2], cash + sell - sell_fee - sell * 0.0005)
    result.add_trade(
        epochs[1], epochs[2], entry, exit_price, quantity,
        charges=buy_fee + sell_fee, slippage=(buy + sell) * 0.0005,
    )
    result.set_benchmark_values(epochs, [capital * c / closes[0] for c in closes])
    return result.compute()

result = simulate(100)
result.print_summary()
```

Use `result.save("result.json")` to save a single run and append its summary to the local catalog. Use `DAILY_TRADING` for trading days only and `DAILY_CALENDAR` for a curve that includes weekends and holidays.

### Compare parameter values

Continue in the same Python session. This sweep saves summary metrics for both quantities and full trade details for the top result. It leaves the local catalog untouched.

```python
sweep = SweepResult("example", "NIFTYBEES", "NSE", capital)
for quantity in (100, 200):
    sweep.add_config({"quantity": quantity}, simulate(quantity))

sweep.print_leaderboard()
sweep.save("result.json", top_n=1, catalog=False)
```

### Fetch historical data

For a historical simulation, fetch enough earlier bars to warm up the indicators. The following query needs `CR_API_KEY`.

```python
from lib.cr_client import CetaResearch

rows = CetaResearch().query("""
    SELECT date_epoch, open, high, low, close, volume
    FROM nse.nse_charting_day
    WHERE symbol = 'NIFTYBEES'
      AND date_epoch BETWEEN 1672531200 AND 1735689600
    ORDER BY date_epoch
""")
```

## Model borrow in a multi-day pair

The [multi-day pairs runner](../strategies/pair_trading/multiday_pair_prod.py) reads local NSE minute data and `pair_discovery_phase1.json`. Follow the [standalone setup](../prod_runner/CLAUDE.md) and run discovery first. Supply a JSON list with one row per symbol and session date. Rates are non-negative annual percentages and limits are whole shares. Use the same `.NS` symbols as the price data.

```json
[
  {"symbol": "ABC.NS", "date": "2025-01-03", "annual_rate_pct": 3.65, "available_quantity": 100},
  {"symbol": "ABC.NS", "date": "2025-01-06", "annual_rate_pct": 7.30, "available_quantity": 0}
]
```

Save the list as `borrow.json` and run the simulation from the repository root.

```bash
python strategies/pair_trading/multiday_pair_prod.py --borrow-json borrow.json
```

`available_quantity` is the total number of shares the portfolio can borrow in that stock. Each pair needs its full short quantity, the short leg's notional divided by its entry price after slippage. Existing loans count against the limit. Covers release shares before new entries. If a pair won't fit, both legs stay flat and the next ranked pair can take the slot. A lower limit doesn't force a cover.

The annual percentage applies to the short shares at each session's close for the calendar days until the next simulated session. For 100 shares at 200 on Friday, the weekend costs 6 (20,000 × 3.65% × 3/365). If Monday's close is 210, holding until Tuesday adds 4.20. A same-day cover costs nothing to borrow. Equity and position sizing reflect accrued fees. Each trade reports `borrow_cost` separately from trading `costs`, and `pnl` includes both.

Each slippage run in `multiday_pair_v0.json` includes `trades` and a `borrow` report with `total_cost` and `rejected_openings`. Read `borrow.status` before comparing returns.

* `complete` means every required quote was present. A zero rate is free borrow. Zero shares reject an opening.
* `missing_data` means an opening lacked availability or a holding interval lacked a rate. Missing or null availability rejects the opening, including when the list is empty. A missing or null rate leaves the interval uncharged and records its start in the trade's `missing_borrow_rate_dates`. A later quote never fills a gap.
* `not_supplied` means the run omitted borrow input. It keeps the original unrestricted openings and zero fees for borrowing.

In Python, call `run_backtest(daily_ohlc, top_pairs, config)` with the list in `config["borrow"]` to get trades, equity and the report. The existing `run_sim` function still returns the trades and equity lists.

## Execution Rules (Non-Negotiable)

These rules prevent the biases that inflated our early results by 15-20pp CAGR.

### MOC Execution Model

A signal from today's close can fill at tomorrow's open. Never use same-bar entry.

```python
# Pseudocode using the previous close and the current open.
for i in range(1, len(closes)):
    if signal_triggered(closes[i - 1]):
        buy_at(opens[i])
```

### Real Transaction Costs

Always use `engine/charges.py`. Never skip charges or use flat estimates.

```python
from engine.charges import calculate_charges

# NSE: STT 0.1% + brokerage + GST + stamp duty
ch = calculate_charges("NSE", order_value, "EQUITY", "DELIVERY", "BUY_SIDE")

# US: SEC fee + FINRA TAF (sell side only)
ch = calculate_charges("US", order_value, "EQUITY", "DELIVERY", "SELL_SIDE")
```

### Slippage

5 bps minimum. Always.

```python
SLIPPAGE = 0.0005
slippage_cost = order_value * SLIPPAGE
```

### Named EOD execution profiles

For a local EOD backtest and the observe-only paper runner, use the same YAML
file with `run.py --config` and `scripts/momentum_cascade_daily.py --config`.
The daily runner uses the momentum cascade strategy. Set the profile under
`static` and remove any conflicting `slippage_rate`.

```yaml
static:
  execution_profile: stress_v1
```

| Profile | Extra fee per side | Full spread | Slippage per side | Entry filled |
| --- | ---: | ---: | ---: | ---: |
| `delivery_v1` | 0 bps | 0 bps | 5 bps | 100% |
| `stress_v1` | 2 bps | 10 bps | 10 bps | 50% |

Both use the exchange's delivery charges on the executed value. The stress
case adds a fee to that schedule. Buys pay half the spread plus slippage
above the quote and sells receive that much below it. After sizing and caps,
entries round down to whole shares and cancel the remainder. For example,
`stress_v1` fills 5 of 11 shares at 100.15 for a quote of 100. A zero fill
uses no cash or slot. Exits sell the entire holding, including at the end of a run.

The sweep's `meta.execution_profile` records the assumptions. Trades keep
reference quotes in `entry_price` and `exit_price`. Each of `fills.entry` and
`fills.exit` gives the requested and filled quantities, execution price, fees
and slippage cost. The trade's `slippage` includes the spread, so subtract
it only when computing P&L from reference quotes.

With a profile, paper proposals use `static.start_margin` unless you pass
`--capital`. Each proposal shows an `estimated_fill` at today's close. If
that estimate rounds down to zero, the next candidate gets a chance.
The ledger uses the backtest's actual simulated `fill` for each observed leg
and tracks first sightings separately by profile. Changing `--capital` affects
only the proposals. The ledger follows the portfolio in the YAML file.

For an order at a known quote, use the same calculator directly.

```python
from engine.execution import execution_profile

profile = execution_profile("stress_v1")
buy = profile.fill("NSE", "BUY_SIDE", 100, 11)
sell = profile.fill("NSE", "SELL_SIDE", 110, buy.quantity)
```

Omitting the profile keeps full fills, delivery charges on the reference
value and the configured `static.slippage_rate` (5 bps by default). The result's
`slippage_bps` states the rate used.

### Trade quantities

EOD, rule and Python signal runs trade whole shares.

```python
qty = int(cash_to_invest / price)  # not cash_to_invest / price
```

Both intraday pipelines invest the full `order_value`. Each trade records its
`symbol`, the amount invested and the original entry and exit prices. The
`quantity` is the order value divided by the entry price. For example, an
order of 50,000 at 125,000 represents 0.4 shares. A rise of 100 earns 40
before charges.

### Currency Normalization

Cross-exchange ratios must normalize to a common currency.

```python
# WRONG: ratio = SPY_close / NIFTYBEES_close  (USD vs INR)
# RIGHT: ratio = SPY_close / (NIFTYBEES_close / USDINR_rate)
```

## Output Schema (result.json)

### Single Config (`type: "single"`)

```json
{
  "version": "1.1",
  "type": "single",
  "equity_curve_frequency": "DAILY_TRADING",
  "strategy": {
    "name": "buy_nday_high_tsl",
    "description": "...",
    "params": {"lookback_days": 3, "trailing_sl_pct": 5, "buy_fraction": 0.95},
    "instrument": "NIFTYBEES",
    "exchange": "NSE",
    "capital": 10000000,
    "slippage_bps": 5
  },
  "summary": {
    "cagr": 0.133,
    "total_return": 12.5,
    "max_drawdown": -0.41,
    "max_dd_duration_periods": 450,
    "annualized_volatility": 0.18,
    "sharpe_ratio": 0.63,
    "sortino_ratio": 0.96,
    "calmar_ratio": 0.32,
    "var_95": -0.025,
    "cvar_95": -0.035,
    "skewness": -0.5,
    "kurtosis": 3.2,
    "best_day": 0.08,
    "worst_day": -0.12,
    "best_month": 0.15,
    "worst_month": -0.25,
    "best_year": 0.45,
    "worst_year": -0.35,
    "total_trades": 110,
    "winning_trades": 65,
    "losing_trades": 45,
    "win_rate": 0.59,
    "avg_win_pct": 8.5,
    "avg_loss_pct": -4.2,
    "profit_factor": 1.8,
    "payoff_ratio": 2.02,
    "expectancy": 15000,
    "avg_hold_days": 45,
    "max_consecutive_wins": 8,
    "max_consecutive_losses_trades": 5,
    "kelly_criterion": 0.30,
    "time_in_market": 0.85,
    "turnover": 3.2,
    "final_value": 125000000,
    "peak_value": 130000000
  },
  "benchmark": {
    "cagr": 0.125,
    "max_drawdown": -0.597
  },
  "comparison": {
    "excess_cagr": 0.008,
    "alpha": 0.01,
    "beta": 0.85,
    "win_rate": 0.52,
    "information_ratio": 0.3,
    "tracking_error": 0.05,
    "up_capture": 0.9,
    "down_capture": 0.7,
    "correlation": 0.42
  },
  "equity_curve": [
    {"epoch": 1104537600, "date": "2005-01-01", "value": 10000000.00, "benchmark": 10000000.00},
    {"epoch": 1104624000, "date": "2005-01-02", "value": 10050000.00, "benchmark": 10020000.00}
  ],
  "trades": [
    {
      "entry_epoch": 1104624000, "entry_date": "2005-01-02",
      "exit_epoch": 1107302400, "exit_date": "2005-02-02",
      "entry_price": 100.5, "exit_price": 105.2,
      "quantity": 950, "side": "LONG",
      "gross_pnl": 4465, "net_pnl": 4200,
      "pnl_pct": 4.68, "hold_days": 31,
      "charges": 215, "slippage": 50
    }
  ],
  "monthly_returns": {
    "2005": {"1": 0.05, "2": -0.02, "3": 0.08},
    "2006": {"1": 0.03, "2": 0.01}
  },
  "yearly_returns": [
    {"year": 2005, "return": 0.15, "mdd": -0.12, "end_value": 11500000, "trades": 8}
  ],
  "costs": {
    "total_charges": 1500000,
    "total_slippage": 50000,
    "total_cost": 1550000,
    "cost_pct_of_capital": 15.5
  }
}
```

- `benchmark` and `comparison` are `null` unless `set_benchmark_values()` was given a value for each equity-curve point, on the curve's own epochs (it refuses any other series). Each `equity_curve` point then carries the benchmark's `benchmark` value too. `beta`, `alpha` and `correlation` need 20 periods. See [Benchmark selection](#benchmark-selection) for the daily pipelines.
- A trade's `charges` and `slippage` each cover its entry and exit, `net_pnl` is `gross_pnl` less both, and `costs` sums them over the trades.
- An EOD, rule or Python signal run sells what it still holds on the last day, and the curve's last point is the cash after that sale.
- Without payouts, `final_value` equals starting capital plus the sum of the trades' `net_pnl`, within rounding. Intraday runs use unrounded P&L to update cash. They round each trade's P&L and each equity point to cents for the report.

### Config Sweep (`type: "sweep"`)

```json
{
  "version": "1.0",
  "type": "sweep",
  "meta": {
    "strategy_name": "buy_nday_high_tsl",
    "instrument": "NIFTYBEES",
    "exchange": "NSE",
    "capital": 10000000
  },
  "sort_by": "calmar_ratio",
  "total_configs": 48,
  "top_n_detailed": 20,
  "all_configs": [
    {
      "params": {"lookback_days": 3, "trailing_sl_pct": 5, "buy_fraction": 0.95},
      "cagr": 0.133,
      "max_drawdown": -0.41,
      "calmar_ratio": 0.32,
      "sharpe_ratio": 0.63,
      "total_trades": 110,
      "win_rate": 0.59
    }
  ],
  "detailed": [
    {
      "rank": 1,
      "params": {"lookback_days": 3, "trailing_sl_pct": 5},
      "summary": {},
      "benchmark": null,
      "comparison": null,
      "equity_curve_frequency": "DAILY_CALENDAR",
      "equity_curve": [],
      "trades": [],
      "monthly_returns": {},
      "yearly_returns": [],
      "costs": {}
    }
  ]
}
```

Each detailed row records its curve frequency. Intraday sweeps use `DAILY_TRADING` so ensembles annualize by trading days. Older files without a frequency default to `DAILY_CALENDAR`. Rerun an older intraday sweep before using it in an ensemble.

The engine's pipelines (`engine/pipeline.py`, `engine/intraday_pipeline.py` and `engine/intraday_breakout_pipeline.py`) also record the following information when available.

- `provenance`, after `meta`: what produced the result (`lib/provenance.py`).
  - `engine`: `commit`, and `source` `"ENGINE_SHA"` (the platform image's stamp next to `run.py`) or `"git"` (a checkout, with `dirty` true for uncommitted changes to tracked files); all `null` when neither says.
  - `image_digest`: the `sha256:` digest of the platform image the run used, from `BACKTESTER_IMAGE`; `null` outside the platform.
  - `provider`: the class of the data provider that fetched prices, such as `NseChartingDataProvider`; `null` for the intraday pipelines.
  - `config`: the input config with every default filled in (EOD), or the config file as read (intraday).
  - `fetches`: one entry per data API query: `tables` it names, `rows` returned, `first_date` and `last_date` of its first date column (`DATE_COLUMNS` in `lib/provenance.py`), `truncated` (`true` when its row count equals its row limit, the API says a limit applied, or the API counted more rows than came back; `false` when the API says no limit applied; `null` when unknown) and `task_id`.
  - `repairs`: on `nse_charting_repaired`, what `engine/charting_repairs.py` changed: `split_events` (`raw` and `double`), `dropped_bars`, `split_symbols` (symbols split into separate instruments at a gap over a year) and, on a run that reads bars before 2001 (prefetch included), `rebased_symbols` (symbols whose bars before 3 Jan 2000 were put on the later scale); `null` on every other provider.
  - `warnings`: what made the run finish on worse data than it asked for, as `{"code", "count"}` objects; `[]` when nothing did. The codes are `WARNING_CODES` in `lib/provenance.py`, and `ALARM_AUDIT.md` says what each means and counts.
  - `started_at`, `seconds`, `peak_rss_mb`, `peak_child_rss_mb`: when the run started, how long it took from the first fetch on, and the peak memory of the process and of its largest child, in MiB.
- `param_values`, in each `all_configs` and `detailed` row of an EOD sweep, after `params`: the row's value of every scanner, entry, exit and simulation param, the values its `config_id` stands for (`scripts/decode_config_id.py` gives the same).

A [rule](STRATEGY_RULES.md#inspect-the-universe-at-a-rebalance) or [Python signal](PYTHON_SIGNALS.md#what-the-result-adds) run records eligible instruments and reasons for exclusion by decision date in `detailed[0].universe`.

### Benchmark selection

Omit `static.benchmark` to compare an EOD, rule or Python signal run with its exchange's price index. The engine uses the exchange from the whole scanner sweep or the rule or signal's universe.

| Exchange | Price index | Reference |
| --- | --- | --- |
| NSE | NIFTY 50 | `INDEX:NSEI` |
| BSE | SENSEX | `INDEX:BSESN` |
| NYSE, US, AMEX | S&P 500 | `INDEX:GSPC` |
| NASDAQ | Nasdaq Composite | `INDEX:IXIC` |
| LSE | FTSE 100 | `INDEX:FTSE` |

A run on multiple exchanges or an unlisted exchange has no default index. Set `static.benchmark` to an index reference or a symbol such as `NSE:NIFTYBEES` to choose another series. Set it to `""` to skip benchmark queries, including when running offline.

The engine reads the index from `fmp.index_prices_daily` once per run and keeps only the provider's sessions. Each equity point uses the latest close at or before that point, scaled to starting capital at the first point. If there's no base close, more than five consecutive sessions are missing, or the currencies differ, the run finishes without a comparison.

`meta.benchmark` records the resolved `ref`, `name` (from `fmp.index_list` for an index), `kind` (`index` or `symbol`), source `table`, `currency` and treatment of `dividends`. It also gives the base close's trade date (`base_date`), how many missing sessions used the previous close (`filled_sessions`), the annual `risk_free_rate` for alpha and a `reason` if the series couldn't be used. On success, `reason` is `null`.

### Risk-free rate for EOD sweeps

Local and hosted EOD sweeps use a fixed annual rate of 6.5% for NSE or BSE, matching the intraday assumption for India. Other exchanges and sweeps across multiple exchanges keep 2%. The scanner determines the rate even if you change the index or skip the comparison.

Set `static.risk_free_rate` to override the rate for the whole sweep. Use a number strictly between -1 and 1. For example, `risk_free_rate: 0.02` restores the previous NSE assumption and `risk_free_rate: 0` uses zero. The engine records the rate in `provenance.config.static.risk_free_rate` and, when a benchmark is requested, in `meta.benchmark.risk_free_rate`.

Alpha and both Sharpe ratios use this rate. Sortino also uses it to set the minimum return for each period. Changing the rate leaves trades and the equity curve unchanged.

### Walk-forward experiments

Add this top-level section to a hosted or local EOD sweep to select parameters on the previous 252 sessions and test them on the next 63.

```yaml
walk_forward:
  train_bars: 252
  holdout_bars: 63
```

Both lengths are positive integers. A session counts once across symbols inside the requested date range. Each fold advances by `holdout_bars`. Training windows can reuse earlier holdouts once those sessions are in the past. Holdouts never overlap. The engine skips an incomplete tail and reports no result if it can't fit one full fold.

The engine runs the whole grid on each training window. The highest total return after costs wins, with ties going to the first combination in sweep order. Only that combination runs on the holdout. Each simulation starts with `static.start_margin` in cash. A window without orders earns zero.

`static.prefetch_days` supplies earlier history for indicators. Set it to zero to give each window only its own bars. The engine cuts the data at the window's end before filtering price spikes or generating orders. It judges session coverage using counts through that day. Provider adjustments still apply, including the full-history repairs on `nse_charting_repaired`.

Read `meta.walk_forward.folds` in date order. Each fold gives the inclusive `train_start_epoch` and `train_end_epoch`, `test_start_epoch` and `test_end_epoch`, the winning `config_id` and `param_values`, and `train_return` and `test_return` as fractions of starting capital. Each holdout bases its benchmark at its own first equity point and records coverage in the fold. Match `fold` to `params.fold` in the usual sweep rows to inspect a holdout's results. The same configuration can win several folds.

### Estimate implementation shortfall

Use a saved single result, one detailed sweep rank (default 1) or a JSON array of completed trades. The command prints a JSON report and leaves the run untouched. Change one assumption at a time to compare scenarios.

```bash
python scripts/implementation_shortfall.py result.json --volumes volumes.json --participation-pct 10 --slippage-bps 5
python scripts/implementation_shortfall.py result.json --volumes volumes.json --participation-pct 25 --slippage-bps 5
```

Saved trades don't include market volume. Supply a JSON array with one record per bar, matching the trade's `symbol` (including any exchange prefix) and its `entry_epoch` or `exit_epoch`. Use shares on the same split basis as the trade quantity. Here's an offline example using the same inputs in Python.

```python
from lib.implementation_shortfall import estimate_shortfall

trades = [{"symbol": "NSE:A", "entry_epoch": 1, "exit_epoch": 2, "side": "LONG",
           "entry_price": 100, "exit_price": 110, "quantity": 100, "charges": 8}]
volumes = [{"symbol": "NSE:A", "epoch": 1, "volume": 1000},
           {"symbol": "NSE:A", "epoch": 2, "volume": 400}]
for cap, bps in [(10, 5), (25, 5), (25, 10)]:
    report = estimate_shortfall(trades, volumes=volumes, participation_pct=cap, slippage_bps=bps)
    print(cap, bps, report["summary"])
```

At 10% participation the exit allows 40 shares. Fees are 3.20 and slippage is 4.20 on 8,400 of turnover. The remaining 60 shares would have earned 600, so shortfall is 607.40. At 25% all 100 shares fit. Shortfall falls to 18.50 at 5 bps and rises to 29 at 10 bps.

- Each symbol and epoch gets a whole-share allowance rounded down from its volume. Trades use it in list order. Intraday trades with an `order_value` can use fractions of that allowance. Both legs must fit, so a round trip on the same bar spends two shares of allowance per share filled.
- Zero volume allows no fill. An absent bar, null volume or missing symbol leaves that leg uncapped. The report lists those legs in `missing_volume`. The trade's `liquidity_limited` is null unless the other leg proves a limit. The two counts can overlap. Without `--volumes`, all trades have unknown liquidity.
- The estimate prorates recorded `charges` by filled quantity. It won't recalculate brokerage caps. Use `--fee-bps` to replace those charges or supply a rate when they're absent. Each basis point costs 0.0001 of filled entry plus exit value. The assumed slippage replaces recorded slippage.
- `shortfall` adds estimated fees, slippage and the signed gross profit forgone on unfilled shares. Missing a loss reduces shortfall. Costs use the trade's currency and round to two decimals per trade. Compare trades in one currency.

This retrospective estimate uses both recorded prices. It doesn't replay cash balances or forecast available volume. Use `--rank 2` for the second detailed run. A compacted result lacks the trades the estimate needs.

### Drawdown scenarios

To see how changes in the sequence of returns affect maximum drawdown, resample a completed run offline. This example reads the top detailed sweep row and writes a separate report.

```bash
python scripts/bootstrap_drawdowns.py result.json --seed 42 --block-size 5 --runs 1000 --output drawdowns-42.json
```

Use `--rank 2` for the second detailed row. A single result works too. The script computes simple returns from consecutive saved portfolio values, including flat periods. Rounding in the saved curve can cause small differences from the original summary. For a series of simple returns, pass a file containing a JSON array such as `[0.02, -0.01, 0.03]` with `--block-size 2`. In Python, call `lib.metrics.bootstrap_drawdowns(returns, seed=42, block_size=2)`.

Each run draws contiguous blocks with replacement from all starts that fit a full block. It keeps the order within each block and trims the last one to match the original number of periods. Choose a block size from one period (independent draws) through the entire series (the observed path every time).

The report compares `observed_max_drawdown` with the nearest-rank `p05`, `p50` and `p95` of the resampled paths. Each path starts at one unit of capital. Drawdowns are signed fractions, so a `p05` of `-0.30` means the worst 5% of runs lost about 30% or more from a peak. These scenarios only draw on the returns you supplied.

The report records the seed, block size, run count and number of periods. Reuse those settings with the same series to reproduce the percentiles. Omit `--output` to print JSON. To keep another seed's results, choose a new filename. The command won't overwrite an existing file.

## Running Remotely

The first run finds or creates a cloud project. To upload the shared files for both pipelines ahead of time, run `python run_remote.py --setup`. Keep the local project ID and file hashes in the ignored `.remote_project.json` and `.remote_hashes.json` files.

```bash
# Run a smaller EOD sweep with custom resource limits.
python run_remote.py strategies/momentum_top_gainers/config_quick.yaml --timeout 1200 --ram 8192

# Run the intraday template and choose where the summaries go.
python run_remote.py templates/intraday/config.yaml --intraday -o results/intraday.json
```

If you've connected GitHub OAuth, `python run_remote.py --setup --repo https://github.com/ceta-research/strategy-backtester` also requests a Git import.

The runner syncs changed engine and library files, uploads the selected YAML and entry point, then submits the job. Use `--no-sync` only when the project already has up-to-date dependencies. The config and entry point still upload. The default timeout is 600 seconds and the default RAM request is 4096 MB.

For a custom Python target, the runner uploads the script and uses the same shared modules. Have it save a `SweepResult` to `results.json` so the runner can download the summaries.

## File Size Estimates

| Scenario | Configs | result.json size |
|----------|---------|-----------------|
| Single config | 1 | ~500 KB |
| Small sweep (top 20 detailed) | 48 | ~7 MB |
| Medium sweep (top 20 detailed) | 500 | ~10 MB |
| Large sweep (top 20 detailed) | 2000 | ~15 MB |

Size stays manageable because only top 20 configs get full equity curves and trade lists. The rest get summary metrics only (~200 bytes per config).

## Checklist for New Strategies

- [ ] MOC execution: signal from prior close, execute at current open
- [ ] Real charges via `engine/charges.py`
- [ ] 5 bps slippage (`SLIPPAGE = 0.0005`)
- [ ] Integer quantities (`int(cash / price)`)
- [ ] `BacktestResult.add_equity_point()` called every trading day
- [ ] `BacktestResult.add_trade()` called on every trade close
- [ ] `result.set_benchmark_values()` with buy-and-hold baseline
- [ ] `result.save("result.json")` at the end
- [ ] stdout kept under 50 KB (use `print_summary()`, not huge tables)
- [ ] For sweeps: use `SweepResult` with `top_n=20`

## Reference implementations

- [Momentum top gainers](../engine/signals/momentum_top_gainers.py) generates orders for a sweep. See the [engine strategy guide](ENGINE_STRATEGY_GUIDE.md#2-implementing-a-new-strategy) for the registration and config steps.
- [EOD technical](../engine/signals/eod_technical.py) wraps the existing scanner and order generator.
- [Pipeline tests](../tests/test_pipeline.py) use a synthetic data provider. [Intraday tests](../tests/test_intraday_pipeline.py) stub the API.

## Metrics Reference

### Compare a forward record with a backtest

Pass a dated `EquityCurve` and the fills for the same period to `compute_forward_metrics`. The returned fields are `total_return`, `annualized_volatility`, `sharpe_ratio`, `max_drawdown`, `win_rate` and `turnover`. Use the same sampling frequency and annual risk-free rate as the backtest.

```python
from lib.equity_curve import EquityCurve, Frequency
from lib.metrics import compute_forward_metrics

curve = EquityCurve.from_pairs(
    [(1704153600, 1000), (1704240000, 1020), (1704326400, 980)],
    Frequency.DAILY_TRADING,
)
fills = [
    {"symbol": "A", "side": "BUY", "quantity": 10, "price": 50, "charges": 1},
    {"symbol": "A", "side": "SELL", "quantity": 4, "price": 55, "charges": 1},
]
metrics = compute_forward_metrics(curve, fills, risk_free_rate=0.02)
```

**Turnover** is the gross value traded over the whole period divided by the arithmetic mean of all sampled equity values. Count both buys and sells at execution price times filled quantity, without adding fees. The ratio isn't annualized or capped. Here the purchase of 500 and sale of 220 give turnover of 720 / 1,000 = 0.72. The six remaining shares have no sale to count.

Supply fills in execution order, starting with a flat portfolio. Use a non-negative integer for `quantity` and a finite, non-negative execution `price` that includes slippage. Supply `charges` as a finite number. Missing or null `charges` count as zero. Booleans and numeric strings raise `ValueError` in these fields.

Opposite sides match the oldest open lot for the symbol first. Each matched portion counts as one closed trade, with both legs' charges prorated by quantity. The hit rate (`win_rate`) is the fraction of closed trades with positive net profit after rounding to cents. The example has one winning trade. Open quantities don't affect the count.

You can also pass a backtest's `trades` directly. Each row already has a matched quantity and net profit. Turnover uses the execution price for each leg in `fills`. If a leg is missing or null, it uses the corresponding price on the trade row. For exact comparisons use the original equity points. Saved JSON rounds equity to cents.

With a positive mean and at least two points, no fills means zero turnover. Turnover is null if the mean is zero or the record has fewer than two points. The four return and risk fields are null with fewer than two points or zero starting equity. Volatility needs two returns. Sharpe needs nonzero volatility. Hit rate is null until a trade closes.

Over short intervals, annualizing a small gain can exceed the range of a float. If CAGR overflows, Sharpe, Sortino and Calmar are null. Even when CAGR is finite, dividing by a small denominator can overflow. In that case, only the affected ratios are null.

### From lib/metrics.py (return-series level)

| Metric | Key | Description |
|--------|-----|-------------|
| CAGR | `cagr` | Compound annual growth rate |
| Total Return | `total_return` | Cumulative return |
| Max Drawdown | `max_drawdown` | Maximum peak-to-trough decline |
| Max DD Duration | `max_dd_duration_periods` | Longest drawdown in trading days |
| Annualized Volatility | `annualized_volatility` | Std dev of returns, annualized |
| Sharpe Ratio | `sharpe_ratio` | (CAGR - RFR) / volatility |
| Sortino Ratio | `sortino_ratio` | (CAGR - RFR) / downside deviation |
| Calmar Ratio | `calmar_ratio` | CAGR / |max drawdown| |
| VaR 95% | `var_95` | 5th percentile daily return |
| CVaR 95% | `cvar_95` | Expected shortfall below VaR |
| Skewness | `skewness` | Return distribution asymmetry |
| Kurtosis | `kurtosis` | Return distribution tail weight |

### From BacktestResult (trade-level)

| Metric | Key | Description |
|--------|-----|-------------|
| Win Rate | `win_rate` | Closed trades with positive net profit / all closed trades |
| Turnover | `turnover` | [Gross value traded / mean equity](#compare-a-forward-record-with-a-backtest) |
| Profit Factor | `profit_factor` | Gross profit / gross loss |
| Payoff Ratio | `payoff_ratio` | Avg win % / avg loss % |
| Expectancy | `expectancy` | Average net PnL per trade |
| Kelly Criterion | `kelly_criterion` | Optimal bet fraction |
| Time in Market | `time_in_market` | Days holding / total days |
| Avg Hold Days | `avg_hold_days` | Average trade duration |
| Max Consecutive Wins | `max_consecutive_wins` | Longest winning streak |
| Max Consecutive Losses | `max_consecutive_losses_trades` | Longest losing streak |

### Time breakdowns

| Metric | Key | Description |
|--------|-----|-------------|
| Best/Worst Day | `best_day`, `worst_day` | Single-day extremes |
| Best/Worst Month | `best_month`, `worst_month` | Single-month extremes |
| Best/Worst Year | `best_year`, `worst_year` | Single-year extremes |
| Monthly Returns | `monthly_returns` | Year → month → return (heatmap) |
| Yearly Returns | `yearly_returns` | Year, return, MDD, trades |
