# Strategy Backtester: Engine Strategy Guide

How to implement, configure, and optimize strategies in the strategy-backtester pipeline.

## 1. Architecture Overview

```
YAML Config → Data Fetch → Signal Generation → Scanner Filter → Order Ranking → Simulation → Metrics
```

**Key files:**
- `engine/pipeline.py` -- orchestrator
- `engine/signals/*.py` -- signal generators (one per strategy)
- `engine/config_loader.py` -- YAML parsing + config builders
- `engine/simulator.py` -- position-level simulation with broker charges
- `engine/signals/base.py` -- shared utilities (TSL, scanner, direction score, fundamentals)
- `lib/backtest_result.py` -- BacktestResult + SweepResult

**Config structure:**
```yaml
static:     # Fixed params: strategy_type, start/end epoch, capital, data provider
scanner:    # Liquidity filter: exchange, price threshold, avg turnover
entry:      # Strategy-specific entry params (each value is a LIST for sweeping)
exit:       # Exit params: TSL, max hold days
simulation: # Position sizing: max_positions, order_value, sorting
```

Total configs = product of all list lengths across all sections.

## 1b. Pipeline and standalone scripts

Use the pipeline for YAML sweeps and the shared position simulator. To try a different execution model, a standalone script can load data and simulate trades directly. For example, [the intraday breakout runner](../prod_runner/intraday_breakout_prod.py) reads local parquet files. Its [config](../prod_runner/config_r0.yaml) belongs to that runner and won't work with `run.py`.

When comparing results, check when each implementation selects its universe. A filter based on turnover across the whole backtest can use future data and admit trades on illiquid days. The pipeline scanner checks liquidity per day.

## 2. Implementing a New Strategy

Follow [momentum top gainers](../engine/signals/momentum_top_gainers.py) as a working example. Give your strategy its own name and use it consistently in the following steps.

### Step 1. Create a signal generator

Add a module under `engine/signals/`. In the example, `MomentumTopGainersSignalGenerator` implements these methods.

- `build_entry_config` and `build_exit_config` return dictionaries of lists. Supply defaults for omitted keys. Each list participates in the sweep. A config key they don't return is refused at load.
- `generate_orders(context, df_tick_data)` runs the scanner and computes indicators. Use `add_next_day_values` to get the next open for entries. Iterate over entry and exit configs, then pass the collected rows and elapsed time to `finalize_orders`.

Each order carries `instrument`, `entry_epoch`, `exit_epoch`, `entry_price`, `exit_price`, `entry_volume`, `exit_volume`, `scanner_config_ids`, `entry_config_ids` and `exit_config_ids`.

### Step 2. Register the generator

Call `register_strategy` at module scope. The example ends with this line.

```python
register_strategy("momentum_top_gainers", MomentumTopGainersSignalGenerator)
```

Import your module in `engine/signals/__init__.py` so registration happens when the pipeline starts. The corresponding import for this example is already there.

```python
from engine.signals import momentum_top_gainers  # noqa: F401
```

### Step 3. Add a YAML config

Start with [the small sweep](../strategies/momentum_top_gainers/config_quick.yaml). Set `static.strategy_type` to your registered name. Put a `config.yaml` in your strategy's directory directly under `strategies/` for discovery by `run.py --list`. Other filenames work with `--config`.

### Step 4. Run and test

From the repository root, the first command decodes a sweep row offline. The other two fetch data and need `CR_API_KEY`. The last runs the full sweep.

```bash
python scripts/decode_config_id.py strategies/momentum_top_gainers/config_quick.yaml 1_1_1_1
python run.py --config strategies/momentum_top_gainers/config_quick.yaml --output result.json
python run.py --strategy momentum_top_gainers
```

Use synthetic bars to test the entry timing and exit price before running a full sweep. See `tests/test_pipeline.py` for a local data provider.

## 3. Parameter Optimization Methodology

**Full runbook:** See `docs/OPTIMIZATION_RUNBOOK.md` for the complete step-by-step process, shared priors, analysis methods, and per-strategy tracking templates.

### Quick Summary

