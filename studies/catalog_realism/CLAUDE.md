# studies/catalog_realism/

The seven catalog defaults as the form sent them on 3 Dec 2026 (`configs/`, frozen) and two engine champions (`arms.CHAMPIONS`, YAMLs under `strategies/`) run under realism variants: fetch windows from 2011, a longer fundamentals lag, next-open stop fills, exits first and repaired prices. RESULTS.md holds the tables and what each arm means.

- **Since 2026-12 the engine has those fills, that order and a 120-day lag as its defaults.** The arms that set them (`arms.PRE_DEFAULTS`: X, N, NX, A, A60, RX, L60, L120, L180) measured the engine before that; `run_arm.py` refuses them here, so run them from `8338623`. Every other arm runs on this engine, with its defaults, which each run's `meta.json` records (`engine_defaults`).
- **Three arms measure the engine with the defaults.** AE is A's window alone, so the engine's own defaults supply A's lag, fills and order: run it with `--expect` and `--compare-orders` against the old engine's A, and it must match. BC is B with `exit_fill: [close]` and `exit_before_entry: [false]` set, the documented way back: it must match the old B, or the old L120 where the lag applies. NOW is the seven's form default now (`scripts/benchmark/configs/`). `before_after.py` tabulates the old runs against the new ones; `summarize.py` refuses a folder whose runs used more than one engine.
- **The variants changed no engine file.** Config-key arms edit the default. The lag and the next-open fills were patched into the process (`patches.py`), and both patches refuse this engine. The tables were made on engine/ and lib/ trees equal to `2abbc12`; each run's `meta.json` records the trees it ran on.
- **Snapshot cache.** Every query goes through `cache.py`, keyed on the SQL, format and row limit. Arms sharing a fetch window replay one snapshot.
  - Keep `--cache` outside the repo: it holds licensed data.
  - `--replay-only` turns a miss into an error.
- **Commands** (from the repo root; a run needs `CR_API_KEY` unless it replays):
  - `.venv/bin/python studies/catalog_realism/run_arm.py CASE ARM --out DIR --cache DIR [--replay-only] [--expect RESULT_JSON] [--compare-orders ORDERS_PARQUET]`
  - `.venv/bin/python studies/catalog_realism/fetch_splits.py --out DIR --cache DIR`
  - `.venv/bin/python studies/catalog_realism/summarize.py RUNS_DIR --cache DIR --md OUT.md --json OUT.json [--slippage-ref DIR] [--engine-ref SHA]`. TABLES.md was made with `--slippage-ref` (two result.json files per strategy, from the engine before and after slippage reached trades) and `--engine-ref 2abbc12`.
  - `.venv/bin/python studies/catalog_realism/before_after.py BEFORE_RUNS AFTER_RUNS --md OUT.md --json OUT.json`
- **Cases and arms.** A case is one config; everything is keyed on the case, and `arms.strategy_type(case)` picks the generator, patches and lag readers (`eod_technical_atsl` runs `eod_technical`). Arms, comparators and per-case coverage are in `arms.py`.
- **Tests:** `.venv/bin/python -m pytest studies/catalog_realism -q`, offline on synthetic bars (`tests/synth.py`, which the engine's tests share). The repo suite under `tests/` doesn't collect them, so an engine change can fail this pinned study without failing the repo's gate.
