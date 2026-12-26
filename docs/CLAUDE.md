# docs/

Guides for the engine and the research method, plus a record of past research. Most files here are history: read them for context, don't treat their numbers or plans as current.

## Live: keep in step with the code
- `ENGINE_STRATEGY_GUIDE.md` §2: adding a pipeline strategy (signal module, import line in `engine/signals/__init__.py`, YAML config).
- `BACKTEST_GUIDE.md` covers standalone scripts, execution rules and the result schema. `tests/test_examples.py` checks command inputs across the guides and READMEs.
- `STRATEGY_RULES.md`: how a `strategy_rule` document runs, how each signal is computed and what a trade's trace means.
- `PYTHON_SIGNALS.md`: how a packaged Python signal runs over a date range, what it gets and how it fails. It points to `STRATEGY_RULES.md` for what the two share.
- `OPTIMIZATION_RUNBOOK.md`: the R0 to R4 round method.
- `ENSEMBLE_GUIDE.md`: ensemble YAML schema, weighting and rebalancing math.
- `LEADERBOARD.md`: the banner at the top holds the current figures, the 2026-10-09 re-run under the ranking fix, with its data in `leaderboard_rerun_2026-10-09.tsv`. Its 2026-10-10 and 10-11 notes add that rows 1 and 8 are one config (16 distinct, not 17) and the re-runs on repaired data in `studies/long_window/`. Before regenerating the file, read the `rebuild_leaderboard.py` gotcha in `scripts/CLAUDE.md`.

## History: don't update
- `STATUS.md` preserves the 2026-05-03 research snapshot.
- `OPTIMIZATION_PROMPT.md`: a prompt for working the next PENDING item in `strategies/OPTIMIZATION_QUEUE.yaml`, written before the queue emptied.
- `LIVE_TRADING_INTEGRATION.md`: a 2026-04-28 plan. The Phase 1 scripts it lists were never built. The live tools that exist are in `scripts/CLAUDE.md`.
- `R4C_R4D_BACKFILL_2026-04-28.md`: a one-off results write-up.
- `inspection/`: the 2026-04-28 audit drill on eod_breakout and eod_technical. `FINDINGS_*.md` and `PIPELINE_MAP.md` are hand-written; the rest is script output (see `scripts/CLAUDE.md`).
- `sessions/`: per-session handovers. `archive/`: audit-era (2026-04) and pre-engine (2026-03) docs.

## Gotchas
- Paths in older docs drift: files they name were moved, deleted or never written. Check a path exists before following it.