| Round | Goal | Configs | Method |
|-------|------|---------|--------|
| Round 0 | Baseline | 1 | All params at known-good defaults |
| Round 1 | Sensitivity | ~90 | Sweep one param at a time (8-10 values), classify as IMPORTANT / INSENSITIVE / MONOTONIC |
| Round 2 | Interactions | ~250 | Cross 3-5 IMPORTANT params (3-5 values each near Round 1 peaks) |
| Round 3 | Robustness | ~100 | Perturb top configs +/-15%, pick CENTER of stable region |
| Round 4 | Validation | varies | OOS split, walk-forward, deflated Sharpe, cross-exchange (optional) |

**Key principle:** Pick the center of a robust region, not the single best point. The best in-sample config is almost always overfit.

### Worked Example: momentum_top_gainers Optimization

**Round 1 (762 configs, 4 parallel 1D sweeps):**
Each sweep varies one dimension across extreme-to-extreme range. Results:
- Identified 3 important params: lookback (bell curve at 189d), rebalance (spike at 42d), TSL (peak Calmar at 22%)
- Identified 1 monotonic param: positions (keeps improving to 40, needs extended range)
- Identified 2 insensitive params: top_n% (flat 10-50%), hold (broad peak 126-504d)
- Identified 1 moderate param: direction threshold (peak at 0.45-0.50)

**Round 2 (972 configs, crossing important params):**
Swept lookback x top_n x rebalance x direction_threshold (3-5 values each near Round 1 peaks), with TSL and positions. Confirmed:
- 42d rebalance dominates (avg Calmar 0.52 vs 0.27-0.32 for others)
- Direction threshold 0.50 optimal
- 189d lookback confirmed

**Result: 3 config profiles emerged:**

| Profile | CAGR | MDD | Calmar | Trades | Key params |
|---------|------|-----|--------|--------|------------|
| Aggressive | 20.2% | -24.6% | 0.82 | 134 | TSL=35%, pos=12 |
| Balanced | 17.8% | -22.6% | 0.79 | 186 | TSL=22%, pos=12 |
| Conservative | 15.3% | -19.3% | 0.79 | 408 | TSL=22%, pos=30 |

All three share: mom=189d, rebal=42d, dir>0.45-0.50, hold=378d.

### How Many Configs Per Run?

The bottleneck is data fetch (~60s) + signal generation (~1-10s per entry config) + simulation (~0.1-0.5s per config).

| Total configs | Signal gen time | Sim time | Total (approx) |
|---------------|-----------------|----------|-----------------|
| 12 | ~2 min | ~2s | ~2 min |
| 100 | ~5 min | ~20s | ~5 min |
| 400 | ~10 min | ~2 min | ~12 min |
| 1000 | ~20 min | ~5 min | ~25 min |
| 3000 | ~60 min | ~15 min | ~75 min |

**Practical limit:** 500-1000 configs per run is comfortable. Beyond 2000, consider splitting into focused runs.

**Signal gen scaling:** Each unique entry config re-computes indicators and walks forward all orders. Exit configs are cheap (same orders, different walk-forward params). So 3 entry configs x 100 exit configs (300 total) is much faster than 100 entry configs x 3 exit configs (also 300 total).

## 4. Common Patterns

The filter snippets use the data frames and current `epoch` from the signal generator. The walk-forward example runs on its own.

### Direction Score Filter

Market breadth filter that gates entries based on what fraction of stocks are above their N-day MA. Ported from ATO_Simulator.

```python
from engine.signals.base import compute_direction_score

# Pre-compute once
direction_scores = compute_direction_score(df_tick_data, n_day_ma=3)
# direction_scores[epoch] = 0.65 means 65% of stocks in uptrend

# Gate entries
allow_entry = direction_scores.get(epoch, 0) > threshold
```

Config params: `direction_score_n_day_ma` (MA period), `direction_score_threshold` (min fraction, 0=disabled).

### Regime Filter

An empty instrument or a nonpositive period disables the filter. Otherwise the benchmark must close above its SMA on the signal day. A missing instrument stops the run and names it. A missing or invalid close blocks entries for that day and can't trigger a forced exit. The average uses the last valid closes.

```python
from engine.signals.base import build_regime_filter
bull_epochs = build_regime_filter(df_tick_data, "NSE:NIFTYBEES", 200)
allow_entry = bull_epochs is None or epoch in bull_epochs
```

### Walk-Forward Exit (TSL)

