# studies/catalog_realism/

The seven catalog defaults (`scripts/benchmark/configs/`) and two engine champions (`arms.CHAMPIONS`, YAMLs under `strategies/`) run under realism variants: fetch windows from 2011, a longer fundamentals lag, next-open stop fills, exits first and repaired prices. RESULTS.md holds the tables and what each arm means.

- **The variants change no engine file.** Config-key arms edit the default. The lag and the next-open fills are patched into this process only (`patches.py`). Each patch must match the engine source once and only once, so on an engine that has moved, a rerun fails at the patch instead of measuring something else. The tables were made on engine/ and lib/ trees equal to `2abbc12`; each run's `meta.json` records the trees it ran on.
- **Snapshot cache.** Every query goes through `cache.py`, keyed on the SQL, format and row limit. Arms sharing a fetch window replay one snapshot.
  - Keep `--cache` outside the repo: it holds licensed data.
  - `--replay-only` turns a miss into an error.
- **Commands** (from the repo root; a run needs `CR_API_KEY` unless it replays):
  - `.venv/bin/python studies/catalog_realism/run_arm.py CASE ARM --out DIR --cache DIR [--replay-only] [--expect RESULT_JSON] [--compare-orders ORDERS_PARQUET]`
  - `.venv/bin/python studies/catalog_realism/fetch_splits.py --out DIR --cache DIR`
  - `.venv/bin/python studies/catalog_realism/summarize.py RUNS_DIR --cache DIR --md OUT.md --json OUT.json [--slippage-ref DIR] [--engine-ref SHA]`. TABLES.md was made with `--slippage-ref` (two result.json files per strategy, from the engine before and after slippage reached trades) and `--engine-ref 2abbc12`.
- **Cases and arms.** A case is one config; everything is keyed on the case, and `arms.strategy_type(case)` picks the generator, patches and lag readers (`eod_technical_atsl` runs `eod_technical`). Arms, comparators and per-case coverage are in `arms.py`.
- **Tests:** `.venv/bin/python -m pytest studies/catalog_realism -q`, offline on synthetic bars (`synth.py`). The repo suite under `tests/` doesn't collect them, so an engine change can fail this pinned study without failing the repo's gate.
