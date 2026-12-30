# strategy-backtester

Position-level trading backtester with a pipeline architecture: YAML config, data fetch, signal generation, ranking, simulation, and standardized metrics output.

Run an existing YAML config or add a signal generator in [engine/signals/](engine/signals/).

## Setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

You need a [Ceta Research](https://cetaresearch.com) API key to fetch data. Sign up, then go to Settings > API Keys.

```bash
export CR_API_KEY=your_key_here
```

Check your account's [resource limits](https://cetaresearch.com/pricing) before running a large sweep.

## Quick start

Run these commands from the repository root. You can list strategies and inspect a sweep without an API key.

```bash
python run.py --list
python scripts/decode_config_id.py templates/eod/config.yaml 1_1_1_1
```

With `CR_API_KEY` set, run a backtest locally or submit the same config to cloud compute.

```bash
python run.py --config templates/eod/config.yaml --output result.json
python run_remote.py templates/eod/config.yaml -o results/eod.json
```

Use `--strategy` for names printed by `--list`, for example `python run.py --strategy momentum_top_gainers`. This runs the full sweep in `strategies/momentum_top_gainers/config.yaml`. For a smaller sweep, pass `--config strategies/momentum_top_gainers/config_quick.yaml`.

[Estimate implementation shortfall](docs/BACKTEST_GUIDE.md#estimate-implementation-shortfall) on a saved trade list to see which trades a volume ceiling would limit and how slippage changes costs. This works offline.

## Project structure

```
engine/             Pipeline engine (data fetch, simulation, ranking)
engine/signals/     Signal generators (one per strategy)
lib/                Shared libraries (API client, metrics, output format)
strategies/         YAML configs for pipeline strategies
scripts/            Analysis, sweeps and cloud execution
prod_runner/        Standalone runners for local parquet data
docs/               Development guide and output schema
```

## Writing a strategy

[Evaluate a factor against forward returns](docs/BACKTEST_GUIDE.md#evaluate-a-factor-against-forward-returns) to compare score buckets and rank correlations by date using your own data.

[Evaluate a JSON rule at a historical close](templates/rules/README.md) to see the target weights and which branches the rule took.

To try a signal offline, [package a Python function and run it on as-of inputs](templates/python_signal/README.md). The example returns typed target weights and needs no API key. Then [backtest it over a date range](docs/PYTHON_SIGNALS.md).

See the [engine strategy guide](docs/ENGINE_STRATEGY_GUIDE.md) to add a signal generator. The [backtest guide](docs/BACKTEST_GUIDE.md) covers execution rules and result formats. To run a strategy written as a JSON rule instead of Python, see [strategy rules](docs/STRATEGY_RULES.md).

## Local parquet runs

The [local runners](prod_runner/) read from `data/` in the working directory. Set `BACKTEST_DATA_DIR` to use another directory. They need Polars and PyYAML and run without an API key.

The runners import the engine's breakout calculations and fees. To move them to an offline machine, run this command from the repo root and unpack the archive there. Keep the three folders side by side.

```bash
git archive --format=zip -o runners.zip HEAD prod_runner engine lib
```

Pass [the baseline config](prod_runner/config_r0.yaml) or [the sweep config](prod_runner/config_r1_sweep.yaml) directly to [intraday_breakout_prod.py](prod_runner/intraday_breakout_prod.py). These configs use the local runner's own format.

The local breakout runner uses the signal day's minute bars for its breakout price. It applies slippage and starts checking exits on the bar after entry. The API pipeline uses the daily high, checks exits from the entry bar and follows the exchange calendar.

The [multi-day pairs backtest](docs/BACKTEST_GUIDE.md#model-borrow-in-a-multi-day-pair) accepts daily borrow rates and share limits for the short leg.

## License

MIT
