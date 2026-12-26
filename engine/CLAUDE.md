# engine/

The backtest pipelines. Strategy logic lives in `signals/` (see `signals/CLAUDE.md`); this folder holds what every strategy shares.

## Entry points

- `pipeline.py`: `run_pipeline(config_path, data_provider=None)` runs the EOD flow. It loads the config, fetches OHLCV, calls the generator named by `static.strategy_type`, validates and sanitizes the orders, then ranks (`ranking.sort_orders`) and simulates (`simulator.process`) once per scanner × entry × exit × simulation config. It and both intraday pipelines record what produced the result in its `provenance` block (`lib/provenance.py`), and give each EOD sweep row its `param_values`.
- `config_loader.py`: builds the scanner, entry, exit, simulation and static sections with their defaults. Each scanner, entry, exit and simulation value is a list, and `config_sweep.create_config_iterator` sweeps the Cartesian product. Config ids count from 1, and an empty list raises. `read_config` parses a config file as JSON first, then YAML, since YAML 1.1 reads a float such as `5e-05` as a string; `combinations` is the one count of a config's combinations, `row_values` one config's values by section (a sweep row's `param_values`), and `validate_config` raises `ConfigError` naming the field. `UNREAD_STATIC` names the static keys a config may carry that no code reads (`data_granularity`): the loader drops them and `hosted.py` accepts them.
- `rule_pipeline.py`: `run_rule_pipeline(config_path, data_provider=None)` runs a `strategy_type: strategy_rule` request, a rule document instead of config sections. `strategy_rule.py` checks the document, `rule_signals.py` computes its indicators, `rule_schedule.py` picks the rebalance sessions, `rule_decision.py` turns one session into target weights and `rule_portfolio.py` trades to them in lots. Decisions never see the portfolio, so a price after a decision can't reach it. What each indicator and edge case means is in `docs/STRATEGY_RULES.md`: change it with the code. The rule format itself belongs to the platform, so a new field or indicator starts there. `rule_evaluator.py` is a separate one-close example with its own small format (`templates/rules/`).
- `intraday_pipeline.py`: `static.strategy_name` picks the signal SQL builder (`orb`, `vwap_mr`), and `intraday_simulator_v2.py` resolves the exits. A config with `static.pipeline_version: v1` is refused: v1 was removed.
- `intraday_breakout_pipeline.py`: `strategy_type: intraday_breakout` configs run only as `.venv/bin/python -m engine.intraday_breakout_pipeline <config.yaml> [--output <json>]` (not run here: needs `CR_API_KEY`). Under `run.py` they fail in `config_loader.validate_config`.
- `data_provider.py`: YAML selects one of four providers with `static.data_provider`: `cr` (default), `bhavcopy`, `nse_charting` or `nse_charting_repaired`. Any other value, `parquet` included, silently runs `cr`, except in a hosted run, which allows only the platform's providers. `cr` moves each fmp bar to its day's midnight and keeps one bar a day (`one_bar_a_day`): fmp stamps some days a few minutes early, and holds some twice. The local parquet providers live in `scripts/parquet_providers.py` and work only when passed as `run_pipeline(config_path, data_provider=...)`.
- `params_export.py`: `.venv/bin/python -m engine.params_export` prints, as JSON, every key `load_config` builds with its default (shared sections, and entry and exit per registered strategy), each `strategies/*/config_champion.yaml` as loaded, the options of each enum in its `DISPATCHES` (read from that dispatch code, which must compare with `==` only), and `NOT_OPTIONS`, the string params without options. Renaming one of those functions or variables needs the same change there, and a new string param, or a string key inside a dict param, needs an entry in one of the two; `tests/test_params_export.py` fails until it has one. A tool that builds parameter forms reads this export and keeps no copy of its own.
- `benchmark.py`: the run's benchmark, named by `static.benchmark` (`""` for none, the default; `INDEX:<symbol>` for an fmp index; `<exchange>:<symbol>` for a symbol the run's provider holds; grammar in `config_loader.benchmark_ref`). It fetches the series once, stamps an index's bars in the run provider's clock, keeps them to the provider's sessions, and gives each config's equity-curve points a value, or a fixed-text reason for none. Its module docstring holds the alignment rule. A new data provider needs a `CLOCK`, `TABLE` and `CALENDAR_SQL` entry, or its runs get no benchmark.
- `calendar.py`: shared exchange trading calendar loaded from `engine/data/calendars.json` (overrideable via `STRATEGY_BACKTESTER_CALENDAR_PATH`), holding IANA time zones, regular/pre-open/post-close windows, intraday square-off times, holidays, half days and special sessions for NSE, BSE, NYSE (`US`/`AMEX`), NASDAQ and LSE. Used for exchange-local session dates, DST-aware session open/close epochs, trading-day grids, intraday session bounds and benchmark session/currency lookups.
- `hosted.py`: what a hosted run's config must be (catalog strategies and providers, the static settings the platform sends, types from the builders' defaults, plain strings and symbols, one exchange, the combination cap). `run.py` checks it when `PIPELINE_CONFIG` is set. A new catalog strategy, provider or static setting on the platform needs a line in its `STRATEGIES`, `PROVIDERS` or `STATIC` first, or every hosted run that sends it is refused, and `tests/test_hosted.py` checks each form default against it. A `strategy_rule` request goes to `rule_pipeline.check_request` instead, which has its own list of static settings.
- `charting_repairs.py`: the repairs `nse_charting_repaired` applies to `nse_charting_day`: raw and double-adjusted splits, stray second price series, and recycled tickers split at gaps over a year. That provider fetches the whole table and `fmp.splits_calendar` on every call, whatever the config's window, repairs it in symbol batches read from the parquet bytes (`repair_window`, the same rows as `repair()` at a batch's memory), records the counts in the result's `provenance.repairs`, and ends a run with no result when the calendar comes back empty.

