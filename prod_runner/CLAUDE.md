# prod_runner/

Standalone intraday runners for the machine that holds the NSE daily and minute parquet data. They call no API and import nothing from `engine/` or `lib/`: only polars, pyyaml and the standard library.

## Local files

Point `BACKTEST_DATA_DIR` at the directory containing both trees below. By default the runners use `data/` under the working directory.

```text
data_source=nse/charting/granularity=day/*.parquet
data_source=fmp/tick_data/stock/granularity=1min/exchange=NSE/*.parquet
```

Run from the repository root with the virtual environment active and local data in place.

```bash
python prod_runner/intraday_breakout_prod.py prod_runner/config_r0.yaml --output r0.json
python prod_runner/open_low_meanrev_prod.py
```

The second command imports the first runner's loaders and charges and writes `open_low_meanrev_r0.json` in the working directory. You can also copy the two scripts and their configs together to the data machine.

`config_r0.yaml` runs one config. `config_r1_sweep.yaml` sweeps the Cartesian product of lists. The standalone CLI flattens the sections `static`, `universe`, `daily_signal`, `intraday_entry`, `intraday_exit` and `simulation` into one dict. Use this runner for those configs. The engine's `run.py` expects a different format.

## What it mirrors from engine/
The runner keeps local copies so it can run on a machine without the engine. `tests/test_prod_runner.py` compares charges, regime days and universe selection against the engine.
- `nse_intraday_charges` and its seven `NSE_*` rate constants copy `engine/charges.py`. Identical today.
- `compute_regime_hysteresis` copies `compute_internal_regime_epochs_hysteresis` in `engine/internal_regime.py`. Same bull days today; it takes a boolean `scanner_pass` column where the engine takes `scanner_config_ids`.
- `select_universe`, `compute_daily_signals` and `simulate_intraday_day` rework the functions of the same name in `engine/intraday_breakout_pipeline.py`; `run_pipeline` reworks its `run_intraday_breakout_pipeline`. They have drifted: only the prod copy models `slippage_bps`, and its `compute_daily_signals` takes precomputed regime days instead of regime parameters.
- A change to engine charges or the regime doesn't reach this folder. Make it in both places.

## Check (from the repo root)
- `.venv/bin/python -m py_compile prod_runner/*.py`
- `.venv/bin/python -m pytest tests/test_prod_runner.py -q`

## What depends on it

The tuning scripts in `strategies/intraday_breakout/tuning/` and the NSE pair scripts in `strategies/pair_trading/` locate `prod_runner/` relative to their own files. They write JSON in the working directory. Run `discovery.py` and both pair simulations from the same directory so they share `pair_discovery_phase1.json`. These three scripts also need `statsmodels`. The US gap-fade script uses the same minute tree with `exchange=NYSE` and `exchange=NASDAQ`.

## Gotchas
- `intraday_breakout_prod.py` loads the whole date range into memory with no chunking. The engine version fetches month by month.
