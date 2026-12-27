# Backtest a strategy rule

A strategy rule is a JSON document (`"format": "strategy_rule"`, `"schema_version": 1`). It names a universe, signals, an allocation tree and a rebalance schedule. Set `static.strategy_type` to `strategy_rule` to run one:

```json
{
  "static": {"strategy_type": "strategy_rule", "start_epoch": 1735689600, "end_epoch": 1767139200},
  "rule": {
    "format": "strategy_rule",
    "schema_version": 1,
    "name": "Cash reserve",
    "universe": {"exchange": "NSE"},
    "allocation": {"cash": {"id": "reserve"}},
    "rebalance": {"frequency": "daily", "execution": "close"}
  },
  "parameters": {}
}
```

```bash
python run.py --config my_rule.json --output result.json
```

It needs a `CR_API_KEY`. `tests/fixtures/rules/` holds two full rules: an NSE momentum switch and a NYSE sector rotation.

## The request

| Key | Meaning |
| --- | --- |
| `static.start_epoch`, `static.end_epoch` | The date range, in Unix seconds from 1970 to 2100. Both are required. |
| `static.start_margin` | Starting capital in the exchange's currency. Default 1,000,000. |
| `static.data_provider` | `cr`, `nse_charting` or `nse_charting_repaired`. Default `nse_charting_repaired` for NSE and `cr` elsewhere. `bhavcopy` is refused, since its unadjusted prices turn a split into a crash. |
| `static.benchmark`, `static.execution_profile` | As in every other strategy. |
| `rule` | The document. |
| `parameters` | Values for parameters the rule defines, inside their bounds. A missing one takes its default. |
| `revision` | Optional: `{"id": ..., "source_hash": "sha256:..."}`. Both are copied into the result. The engine doesn't recompute the hash. |

The whole request is checked before any data is fetched. Anything the engine doesn't know is refused, with the field's path.

## How a signal is computed

A signal reads one instrument's own daily bars, up to and including the decision session. It has no value until its whole lookback is there. In this table, n is the lookback.

| Indicator | Value |
| --- | --- |
| `close` | The close. |
| `sma` | Mean of the last n closes. |
| `ema` | Starts at the mean of the first n closes, then moves by 2/(n+1) of the gap to each new close. |
| `total_return` | Close divided by the close n bars earlier, minus 1. |
| `volatility` | Sample standard deviation of the last n daily returns, times the square root of 252. It needs n of 2 or more. |
| `average_turnover` | Mean of average price times volume over n bars. |
| `rsi` | Wilder's, from 0 to 100. The first averages are means of the first n changes. With no losses it is 100, and with no change at all 50. |
| `drawdown` | Close divided by the highest close of the last n bars, minus 1. It is 0 or below, so a 15% fall is -0.15. |

`ema` and `rsi` carry their start with them. The run fetches several lookbacks of history first, so little of it is left.

## How a rebalance is decided

- **Sessions** are the days on which the provider holds at least half its usual bars for the whole exchange, less the days the exchange calendar marks closed. A day your own symbols miss is still a session.
- **Weekly** runs once a week: on the named day, else the next session that week, else the week's last session. **Monthly** and **quarterly** run on the period's first or last session. A range that ends inside a period doesn't end the period. In a year the calendar has no holidays for, a weekday in the range with no bars counts as closed.
- **Selection** needs a bar on the decision session. A symbol the rule names in a condition or an asset may use its last bar, up to 5 sessions old. The run ends with no result when such a symbol has no bar in the range or the 5 sessions before it. Only bars listed on the rule's exchange count.
- **A signal with no value** makes its comparison unknown. A filter that stays unknown doesn't pass. An `if` that stays unknown skips that rebalance: the holdings stay, and the result lists the date.
- **Inverse volatility** skips a symbol with missing or zero volatility. When none is left, the weight stays in cash.
- Until the first rebalance the portfolio is in cash.

## How it trades

