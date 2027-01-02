# strategy-backtester

## Before you change anything

- Any run that fetches data needs a Ceta Research key: `export CR_API_KEY=...`, or a `CR_API_KEY=...` line in `.env` in the working directory. `.env` holds credentials: never quote it.

<!-- shared:public-rules v3. Every public repo of ours carries this block word for word; change it in all of them at once, never in one repo alone. -->
## Rules for every change

- Never commit a server address, or anything else that isn't meant to be public.
- Treat the default branch as released code: it can reach users without a further step.
- One copy of everything. Never copy a block of code: reuse it, or move it into a shared helper. Instructions follow the same rule: each rule lives in one file and other files point to it, so nothing can drift apart. Keep files and functions small, and write a code comment only where the code needs one.
<!-- /shared:public-rules -->

## What this is

A position-level backtester for trading strategies. A YAML config drives a pipeline: fetch data from the Ceta Research API, generate signals, rank orders, simulate the portfolio and write a standard metrics JSON. It runs EOD and intraday strategies. It is for anyone with a Ceta Research API key who wants to run the built-in strategies or add their own signal generators.

## Layout

- `engine/`: the EOD and intraday pipelines, scanner, ranking, simulator, charges and data providers. See `engine/CLAUDE.md`.
- `engine/signals/`: one signal generator per strategy, registered by import. See `engine/signals/CLAUDE.md`.
- `lib/`: API client, result format and metrics, cloud orchestration. See `lib/CLAUDE.md`.
- `tests/`: unit tests, the regression snapshot tool, verification scripts. See `tests/CLAUDE.md`.
- `strategies/`: per-strategy YAML configs and notes, with `retired/` and `ensembles/`. See `strategies/CLAUDE.md`.
- `scripts/`: sweep, walk-forward, ensemble, audit, cloud and live observe scripts. See `scripts/CLAUDE.md`.
- `prod_runner/`: standalone intraday runners for a machine with local NSE parquet data, with hand copies of engine code. See `prod_runner/CLAUDE.md`.
- `docs/`: guides, status, leaderboard, inspection reports. See `docs/CLAUDE.md`.
- `studies/`: research write-ups with their scripts and logs (`bluechip_derating`, `catalog_realism`, `long_window`, `momentum_cascade_audit`). The scripts read cached data the repo doesn't hold, and nothing outside imports them except `scripts/momentum_cascade_daily.py --snapshot`, which loads `studies/long_window/providers.py`.
- `templates/`: starter configs (`eod/config.yaml`, `intraday/config.yaml`).
- `run.py`: local CLI, `python run.py --list | --strategy <name> | --config <yaml> [--output <json>]` (`--strategy` and `--config` not run here: need `CR_API_KEY`). It sends `static.strategy_type: intraday` to `engine/intraday_pipeline.py`, `strategy_rule` to `engine/rule_pipeline.py`, `python_package` to `engine/python_pipeline.py` and everything else to `engine/pipeline.py`. With `PIPELINE_CONFIG` set, as the platform's run wrapper sets it, the run is hosted: it checks the config before fetching (`engine/hosted.py`), exits 2 on a refusal and 1 when there is no result, with the reason as the last stderr line, and doesn't append to `results/catalog.jsonl`. A local run with no result still exits 0.
- `ALARM_AUDIT.md`: the engine's silent failure paths, each with a verdict on whether it needs an alarm. Update its row when you change one of those paths.
- `pyproject.toml`, `CHANGELOG.md`: the package other repos can install, which holds `lib/ceta_backtest_metrics.py` alone, and what changed in each version. The changelog's head says how to release. A change to results, config or output adds its line there.
- `run_remote.py`: runs a script or pipeline YAML on Ceta Research cloud compute. It writes the gitignored `.remote_project.json` and `.remote_hashes.json`.

## Setup from a fresh clone

