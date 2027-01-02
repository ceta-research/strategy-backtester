# lib/

Shared modules for `engine/`, `scripts/` and the `run_*.py` entry points.

- `CloudOrchestrator.make_wrapper` writes the API key in plain text into the wrapper script it uploads. Never print, log or save a wrapper.

## Modules

- `cr_client.py`: the `CetaResearch` client for SQL queries, code execution and cloud projects. It takes the key from the `api_key` argument, then `CR_API_KEY`, then `TS_API_KEY`, then a `CR_API_KEY=` line in `./.env` or `/session/.env`. `CR_BASE_URL` overrides the API host.
- `cloud_orchestrator.py`: project sync, run submission, polling and result download for `run_remote.py` and `scripts/cloud_sweep.py`.
- `backtest_result.py`, `metrics.py`, `equity_curve.py`: the result JSON and its metrics. `BacktestResult` uses `compute_metrics_from_curve`, which takes CAGR from wall-clock years between the first and last epoch and uses the curve's frequency to annualize volatility, downside deviation, tracking error and the arithmetic mean. The legacy `compute_metrics` takes CAGR from sample count (`n / periods_per_year`).
- `ceta_backtest_metrics.py`: the metrics other repos install (`pyproject.toml`), so it imports nothing from the repo and nothing outside the standard library. `metrics.py` re-exports them.
- `provenance.py`: the result's `provenance` block (schema: `docs/BACKTEST_GUIDE.md`, Config Sweep; how a run records its queries: the module docstring), and `warn`, which adds to its `warnings`. `cr_client.py` imports nothing from it, so scripts that put `lib/` itself on `sys.path` and import `cr_client` still work.
- `ensemble_curve.py`: combines strategy equity curves for `scripts/run_ensemble.py`.
- `audit_io.py`: schemas and parquet writers for the audit drill in `scripts/run_audit_drill.py`.

## Test

From the repo root: `.venv/bin/python -m pytest tests/test_metrics.py tests/test_shared_metrics.py tests/test_package.py tests/test_equity_curve.py tests/test_backtest_result.py tests/test_ensemble_curve.py tests/test_cr_client_tier_clamp.py tests/test_provenance.py -q`. None of them calls the API.

## Gotchas

- `cr_client` clamps each query's timeout, memory, threads and disk to the key's tier caps, fetched once per client. A larger `cr_api_*` value in a config is cut down with a printed note, and the server rejects values above the caps.
- Every call on the client's `session` has a default timeout, and a server's wait is capped. Make new calls through that session, not with bare `requests`. A submit that times out raises and is never sent again: the server may have taken it.
- The client checks a query, then the link to its file, quickly for 10 s (`_first_checks`), then hands the last answer to a loop that checks every 5 s. A finished query's file can take seconds more to reach storage. A key's calls to one route share a limit a minute, 60 by default, and passing it costs a 60 s wait. So a client that has made `QUICK_BELOW` checks on the route in the last minute, or has had a 429 on either route, goes straight to that loop. Clients that share a key can still each reach the limit once because of the quick checks.