- `close` decides on a session's close and fills at that same close. It stands for a market-on-close order and is a little kinder than a real one. `next_open` fills at the next session's open, so a decision on the last session doesn't fill.
- Holdings are whole shares. Sales settle first. When cash doesn't cover the buys with their costs, all of them shrink together.
- A buy with no price at the fill is dropped. A sale with no price waits for the next session with one, until another rebalance is decided. A price of 0 or below counts as missing.
- On the last session every open holding is closed at its last close, with `exit_reason` `end_of_sim`. The equity curve marks holdings at each close, and its last point is the cash after that final sale and its costs.
- Prices are adjusted for splits and not for dividends. A later split rescales earlier prices, so a filter on the price itself sees today's share basis.
- A bar whose price jumps and then reverts within two sessions is bad data, which only the later closes show. A decision reads such a bar as it was printed, since that day nobody could tell. It also stays in the lookback of later decisions, so one bad print can move a drawdown, average or volatility until it leaves the window. Fills and marks leave it out, as every other strategy does: a buy that day is dropped, a sale waits, and a holding keeps its last mark.
- `nse_charting_repaired` first repairs errors in its stored table, for decisions too. It corrects the 3 Jan 2000 scale break using raw exchange prices. It adjusts missed splits, and drops a run of under 10 bars at more than twice, or under half, the price around it, which takes up to 10 later bars to tell. In a symbol's first 60 bars it also drops everything before the last jump of more than 3 times. The result's `provenance.repairs` counts them. Pick `nse_charting` to run without those repairs.

## What the result adds

The result is the usual sweep of one configuration. Each trade is one lot, closed first in, first out, and names what caused each leg:

```json
"rule": {
  "entry": {"rebalance_date": "2025-01-31", "nodes": ["market_trend", "top_momentum"]},
  "exit": {"rebalance_date": "2025-03-28", "nodes": ["market_trend"]}
}
```

`rebalance_date` is the decision's session. `nodes` runs from the root down:

- An entry, or a sale that only trims, names the nodes that gave the symbol its weight.
- A sale of the whole holding names the nodes that held it last time and were reached again. Above, the `if` took its other branch.
- `exit` is `null` for `end_of_sim`.

With an execution profile, each trade also carries `fills`. Each leg there is the whole order it was part of, so trades that share an order repeat it. The trade's own `charges` and `slippage` hold its share.

`meta.rule` holds the rule's name, its schema version, every parameter value used, the revision id and source hash you sent, and `rebalances`: how many were `due`, how many were `made`, and the dates that stayed `undecided`.

### Inspect the universe at a rebalance

Look up the decision date in `detailed[0].universe`. Every scheduled date appears, even when the rule couldn't decide or the run ended before the next open.

```json
{
  "2025-03-04": {
    "eligible": ["NSE:NEXT", "NSE:WIN"],
    "excluded": [
      {"reason": "filter_failed", "filter_index": 1, "instruments": ["NSE:THIN"]},
      {"reason": "filter_unknown", "filter_index": 1, "instruments": ["NSE:IPO"]},
      {"reason": "missing_close", "instruments": ["NSE:OLD"]}
    ]
  }
}
```

`eligible` lists the instruments that passed the universe filters before ranking. A rule can pick one of those stocks or hold cash. An asset named directly in the allocation can sit outside this set.

Each excluded instrument appears once, grouped by the first reason it didn't qualify.

- `missing_close` means the session had no finite, positive close for that instrument. A carried reading can still answer a named condition.
- `filter_failed` means the filter was false. Look up `filter_index` in `provenance.config.rule.universe.filters`, counting from zero. If the second filter requires average turnover of at least 1,000, the example shows that `NSE:THIN` fell below 1,000.
- `filter_unknown` means the filter had no answer. For example, `NSE:IPO` might lack a full turnover window.

An explicit `symbols` list counts from the start, even for symbols with no bars. On a whole exchange, a listing first appears when the provider supplies a session bar, including during warm-up. A stock that later delists can qualify while it trades. Its earlier dates stay in the result. A missing close alone can't distinguish a delisting from a halt or a data gap.

Coverage depends on the provider. For a whole US exchange, `cr` uses `fmp.profile` to identify listings. If a former listing no longer has a profile, include it in an explicit `symbols` list to use any historical bars still available for that ticker.
