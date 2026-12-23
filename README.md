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

<<<<<<< HEAD
See the [engine strategy guide](docs/ENGINE_STRATEGY_GUIDE.md) to add a signal generator. The [backtest guide](docs/BACKTEST_GUIDE.md) covers execution rules and result formats.

## Local parquet runs

The [standalone runners](prod_runner/CLAUDE.md) read from `data/` in the working directory. Set `BACKTEST_DATA_DIR` to use another directory. They don't need an API key.
=======
[Evaluate a JSON rule at a historical close](templates/rules/README.md) to see the target weights and which branches the rule took.

To try a signal offline, [package a Python function and run it on as-of inputs](templates/python_signal/README.md). The example returns typed target weights and needs no API key.

See [docs/BACKTEST_GUIDE.md](docs/BACKTEST_GUIDE.md) for the full guide: architecture, writing strategies (standalone and pipeline), execution rules, output schema, and metrics reference.
>>>>>>> origin/main

## License

MIT
