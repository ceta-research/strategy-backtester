# Backtest Development Guide

How to write, run, and analyze backtests in this repo.

## Quick Start

```bash
# Local
source .venv/bin/activate
python scripts/buy_2day_high.py          # writes result.json

# Remote (cloud compute)
python run_remote.py --setup             # first time: link repo
python run_remote.py scripts/buy_2day_high.py   # run on prod
```

## Architecture

```
scripts/buy_2day_high.py     ← Your strategy (entry/exit logic)
    ↓ uses
lib/backtest_result.py       ← Standardized output (BacktestResult, SweepResult)
    ↓ uses
lib/metrics.py               ← 17+ risk/return metrics (pure Python)
engine/charges.py            ← Exchange-specific transaction costs
lib/cr_client.py             ← Data fetching + remote execution API
```

Every script writes a single `result.json` file containing all metrics, equity curves, trades, and breakdowns. This file is the contract between the backtest engine and the UI.

## Writing a New Strategy

### 1. Create the script

```python
#!/usr/bin/env python3
"""One-line description of strategy."""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Cloud container fallback (scripts run from /session/scripts/ but libs are at /session/)
if "/session" not in sys.path and os.path.isdir("/session/lib"):
    sys.path.insert(0, "/session")

from lib.cr_client import CetaResearch
from engine.charges import calculate_charges
from lib.backtest_result import BacktestResult, SweepResult

CAPITAL = 10_000_000
SLIPPAGE = 0.0005  # 5 bps
```

### 2. Fetch data

Use `CetaResearch.query()` for data. Always add a warmup period for indicators.

```python
cr = CetaResearch()
sql = """SELECT date_epoch, open, high, low, close, volume
         FROM nse.nse_charting_day
         WHERE symbol = 'NIFTYBEES'
           AND date_epoch >= {start} AND date_epoch <= {end}
         ORDER BY date_epoch"""
results = cr.query(sql, timeout=600, limit=10000000, verbose=True,
                   memory_mb=16384, threads=6)
```

### 3. Simulate with BacktestResult

```python
result = BacktestResult(
    strategy_name="my_strategy",
    params={"lookback": 20, "threshold": 5},
    instrument="NIFTYBEES",
    exchange="NSE",
    capital=CAPITAL,
    slippage_bps=5,
    description="Buy when RSI < 30, sell when RSI > 70",
)

# During simulation loop:
for i in range(start_idx, len(data)):
    # ... your entry/exit logic ...

    # Record completed trades
    if sold_today:
        result.add_trade(
            entry_epoch=entry_epoch, exit_epoch=exit_epoch,
            entry_price=entry_price, exit_price=exit_price,
            quantity=qty, side="LONG",
            charges=buy_charges + sell_charges,
            slippage=buy_slippage + sell_slippage,
        )

    # Record daily portfolio value (EVERY day)
    result.add_equity_point(epoch, portfolio_value)
```

### 4. Set benchmark and save

```python
# Buy-and-hold benchmark
bm_values = [close[i] / close[start] * CAPITAL for i in range(start, end)]
result.set_benchmark_values(bm_epochs, bm_values)

# Compute metrics and save
result.compute()
result.save("result.json")
result.print_summary()
```

### 5. For parameter sweeps, use SweepResult

```python
sweep = SweepResult("my_strategy", "NIFTYBEES", "NSE", CAPITAL)

for lookback in [10, 20, 30]:
    for threshold in [3, 5, 7]:
        r = simulate(data, start_idx, bm_epochs, bm_values,
                     lookback=lookback, threshold=threshold)
        sweep.add_config({"lookback": lookback, "threshold": threshold}, r)

sweep.print_leaderboard(top_n=20)
sweep.save("result.json", top_n=20, sort_by="calmar_ratio")
```

SweepResult stores summary metrics for ALL configs but only full detail (equity curves, trades, monthly/yearly breakdowns) for the top N. This keeps the output under 50 MB even for 2000+ config sweeps.

## Execution Rules (Non-Negotiable)

These rules prevent the biases that inflated our early results by 15-20pp CAGR.

### MOC Execution Model

