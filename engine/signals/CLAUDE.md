# engine/signals/

One signal generator per strategy. `static.strategy_type` in a config names the generator by the name passed to `register_strategy`. Retired strategies stay registered, because their configs under `strategies/retired/` still use them.

## Add a signal

Follow `docs/ENGINE_STRATEGY_GUIDE.md` section 2. The guide uses `momentum_top_gainers` as its example.

- Registration runs only on import, so the guide's `__init__.py` line is required. Without it, a config naming the strategy fails with `ValueError: Unknown strategy_type`.
- Without `build_entry_config` and `build_exit_config`, `config_loader` falls back to `_build_entry_config_default` and `_build_exit_config_default`. Every current generator has both. A key they don't return is refused when a config loads (`check_param`), so a new param goes in its builder first.

Fast checks for a new generator, from the repo root: `.venv/bin/python -m pytest tests/test_signal_audit.py tests/test_determinism.py::TestGroupByMaintainOrderAudit::test_engine_signals_group_by_has_maintain_order -q`.

## Rules the code and tests enforce

- Enter at the next bar's open. `add_next_day_values` adds `next_epoch` and `next_open`. `tests/test_signal_audit.py` fails on `entry_price = row["close"]` unless the file is in its `FLAGGED` or `FALLBACK_OK` set.
- `walk_forward_exit` takes `require_peak_recovery` by keyword with no default: `True` for dip-buy, `False` for breakout and momentum.
- `walk_forward_exit` takes `trailing_stop_fraction` in [0, 1] and raises outside that range. Divide a YAML `trailing_stop_pct` by 100.
- For a close decision, add `exit_fill_param` to the exit builder and use `walk_forward_exit` or `hold_to_rebalance` with `opens=fill_opens(...)` and `return_at_close=True`. A custom walk can use `exit_bars` on a sorted instrument group and `fill_exit_bar` on the trigger index. Keep `exit_at_close` on the order (`finalize_orders` preserves it). If entry and exit share a frame, `add_next_day_values(..., keep_last=True)` keeps the final bar available to the walk.
- A generator with fixed fills or a separate stop mode answers with a static `exit_rows_at_open(exit_config)`. See `engine/CLAUDE.md` for settlement order and the fixed schedules.
- A screen that reads fundamentals takes the lag from `fundamentals_lag(context)`.

## Helpers in `base.py`

- `scanned_bars(context, df)` returns the trimmed bars tagged with `scanner_config_ids`. `run_scanner` also builds Python UID sets and includes the `uid` column. Neither inserts missing days or back-fills `close`. `apply_liquidity_filter` does both.
- `instrument_bars` groups sorted price columns for exit walks. `epoch_index` finds the first matching bar or raises `ValueError`.
- `OrderBuffer` collects order columns in batches. Pass it to `finalize_orders` for standard column ordering and sorting.
- Shared indicators: `build_regime_filter`, `compute_direction_score`, `compute_rsi`, `fetch_fundamentals`. Regime from the strategy's own universe: `engine/internal_regime.py`.
