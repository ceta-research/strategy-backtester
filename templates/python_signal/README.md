# Package a Python signal

The [example signal](signal.py) gives equal weight to instruments with a
positive score. Run it from the repository root with Python 3.12 or later.
It uses the standard library and doesn't need an API key.

```bash
python3 scripts/run_signal.py pack templates/python_signal/signal.py strategy.json
python3 scripts/run_signal.py validate strategy.json
python3 scripts/run_signal.py run strategy.json templates/python_signal/inputs.json
```

The [sample inputs](inputs.json) give BBB a positive score right at the
cutoff. CCC's first score arrives one second later, so only AAA and BBB
receive weight. The last command prints this JSON on stdout.

```json
{
  "as_of_epoch": 1704204000,
  "target_weights": [
    {"instrument": "US:AAA", "weight": 0.5},
    {"instrument": "US:BBB", "weight": 0.5}
  ]
}
```

## Write your own signal

Copy [signal.py](signal.py) and edit the function body. Keep the imports
and the signature shown below. To choose another function name, pass
`--entry-point NAME` to `pack`.

```python
def signal(inputs: AsOfInputs) -> list[TargetWeight]:
```

- `inputs.as_of_epoch` is the decision time in Unix seconds. Set each
  observation's `available_epoch` to the first second you could have known
  its numeric `value`. For a published figure, use its release time.
- `inputs.observations` is an immutable tuple sorted by instrument. It
  contains each instrument's latest observation available at or before
  the decision. Two visible rows for the same instrument and second are
  ambiguous and fail validation.
- For each `row` in that tuple, `row.history` holds the instrument's recent
  readings through the cutoff. Supply one observation per reading in the
  JSON. The [window and momentum example](../../docs/PYTHON_SIGNALS.md#price-history)
  use daily closes. Offline, the values can be any finite scores.
- Return a list of `TargetWeight(instrument, weight)` objects. Choose each
  instrument from the snapshot at most once. Weights are finite fractions
  from 0 to 1 with a total of at most 1. The remainder stays in cash.
  Return `[]` for all cash.

## Package and validate

`pack` creates a new JSON file containing `version` 1, the `entry_point`
function name and the Python `source`. It won't overwrite an existing
file. Repackage edits under a new filename. The artifact embeds one file,
so imports still need to be available in the local Python environment.

`pack` and `validate` check the source without executing it. Use one
undecorated, synchronous top-level function with one positional parameter.
Keep its name unique at module scope. If you include annotations, use
the names shown above. For example,
`def signal(inputs, config):` fails with exit code 2 and the expected
signature on stderr. Remove the second parameter and put any constants
in the source file.

**Only run artifacts you trust.** `run` rechecks the package, executes
Python with your permissions and checks the returned weights. The cutoff
applies to the supplied observations. It can't prevent code from reading
other data. This tool stops at target weights and submits no orders. To
trade the weights over a date range, see
[Backtest a Python signal](../../docs/PYTHON_SIGNALS.md).