Signal from today's close, execute at tomorrow's open. Never use same-bar entry.

```python
# CORRECT: signal → pending → execute next bar
if signal_triggered(close[i]):
    pending_buy = True          # signal at today's close

# Next iteration:
if pending_buy:
    buy_at(open[i])             # execute at next day's open
    pending_buy = False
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
value and the configured `static.slippage_rate` (5 bps by default).

### Integer Quantities

No fractional shares.

```python
qty = int(cash_to_invest / price)  # not cash_to_invest / price
```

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
  "version": "1.0",
  "type": "single",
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

- `benchmark` and `comparison` are `null` unless `set_benchmark_values()` was given a value for each equity-curve point, on the curve's own epochs (it refuses any other series). Each `equity_curve` point then carries the benchmark's `benchmark` value too. `beta`, `alpha` and `correlation` need 20 periods. The EOD pipeline sets a series only when `static.benchmark` names one (`engine/benchmark.py`).
- A trade's `charges` and `slippage` each cover its entry and exit, `net_pnl` is `gross_pnl` less both, and `costs` sums them over the trades.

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
      "equity_curve": [],
      "trades": [],
      "monthly_returns": {},
      "yearly_returns": [],
      "costs": {}
    }
  ]
}
```

The engine's pipelines (`engine/pipeline.py`, `intraday_pipeline.py`, `intraday_breakout_pipeline.py`) add two keys; nothing else changes, and a result without them still reads the same:

- `provenance`, after `meta`: what produced the result (`lib/provenance.py`).
  - `engine`: `commit`, and `source` `"ENGINE_SHA"` (the platform image's stamp next to `run.py`) or `"git"` (a checkout, with `dirty` true for uncommitted changes to tracked files); all `null` when neither says.
  - `image_digest`: the `sha256:` digest of the platform image the run used, from `BACKTESTER_IMAGE`; `null` outside the platform.
  - `provider`: the class of the data provider that fetched prices, such as `NseChartingDataProvider`; `null` for the intraday pipelines.
  - `config`: the input config with every default filled in (EOD), or the config file as read (intraday).
  - `fetches`: one entry per data API query: `tables` it names, `rows` returned, `first_date` and `last_date` of its first date column (`DATE_COLUMNS` in `lib/provenance.py`), `truncated` (`true` when its row count equals its row limit, the API says a limit applied, or the API counted more rows than came back; `false` when the API says no limit applied; `null` when unknown) and `task_id`.
  - `repairs`: on `nse_charting_repaired`, what `engine/charting_repairs.py` changed: `split_events` (`raw` and `double`), `dropped_bars` and `split_symbols` (symbols split into separate instruments at a gap over a year); `null` on every other provider.
  - `started_at`, `seconds`, `peak_rss_mb`, `peak_child_rss_mb`: when the run started, how long it took from the first fetch on, and the peak memory of the process and of its largest child, in MiB.
- `param_values`, in each `all_configs` and `detailed` row of an EOD sweep, after `params`: the row's value of every scanner, entry, exit and simulation param, the values its `config_id` stands for (`scripts/decode_config_id.py` gives the same).

An EOD run whose `static.benchmark` names one adds `meta.benchmark`: `ref` (the config's reference), `name` (an index's name from `fmp.index_list`, a symbol's own symbol), `kind` (`index` or `symbol`), `table` (where its prices came from), `currency`, `dividends` (how dividends stand on each side, and for a symbol how splits and demergers do), `base_date` (the trade date of the close every value is measured from), `filled_sessions` (run sessions the series missed, which take the last close; 0 when there is no benchmark), `risk_free_rate` (the annual rate alpha is measured over) and `reason`: `null`, or why the result carries no benchmark (`engine/benchmark.py`'s fixed texts).

## Running Remotely

### Setup (once)

```bash
# Create project and upload all files
python run_remote.py --setup
```

This creates `.remote_project.json` with the project ID. Don't commit this file. The runner uploads all scripts, `lib/`, and `engine/` files, and injects your API key (from `CR_API_KEY` env var) before each run.

Optionally, if you've connected GitHub OAuth on cetaresearch.com, you can use git-sync:

```bash
python run_remote.py --setup --repo https://github.com/ceta-research/strategy-backtester
```

### Running

```bash
# Standard run (syncs changed files first)
python run_remote.py scripts/buy_2day_high.py

# Custom resources for heavy sweeps
python run_remote.py scripts/buy_2day_high.py --timeout 600 --ram 8192

# Skip file sync (use project files as-is)
python run_remote.py scripts/buy_2day_high.py --no-sync

# Save to specific path
python run_remote.py scripts/buy_2day_high.py -o results/niftybees_sweep.json
```

### What happens

1. `run_remote.py` uploads changed files (hash-based diff, only modified files)
2. Injects `.env` with `CR_API_KEY` so the container can fetch data
3. Submits `run_project(entry_path="scripts/buy_2day_high.py")`
4. Script runs on prod (fetches data via CR API, simulates, writes result.json)
5. Runner downloads result.json to `results/` locally

### Resource defaults

| Resource | run_remote.py | cloud_sweep (intraday) | cloud_sweep_eod |
|----------|--------------|----------------------|----------------|
| CPU | -- | 16 | 16 |
| RAM | 4096 MB | 61440 MB (60GB) | 61440 MB (60GB) |
| Timeout | 600s | 43200s (12hr) | 43200s (12hr) |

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

## Reference Implementations

- **Standalone script:** `scripts/buy_2day_high.py` (copy and modify entry/exit logic)
- **Pipeline signal generator:** `engine/signals/ibs_reversion.py` (simplest full example)
- **Pipeline wrapper:** `engine/signals/eod_technical.py` (wraps existing scanner/order_gen)

---

## Pipeline Approach (EOD)

The pipeline approach is the main path for UI integration. Strategies are YAML-configured, run via `run.py`, and output standardized SweepResult JSON. Use this for strategies that need config sweeps, multi-exchange support, or will be exposed in the UI.

### Architecture

```
strategies/my_strategy/config.yaml   <- YAML config (sweepable params)
    |
engine/signals/my_strategy.py        <- Signal generator (entry/exit logic)
    |
engine/pipeline.py                   <- Orchestrator (data fetch -> signals -> rank -> simulate)
    |
engine/simulator.py                  <- Position-level simulator (charges, margin, trade log)
    |
lib/backtest_result.py               <- SweepResult output (metrics, equity curves, trades)
```

### Step 1: Create the signal generator

Create `engine/signals/my_strategy.py`:

```python
"""My Strategy signal generator.

Entry: <describe entry condition>
Exit: <describe exit condition>
"""

import time
import polars as pl

from engine.config_loader import (
    get_scanner_config_iterator,
    get_entry_config_iterator,
    get_exit_config_iterator,
)
from engine.signals.base import register_strategy, apply_liquidity_filter, add_next_day_values


class MyStrategySignalGenerator:

    def generate_orders(self, context: dict, df_tick_data: pl.DataFrame) -> pl.DataFrame:
        print("\n--- My Strategy Signal Generation ---")
        t0 = time.time()

        # Phase 1: Scanner (liquidity filter -- shared utility)
        df = apply_liquidity_filter(df_tick_data, context)

        # Phase 2: Compute indicators (using prefetch period for warmup)
        df = add_next_day_values(df)

        # Phase 3: Generate orders for each entry x exit config combo
        all_orders = []

        for entry_cfg in get_entry_config_iterator(context):
            for exit_cfg in get_exit_config_iterator(context):
                # Your entry/exit logic here.
                # Filter df to rows matching entry conditions.
                # Set exit_epoch/exit_price based on exit conditions.
                #
                # Each order must have:
                #   instrument, entry_epoch, exit_epoch,
                #   entry_price, exit_price,
                #   scanner_config_ids, entry_config_ids, exit_config_ids

                df_signals = df.filter(
                    pl.col("scanner_config_ids").is_not_null()
                    # & <your entry condition>
                )

                df_orders = df_signals.select([
                    pl.col("instrument"),
                    pl.col("next_epoch").alias("entry_epoch"),
                    # exit_epoch: computed from your exit logic
                    pl.col("next_open").alias("entry_price"),
                    # exit_price: computed from your exit logic
                    pl.col("scanner_config_ids"),
                    pl.lit(str(entry_cfg["id"])).alias("entry_config_ids"),
                    pl.lit(str(exit_cfg["id"])).alias("exit_config_ids"),
                ])

                all_orders.append(df_orders)

        if not all_orders:
            return pl.DataFrame()

        result = pl.concat(all_orders, how="diagonal")
        print(f"  Signal gen: {result.height} orders in {round(time.time() - t0, 2)}s")
        return result


# Register so pipeline.py can find it via strategy_type
register_strategy("my_strategy", MyStrategySignalGenerator)
```

### Step 2: Register the import in pipeline.py

Add one line to `engine/pipeline.py` imports (around line 47):

```python
import engine.signals.my_strategy  # noqa: F401
```

### Step 3: Create the YAML config

Create `strategies/my_strategy/config.yaml`:

```yaml
static:
  strategy_type: my_strategy     # must match register_strategy() name
  start_margin: 1000000
  start_epoch: 1262304000        # 2010-01-01
  end_epoch: 1735689600          # 2025-01-01
  prefetch_days: 400             # warmup for indicators

scanner:
  instruments:
    - [{exchange: NSE, symbols: []}]   # empty = all symbols on exchange
  price_threshold: [50]
  avg_day_transaction_threshold:
    - {period: 125, threshold: 70000000}
  n_day_gain_threshold:
    - {n: 360, threshold: 0}

entry:
  my_param_1: [10, 20]          # list = sweep these values
  my_param_2: [0.05]            # single-element list = fixed

exit:
  stop_pct: [0.05, 0.08]
  max_hold_days: [10, 20]

simulation:
  default_sorting_type: [top_gainer]
  order_sorting_type: [top_gainer]
  order_ranking_window_days: [30]
  max_positions: [10]
  max_positions_per_instrument: [1]
  order_value_multiplier: [1]
  max_order_value:
    - {type: fixed, value: 50000}
```

Every list value is swept. The pipeline runs all combinations:
`scanner x entry x exit x simulation` configs.

### Step 4: Run

```bash
# Local
python run.py --strategy my_strategy
python run.py --strategy my_strategy --output results/my_strategy.json

# Cloud (EOD)
python scripts/cloud_sweep_eod.py strategies/my_strategy/config.yaml

# Custom config file
python run.py --config path/to/custom_config.yaml
```

### Step 5: Add tests

Add a mock test to `tests/test_intraday_pipeline.py` (for intraday) or create `tests/test_my_strategy.py`:

```python
def test_my_strategy_generates_orders():
    """Verify signal generator produces valid orders from synthetic data."""
    # Create synthetic OHLCV DataFrame
    # Load config, build context
    # Call signal_gen.generate_orders(context, df)
    # Assert orders have required columns and non-zero height
```

### Pipeline vs Standalone: When to use which

| | Pipeline (`run.py`) | Standalone (`scripts/`) |
|---|---|---|
| Config sweeps | YAML-driven, automatic | Manual loops |
| UI integration | Yes (SweepResult output) | Yes (same output) |
| Multi-exchange | Built-in scanner | Manual |
| Simulator | Position-level with charges | You write the loop |
| Best for | Stock-picking strategies with scanner filters | Index/ETF, cross-asset, custom sim logic |

### Pipeline Checklist

- [ ] Signal generator in `engine/signals/my_strategy.py`
- [ ] `register_strategy("my_strategy", MyClass)` at bottom of file
- [ ] Import added to `engine/pipeline.py`
- [ ] `strategies/my_strategy/config.yaml` with `strategy_type: my_strategy`
- [ ] Orders have all required columns (instrument, entry/exit epoch/price, config IDs)
- [ ] Entry uses next-day open (`next_open`), not same-day close (MOC execution)
- [ ] Tests added
- [ ] Works locally: `python run.py --strategy my_strategy`

## Metrics Reference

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
| Win Rate | `win_rate` | Winning trades / total trades |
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
