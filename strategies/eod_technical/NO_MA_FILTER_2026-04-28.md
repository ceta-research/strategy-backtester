# No MA filter experiment: eod_technical (2026-04-28, re-run 2026-12-26)

**Question.** The Phase 3 audit (`docs/inspection/FINDINGS_eod_technical.md`) found that `close > n_day_ma` rejects 0.13% of the rows that pass every other entry clause. Does dropping it change the champion?

**Answer.** No. Dropping the clause adds 227 candidate orders to 184,228 (0.12%), and the simulator buys none of them. The trades, equity curve and metrics are the same with and without it.

**The first run never tested this.** On 2026-04-28 eod_technical's `build_entry_config` didn't list `disable_close_gt_ma`, so the loader dropped the flag and both runs were the champion. Their identical result said nothing about the clause. The loader now refuses a key its strategy doesn't read.

## Re-run

One sweep with `disable_close_gt_ma: [false, true]`, so both arms share one price fetch. Data: `nse_charting`. The champion window trades from 2012-06-01 and fetches from 2011-01-01. The first run's window trades from 2010-01-01, before most splits in that table are adjusted, and is here only for comparison with the first run.

| | Champion window | First run's window |
|---|---:|---:|
| Candidate orders, clause on | 184,228 | 195,736 |
| Candidate orders, clause off | 184,455 | 195,993 |
| Added by dropping it | 227 | 257 |
| Removed by dropping it | 0 | 0 |
| Trades, clause on and off | 1,228 | 1,355 |
| Trades the same in both | 1,228 | 1,355 |
| CAGR, both | 21.10% | 16.36% |
| Max drawdown, both | -26.52% | -28.95% |
| Calmar, both | 0.796 | 0.565 |
| Sharpe, both | 1.042 | 0.824 |

## Why the added orders never trade

A close at its 5-day high is above its 3-day average unless the stock has no earlier bar or its last three closes are equal. Each order buys at the open after its signal. The added orders are these two groups:

| Added orders | Champion window | First run's window |
|---|---:|---:|
| Signal on the stock's first bar in the data, such as a listing day | 96 | 110 |
| Signal after flat closes, nearly all in liquid ETFs such as LIQUIDBEES | 131 | 147 |

What the simulator did with each:

| Reason | Champion window | First run's window |
|---|---:|---:|
| All 15 slots were full before the day's entries | 57 | 124 |
| Higher-ranked orders took the last slots that day | 41 | 60 |
| The cash left was under one order's size | 79 | 58 |
| The stock was already held | 50 | 15 |

This holds for the champion's 15 positions and its ranking, which puts a stock with too little history to rank last. Rank those first, as the engine did until 2026-10-09 (`ranking_nulls_last: [false]`), and some of the orders from a first-bar signal trade. The effect then changes sign between the windows:

| With `ranking_nulls_last: [false]` | Champion window | First run's window |
|---|---:|---:|
| First-bar orders that trade, clause off | 25 | 28 |
| CAGR, clause on, then off | 22.18%, 22.64% | 17.28%, 16.19% |
| Max drawdown, clause on, then off | -26.93%, -27.69% | -26.43%, -27.12% |

## Recommendation

Keep the clause. Dropping it doesn't change this champion, and neither ranking shows a gain in both windows. When the ranking doesn't hold back a new listing, the clause is what stops its first bar from being a signal to buy at the next open.

## Reproduce

`experiments/config_no_ma_filter.yaml` is the champion plus the flag. With `CR_API_KEY` set, from the repo root:

```bash
.venv/bin/python run.py --config strategies/eod_technical/config_champion.yaml --output results/eod_technical/champion.json
.venv/bin/python run.py --config strategies/eod_technical/experiments/config_no_ma_filter.yaml --output results/eod_technical/no_ma.json
```
