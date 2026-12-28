# Backtest a Python signal

A Python signal is one function that reads daily closes and returns target weights. [Package a Python signal](../templates/python_signal/README.md) covers how to write one and try it offline. This guide covers running it over a date range. Set `static.strategy_type` to `python_package`:

```json
{
  "static": {"strategy_type": "python_package", "start_epoch": 1735689600, "end_epoch": 1767139200},
  "package": {
    "format": "python_package",
    "schema_version": 1,
    "entry_point": "signal",
    "source": "from engine.signal_contract import TargetWeight\n\n\ndef signal(inputs):\n    return [TargetWeight(row.instrument, 0.5) for row in inputs.observations]\n",
    "environment": {"python": "3.13", "dependencies": []}
  },
  "universe": {"exchange": "NYSE", "symbols": ["AAPL", "MSFT"]},
  "rebalance": {"frequency": "monthly", "on": "last_trading_day", "execution": "next_open"}
}
```

```bash
python run.py --config my_signal.json --output result.json
```

It needs a `CR_API_KEY`.

**Only run code you trust.** The signal runs inside the engine's own process, with its permissions, its API key and its network. Nothing here contains it.

## The request

| Key | Meaning |
| --- | --- |
| `static` | The same keys as for [a strategy rule](STRATEGY_RULES.md#the-request). |
| `package.entry_point`, `package.source` | The function's name and the whole Python file, as `run_signal.py pack` writes them. |
| `package.environment.python` | The Python minor version the signal needs, such as `3.13`. |
| `package.environment.dependencies` | A list of `{"name": ..., "version": ...}`, one version each. It may be empty. |
| `universe` | `exchange`, and optionally `symbols`. Without `symbols` the signal sees the whole exchange. |
| `rebalance` | `frequency` is `daily`, `weekly`, `monthly` or `quarterly`. `on` is a weekday for `weekly`, and `first_trading_day` or `last_trading_day` for `monthly` and `quarterly`. `execution` is `close` or `next_open`. |
| `revision` | Optional: `{"id": ..., "source_hash": "sha256:...", "environment_digest": "sha256:..."}`. All three are copied into the result. The engine doesn't recompute them. |

The whole request is checked before any of your code runs and before any data is fetched. The run is refused when this environment runs another Python version, or doesn't hold a dependency at the version you list. Versions are compared as text, so `2.1` doesn't match `2.1.0`. An import you don't list isn't checked.

## What the signal gets

The function is called once per rebalance. Which days are sessions and when a rebalance falls due work as they do [for a rule](STRATEGY_RULES.md#how-a-rebalance-is-decided).

- `inputs.as_of_epoch` is that session's close, in Unix seconds.
- `inputs.observations` holds one entry per instrument, sorted. `value` is its last close, and `available_epoch` is when that close was known. A close stays for 5 sessions, and then the instrument drops out until it trades again.
- `instrument` is an id such as `US:AAPL` or `NSE:TCS`. Use it as it is in each `TargetWeight`.

No later price is passed in. Closes are adjusted for splits, later ones included, and some stored errors are repaired before the run: see [how it trades](STRATEGY_RULES.md#how-it-trades) for what that means and for the provider without repairs.

The file is loaded afresh for each call, so its global variables don't carry over from one rebalance to the next. It is also loaded once before any data is fetched, so a failed import ends the run early.

Fills, whole shares, costs and the last session also work as they do for a rule. With `next_open`, a decision on the last session doesn't fill.

## Price history

For each `row` in `inputs.observations`, `row.history` is an immutable tuple of up to **64** `HistoryPoint(available_epoch, value)` pairs, oldest first. Each point gives the session close time in Unix seconds and the closing price. The last point matches `row.available_epoch` and `row.value`. It includes the decision session's close when available. No point comes after `inputs.as_of_epoch`.

The window includes sessions between rebalances and can start before the run. The engine requests 120 calendar days of warm-up data. It skips missing, nonpositive and nonfinite closes. Carrying a close forward doesn't add a point. A new listing or a gap can leave you with fewer than 64 closes, so check the length before indexing.

This momentum signal picks the instrument with the highest return over its last five price changes. It stays in cash until at least one instrument has six closes.

```python
from engine.signal_contract import TargetWeight

def signal(inputs):
    ready = [row for row in inputs.observations if len(row.history) >= 6]
    if not ready:
        return []
    winner = max(ready, key=lambda row: row.value / row.history[-6].value)
    return [TargetWeight(winner.instrument, 1.0)]
```

## When it fails

A hosted run ends with one of these as its last stderr line. The line number is a line of your file.

```
ConfigError: package.source: line 4: SyntaxError: '[' was never closed
ConfigError: package.environment.python: Python 3.13, which runs here, not 3.12
SignalError: line 2: ModuleNotFoundError: No module named 'talib'
SignalError: line 9: ZeroDivisionError: division by zero (deciding 2025-03-31)
```

- An error inside a library names the line of your file that called it.
- A return value the engine can't use names the line of the `def`.
- `sys.exit()` is a failure too.
- Whatever the code prints goes to stdout.
- Two bars for one instrument and day end the run with a `DataFetchError` that names them, since the engine doesn't guess which close is final. The NSE table can be like that for a few hours while its last day is updated. Run it again later, or end the range earlier.

## What the result adds

The result is the usual sweep of one configuration, and each trade carries the `rule` block [a rule's trades have](STRATEGY_RULES.md#what-the-result-adds), with the function's name as its only node.

`meta.python_package` holds the entry point, the schema version, the environment, the three revision values you sent, and `rebalances`. The result never holds the source.

For each decision date, `detailed[0].universe` uses the [same candidate list and result format as a rule](STRATEGY_RULES.md#inspect-the-universe-at-a-rebalance). Here `eligible` lists the instruments in `inputs.observations`, including any the function gave no weight. The `no_recent_close` group in `excluded` lists candidates with no usable close that session or in the five preceding sessions.