## Which code a strategy runs

- `eod_technical` is the only generator on `scanner.py` and `order_generator.py`.
- Every other generator uses `signals/base.run_scanner`, which skips the n-day-gain filter unless the config sets `scanner.apply_n_day_gain: [true]`.

## Conventions

- A new knob defaults to the old behaviour, so existing configs reproduce byte for byte (see the comments in `config_loader.py`). Two deliberate exceptions: the 2026-10-09 `ranking_nulls_last` flip, and 2026-12's exit fill, exit order and fundamentals lag (the section below).
- Pass `maintain_order=True` to every polars `group_by`. `tests/test_determinism.py` scans `engine/*.py` and `engine/signals/*.py` for it.
- Audit hooks in `scanner.py`, `order_generator.py` and `signals/eod_breakout.py` stay behind an `audit_mode and audit_collector is not None` check (with `self.` inside `OrderGenerationUtil`). `tests/test_audit_noninvasive.py` greps the source for these guards.
- `tests/test_charges.py` pins every fee constant in `charges.py`. A rate change edits both in the same commit, with a rate-vintage note in the `charges.py` docstring. `prod_runner/` holds hand copies of code from `charges.py`, `internal_regime.py` and `intraday_breakout_pipeline.py` that a change here doesn't reach: see `prod_runner/CLAUDE.md`.

## Exit fill, exit order, fundamentals lag

- `exit.exit_fill` (`next_open` by default, or `close`) sits on every generator that once filled a close-triggered exit at that close: low_pe, factor_composite, trending_value, quality_dip_tiered, enhanced_breakout and momentum_cascade. A walk fills through `signals/base.fill_at`.
- `simulation.exit_before_entry`, unless a config sets it, follows the fill (`config_loader._exits_first`): exits first where every exit row fills at the next open, which includes eod_breakout and eod_technical; entries first for every other generator. A generator whose rows fill by more than `exit_fill` answers with its own `exit_rows_at_open` (eod_breakout, eod_technical, momentum_cascade). A config whose rows fill both ways must set it.
- `static.fundamentals_lag_days` (120; `validate_config` refuses under 60) is how long after a fiscal period ends its figures count, in every screen that reads fundamentals. A hosted run can't send it.
- To reproduce a figure from before 2026-12: `exit_fill: [close]` and `exit_before_entry: [false]` give the old fills and order; the old 45-day lag is refused.

## Test

From the repo root, one module at a time: `.venv/bin/python -m pytest tests/test_ranking.py -q`. Most modules have a `tests/test_<module>*.py`.

## Gotchas

- The simulator is long-only, credits sale proceeds the same day and scales slippage linearly. Read the `simulator.py` docstring before trusting a capital-constrained result.
- A multi-exchange config sums equity in each exchange's local currency with no FX conversion (`pipeline.py` docstring).
- A config with no `strategy_type` runs `eod_technical`.