No Python version is pinned. Use 3.12 or later. On 3.11 `tests/test_metrics_edge.py::TestDualSharpe::test_zero_vol_returns_none_for_both` fails, because float `sum()` rounds differently before 3.12, and so do the two wheel tests in `tests/test_package.py`, because the package needs 3.12.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest "setuptools>=77"
```

- `pytest` and `setuptools`, which the tests need, are not in `requirements.txt`.
- Stage files by name, never with `git add -A` or `git add .`.
- `polars==1.37.1` in `requirements.txt` must match `DEFAULT_DEPENDENCIES` in `lib/cloud_orchestrator.py`, which sets the packages of the cloud project.
- Without a key you can run the tests, `.venv/bin/python run.py --list` and `.venv/bin/python -m py_compile run.py run_remote.py`.

## Tests and CI gates

Every pull request runs the `pytest` and `regression-compare` checks (`.github/workflows/tests.yml`). The [snapshot guide](tests/regression/snapshots/README.md) has the commands and the recapture rule. There's no Makefile. Before merging, run the full suite from the repo root.

```bash
.venv/bin/python -m pytest tests studies/catalog_realism -q
```

- The default suite needs no key and makes no API calls. Use pytest so the plain `def test_*` functions run too. Tests that save sweeps should use `catalog=False` or redirect `CATALOG_PATH` to a temporary directory.
- The four skips are a slow regression: `STRATEGY_BACKTESTER_AUDIT_REGRESSION=1 .venv/bin/python -m pytest tests/test_audit_noninvasive.py` (not run here: needs `CR_API_KEY` and the gitignored `results/<strategy>/champion_pre_audit_baseline.json` files).

## How changes ship

- A merge to `main` runs no CI and builds and deploys nothing.
- The platform's backtest image holds only `run.py`, `requirements.txt`, `engine/`, `lib/`, `tests/test_pipeline.py` and each `strategies/<name>/config.yaml`, so code in those imports nothing else from the repo (`tests/test_engine_imports.py`).
- `run_remote.py` uploads files from the local working tree to a Ceta Research cloud project when it runs (unless `--no-sync`), so a remote run uses your checkout, not `main`.

## Gotchas

- `run.py --strategy <name>` reads only `strategies/<name>/config.yaml`, and five strategies have one (`run.py --list` shows them). For the rest pass `--config strategies/<name>/<file>.yaml`.
- `simulation.ranking_nulls_last` defaults to `true` since 2026-10-09. Before that, orders with no rank (instruments with fewer bars than the ranking window) took position slots first. Every result and doc figure produced before that date used the old order, including the main table in `docs/LEADERBOARD.md`. The exceptions are runs of `strategies/eod_breakout/config_ir_hyst_armD_nulls_last.yaml` and `config_ir_hyst_bhav_armD.yaml` (added 2026-07-05), which set `ranking_nulls_last: [true]`. To reproduce an old figure, set `ranking_nulls_last: [false]` and say so beside it. Background: the `engine/ranking.py` docstring.
- Since 2026-12, close-triggered exits fill at the next open, exits settle before entries on the catalog strategies, fundamentals count 120 days after period end, and the catalog champions fetch from 2011-01-01 (`engine/CLAUDE.md`, Exit fill). Every earlier figure, the champion headers' and `docs/LEADERBOARD.md`'s included, used close fills, entries first, a 45-day lag and 2010 windows.
- Since 26 December 2026 an EOD run leaves out thin days (`engine/CLAUDE.md`, `run_checks.py`). An earlier figure on `cr` could trade and rank on stray weekend and holiday bars as well, so it may not reproduce. From 2010 on, `nse_charting` changes only through 3 days (2010-05-16, 2012-11-11, 2018-05-03) and `bhavcopy` not at all. From 1997 to 2009, `nse_charting` also loses 2004-12-03 and 2009-05-18, two real sessions it holds few stocks for.
- `static.data_provider: bhavcopy` reads unadjusted NSE bhavcopy prices, applies no corporate actions and skips the price oscillation filter (see the `engine/data_provider.py` docstring). A signal that compares price levels across time sees a split or bonus day as a crash. The default `cr` is split-adjusted, not dividend-adjusted. `nse_charting` prints most splits before 2011 raw, and some later ones, so a warm-up can read one; `nse_charting_repaired`, which the platform's form sends, adjusts them where `fmp.splits_calendar` lists the split, under the stock's NSE, Bombay or old ticker, and the ex-date move matches its ratio.
- `lib/cloud_orchestrator.py` lists the engine and lib files that `run_remote.py` and `scripts/cloud_sweep.py` upload. Add new dependencies to `EOD_ENGINE_FILES`, `INTRADAY_ENGINE_FILES` or `LIB_FILES`. Signal modules are picked up by glob. Check both pipelines with `tests/test_cloud_orchestrator_files.py`.
