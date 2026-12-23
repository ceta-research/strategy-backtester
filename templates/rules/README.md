# Evaluate a rule at one market close

Run this example from the repository root with Python 3.12 or later.
It uses sample scores and doesn't need an API key.

```python
import json
from dataclasses import asdict
from pathlib import Path

from engine.rule_evaluator import evaluate_rule

examples = Path("templates/rules")
inputs = json.loads((examples / "inputs.json").read_text())
for name in ("blend", "dip"):
    rule = json.loads((examples / f"{name}.json").read_text())
    result = evaluate_rule(rule, **inputs)
    print(json.dumps(asdict(result), indent=2))
```

The NYSE closed at 1 p.m. New York time on November 28, 2025. AAA's
score of 2 arrived at the close. Its next score arrived a second later
and doesn't count. BBB's latest score was -1.

| Rule | Branches taken | Target weights |
| --- | --- | --- |
| [Blend](blend.json) | `then` → `else` | 75% AAA, 25% BBB |
| [Dip](dip.json) | `then` | 50% BBB, 50% cash |

## Write a rule

Each `if` compares one instrument's latest available value to a numeric
`threshold`. Choose `<`, `<=`, `==`, `!=`, `>=` or `>` for `op`. Put another
decision or a list of targets in each of `then` and `else`. You can nest
up to 64 decisions. Use each instrument once per list. Weights are finite
fractions from 0 to 1 and must sum to at most 1. Unallocated weight stays
in cash, so `[]` means all cash. For a fixed allocation, use a target list
as the entire rule. Its trace is empty.

Set `session_date` to a trading date in the exchange's local calendar.
Each observation's `available_epoch` is the first Unix second its value
was known. Two visible observations for the same instrument at the same
second are ambiguous and fail validation. Both branches must be valid,
but only the comparisons and targets on the chosen path need observations.

The result includes the close in `as_of_epoch` and lists targets in
instrument order. Each trace entry records the decision's path, the
observation used, the comparison and the branch taken. Evaluation stops
at target weights and doesn't place orders.
