# Regression snapshots

## Offline pull request checks

Every pull request runs two checks on Python 3.12. To reproduce them from
the repository root, install `requirements.txt`, `pytest` and
`"setuptools>=77"`, then run

```bash
python -m pytest tests studies/catalog_realism -q
python -m tests.regression.synthetic
python -m tests.regression.snapshot compare synthetic_momentum_cascade results/regression/synthetic_momentum_cascade.json
```

The `pytest` check runs the first command. The `regression-compare` check
runs the other two. Neither needs an API key.

The [synthetic run](../synthetic.py) uses the Momentum Cascade test config
and seven generated price series from [tests/synth.py](../../synth.py).
Two price drops give the run both winning and losing trades. Engine
`73ef217` produced 34 trades and 12 numeric metrics. The result stays in
`results/` and doesn't enter the catalog.

If the comparison fails, inspect the trades and equity curve before
accepting a change. For an intentional change, explain the difference in
the PR and update only the synthetic pin with

```bash
python -m tests.regression.snapshot capture results/regression/synthetic_momentum_cascade.json synthetic_momentum_cascade
```

## Historical snapshots

Captured on 2026-12-30 with engine commit `129696ec05b4b12b777772813a0c07df0f5fa9fe`
and that day's `nse.nse_charting_day` data. The three YAML files below
have the same settings as their counterparts at `1b572ce`.

The April EOD pin came from an earlier champion with different settings
and 833 trades. This pin uses the [archived EOD config](../../../strategies/eod_breakout/experiments/config_champion_pre_2026-04-27.yaml)
from the [23 April run](../../../strategies/eod_breakout/OPTIMIZATION.md#promotion-history).
The current EOD `config_champion.yaml` has changed again.

| Snapshot | Config ID | CAGR | Calmar | Sharpe | Trades |
|---|---|---:|---:|---:|---:|
| `eod_breakout_champion` | `1_1_1_1` | 11.80% | 0.323 | 0.328 | 1,795 |
| `enhanced_breakout_round2` | `1_9_11_1` | 12.71% | 0.579 | 0.426 | 332 |
| `momentum_cascade_champion` | `1_1_1_1` | 14.14% | 0.428 | 0.422 | 681 |

Enhanced Breakout runs all 216 combinations. The snapshot takes the first
detailed row, which has the highest Calmar ratio. The April winner,
`1_6_11_1`, now ranks fourth.

These runs rank missing values last, deduct slippage from each trade's net
profit and include final sale costs in the equity curve. The NSE risk-free
rate for Sharpe and Sortino is 6.5%.

Use these numbers only to check engine changes. The historical windows
include [unadjusted splits and other charting errors](../../../studies/long_window/RESULTS.md).
Momentum Cascade starts in 2005, before the first NIFTY 50 close in the
benchmark data (2007-09-17). It reports `benchmark_unreadable`. None of
the pinned metrics needs the benchmark.

## Reproduce the pins

These commands replace the pre-flight in the historical
[optimization prompt](../../../docs/OPTIMIZATION_PROMPT.md#pre-flight-checks).
Use the archived EOD config and expect all three comparisons to pass.

From the repository root, activate the Python environment and set
`CR_API_KEY` for the data queries. The results stay under `results/`,
which Git ignores.

```bash
python run.py --config strategies/eod_breakout/experiments/config_champion_pre_2026-04-27.yaml --output results/eod_breakout/champion_pre_2026-04-27.json
python -m tests.regression.snapshot compare eod_breakout_champion results/eod_breakout/champion_pre_2026-04-27.json

python run.py --config strategies/enhanced_breakout/config_round2.yaml --output results/enhanced_breakout/round2.json
python -m tests.regression.snapshot compare enhanced_breakout_round2 results/enhanced_breakout/round2.json

python run.py --config strategies/momentum_cascade/config_champion_2005.yaml --output results/momentum_cascade/champion_2005_2026.json
python -m tests.regression.snapshot compare momentum_cascade_champion results/momentum_cascade/champion_2005_2026.json
```

## Review drift before capturing

`compare` checks the 12 metrics in [`PINNED_FIELDS`](../snapshot.py).
It exits 0 when they match and 2 when a value is non-finite, changes to
or from null, or exceeds both tolerances (absolute `1e-6`, relative `1e-4`).
It doesn't check config identity. Verify the input and the selected row
when you review a result.

A split adjustment can change past prices without changing the fetch dates
or row count. If a pin fails, compare the code before and after your change
on the same day's data.

1. Run the same YAML on the commit immediately before your change and on
   your changed code, back to back. Save both results under distinct names.
2. From the changed checkout, capture the earlier result under an unused
   temporary name and compare the new result against it. For example, with
   both files in this checkout's `results/` directory, run

   ```bash
   python -m tests.regression.snapshot capture results/before.json eod_control
   python -m tests.regression.snapshot compare eod_control results/after.json
   ```

3. Delete `tests/regression/snapshots/eod_control.json` after the comparison,
   even if it fails. Keep the committed pins intact.

If the control matches, your change didn't move the metrics on that day's
data. If it differs, check for a feed update between runs and inspect the
selected rows, equity curves and trades. Fix unintended changes before
updating a pin. Only capture a permanent replacement after you've reviewed
and accepted the result.

```bash
python -m tests.regression.snapshot capture <result.json> <snapshot_name>
```