The helper takes a fraction. Divide the YAML value `trailing_stop_pct` by 100. Here the close falls from 110 to 87, triggering the 20% stop. The order fills at the next open of 85.

```python
from engine.signals.base import walk_forward_exit

epochs = [0, 86400, 172800]
exit_epoch, exit_price = walk_forward_exit(
    epochs, [110, 87, 90], start_idx=0,
    entry_epoch=epochs[0], entry_price=100, peak_price=100,
    trailing_stop_fraction=0.20, max_hold_days=378,
    opens=[100, 109, 85],
    require_peak_recovery=False,
)
assert (exit_epoch, exit_price) == (172800, 85)
```

- `require_peak_recovery=True`: TSL only activates after price recovers to `peak_price` (dip-buy strategies)
- `require_peak_recovery=False`: TSL active immediately from entry (breakout/momentum strategies)

### Period-Average Turnover Filter

Fixed universe based on average turnover across the entire sim range. Matches standalone behavior.

```python
period_avg = (
    df_ind.group_by("instrument", maintain_order=True).agg(
        (pl.col("close") * pl.col("volume")).mean().alias("avg_turnover"),
        pl.col("close").mean().alias("avg_close"),
    )
    .filter((pl.col("avg_turnover") > 70_000_000) & (pl.col("avg_close") > 50))
)
period_universe_set = set(period_avg["instrument"].to_list())
```

### MOC Execution Model

Signal evaluated at close[T], entry at open[T+1]. This is the standard for honest backtesting. Use `add_next_day_values()` to get next-day open/volume.

## 5. Registered Strategies

| Strategy | Type | Key Idea |
|----------|------|----------|
| `eod_technical` | Breakout | N-day high + direction score |
| `momentum_dip_quality` | Dip-buy | Quality + momentum universe, buy dips, TSL exit |
| `momentum_top_gainers` | Momentum | Buy trailing top gainers at rebalance, TSL exit |
| `momentum_rebalance` | Momentum | Pure Jegadeesh-Titman, exit at next rebalance |
| `momentum_cascade` | Momentum | Accelerating momentum + breakout |
| `connors_rsi` | Mean reversion | RSI(2) oversold + SMA trend |
| `enhanced_breakout` | Breakout | Multi-layer: quality + momentum + volume + fundamentals |
| `quality_dip_buy` | Dip-buy | Quality gate + dip from peak |
| `factor_composite` | Factor | Multi-factor ranking (momentum + profitability + value) |

See `engine/signals/__init__.py` for all registered generators.

## 6. Interpreting Results

### Key Metrics

| Metric | Good | Great | What it means |
|--------|------|-------|---------------|
| CAGR | >10% | >15% | Compound annual growth (after costs) |
| Max Drawdown | >-30% | >-20% | Worst peak-to-trough decline |
| Calmar | >0.3 | >0.5 | CAGR / abs(MDD). Risk-adjusted return |
| Sharpe | >0.7 | >1.0 | Return per unit volatility |
| Sortino | >1.0 | >1.5 | Return per unit downside volatility |
| Win Rate | >45% | >55% | Fraction of profitable trades |

### Red Flags

- Calmar >1.0 with <100 trades: likely overfit or data artifact
- Win rate >65% with high CAGR: suspiciously good, check for look-ahead bias
- Huge gap between top config and median: fragile optimum, overfitting risk
- Works only on one exchange/period: regime-specific, not generalizable

## 7. File Structure

```
strategy-backtester/
  engine/
    pipeline.py              # Main orchestrator
    config_loader.py         # YAML config parsing
    config_sweep.py          # Cartesian product iterator
    simulator.py             # Position simulation
    ranking.py               # Order ranking
    data_provider.py         # CR API / Bhavcopy / NSE data
    signals/
      base.py                # Protocol + shared utilities
      momentum_top_gainers.py
      momentum_dip_quality.py
      ...
  strategies/
    momentum_top_gainers/
      config_champion.yaml   # Best single config
      config.yaml            # Standard sweep
      config_sweep_*.yaml    # 1D parameter sweeps
    ...
  lib/
    backtest_result.py       # BacktestResult + SweepResult
    cr_client.py             # Ceta Research API client
  run.py                     # CLI entry point
```
