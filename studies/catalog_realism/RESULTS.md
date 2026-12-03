# Catalog defaults under realism variants (2026-12-03)

**Question:** four engine behaviours make the seven catalog defaults look better than a trader could get. By how much?

1. The fetch reaches into 2003-2010, when `nse_charting_day` mostly prints splits raw.
2. FY fundamentals are used 45 days after period end.
3. Some stops fill at the close that triggered them.
4. Entries are processed before same-day exits.

**Setup.**
- **Engine.** Every run's engine/, lib/ and run.py trees are those of `2abbc12`.
- **Configs.** Each default is what the platform's form sends (`scripts/benchmark/configs/`).
- **Data.** `nse_charting`, NSE, end 2026-03-19, read once on 2026-12-03 into a snapshot that every arm replays.
- **Environment.** Python 3.13.12, polars 1.37.1, pandas 3.1.2, numpy 2.5.5, pyarrow 26.0.1.
- **Runs.** 88, one per arm and strategy, plus one read of the split calendar. Full tables with each run's checks are in [TABLES.md](TABLES.md); arm definitions are in `arms.py`.

**Checks that held on every run:**
- Each baseline equals an earlier run of the same engine and defaults inside the platform's backtest image, trade for trade.
- Replaying each baseline through the plain engine, with no study code but the cache, gives the same `result.json`.
- Each next-open run's orders equal the baseline's except close-triggered exits, each moved one bar to the next open.
- Σ trade net P&L equals the equity curve's gain.
- No run filled a same-day order or force-closed a position at the end.

## How to read a delta: the noise floor
These are ranked 15-slot portfolios, and small perturbations reroute trades. Two placebos with no realism content set the floor: the start moved 7 days, and the start margin raised 1%. So does a third pair: the 2011-window run against the baseline sliced from the same start date. That pair covers the same dates. It differs in the starting portfolio, empty or carried in, and in where the fetch starts, which the raw-era warm-up arm shows changes nothing for five of the six.

A delta here is *material* when it is at least 0.5 pp of CAGR (2 pp of max drawdown, 0.1 of Sharpe or Calmar, 5% of trades) and also above that floor.

| Strategy | Baseline CAGR / max DD | Floor, CAGR pp | What sets it |
|---|---|---|---|
| eod_breakout | 17.28% / -28.17% | 2.08 | fresh start vs carried portfolio |
| eod_technical | 14.33% / -37.24% | 0.62 | fresh start vs carried portfolio |
| factor_composite | 13.96% / -42.92% | 0.42 | fresh start vs carried portfolio |
| low_pe | 12.65% / -12.08% | 0.03 | placebos |
| momentum_cascade | 17.88% / -23.29% | 1.64 | fresh start vs carried portfolio |
| quality_dip_tiered | 16.81% / -39.30% | 7.49 | fresh start vs carried portfolio (start + 7 days alone: 2.16) |
| trending_value | 14.07% / -52.59% | 3.55 | fresh start vs carried portfolio (start + 7 days alone: 2.81) |

quality_dip_tiered and trending_value move 2 to 3 pp of CAGR when the start moves one week. Any single figure for them carries that spread.

## What each behaviour costs (ΔCAGR in pp; * = material)

| Strategy | Repaired splits, same dates | Lag 60 | Lag 120 (same window / 2011 window) | Exits: the tradeable fill and order (same window / 2011 window) |
|---|---|---|---|---|
| eod_breakout | -4.20* | n/a | n/a | exits first: -7.26* / -4.89* |
| eod_technical | +1.24* | n/a | n/a | exits first: +0.36 / +2.82* |
| factor_composite | -0.41 | 0.00 | +0.10 / +0.44 | next open + exits first: -0.02 / -0.02 |
| low_pe | +0.04 | 0.00 | +0.49 / +0.53* | next open + exits first: +0.20 / +0.20 |
| momentum_cascade | +0.20 | n/a | n/a | next open + exits first: -1.10 / -0.88 |
| quality_dip_tiered | -1.56 | n/a | n/a | next open + exits first: -2.65 / +0.59 |
| trending_value | +1.12 | 0.00 | -3.80* / -3.55 | next open + exits first: +0.14 / +0.41 |

**Split-era prices.**
- **What the repaired provider changes.** `nse_charting_repaired` at the baseline's own dates moves eod_breakout by -4.20 pp (max DD -28.2% to -35.0%) and eod_technical by +1.24 pp. The other five stay inside their floors.
- **It fixes more than the 2003-2010 era.** It also repairs the raw splits after 2011, double-adjusted splits, stray second series and recycled tickers. Sliced from the 2011 window's start, against that run (the R-slice rows), it still moves eod_breakout -3.07 pp and eod_technical +1.50 pp, and the other four's return and risk stay inside their floors. Starting in 2011 alone leaves those defects in.
- **Few trades touch a raw split.** 0 to 6 of each baseline's trades span a raw split event, or exit on its jump bar. So the effect works through signals, ranking and breadth across the universe, not through a few bad trades.
- **The raw-era warm-up arm can't test this.** It runs the 2011 window's dates on a fetch reaching back into the raw era. Every look-back at that start already falls after 2011, so it equals the 2011 window for five strategies; factor_composite's differs by 0.34 pp.
- **The 2011 window itself costs years.** The starts move to 2012-05 (eod_*), 2012-08 (momentum_cascade), 2012-12 (factor_composite), 2013-03 (trending_value) and 2015-02 (quality_dip_tiered).
  - Trimming the prefetch to what the signals read (`arms.WARMUP`) gives back 2011-08 to 2013-02.
  - The window's numbers differ from the baseline's mostly through the years and the starting portfolio.

**Fundamentals lag.**
- **45 to 60 days changes nothing.** The lag-60 runs select the same orders as the baseline in all three (TABLES.md). A one-off count on the cached fundamentals shows why: 0 of factor_composite's 40,926 FY rows change which rebalance first uses them; 39,586 end on 31 March, so day 45 (15 May) and day 60 (30 May) both fall before the 1 June rebalance. low_pe and trending_value rebalance quarterly, and select the same orders as well.
- **60 to 120 days moves the quarterly strategies.** March results then first count in October, not July. trending_value loses 3.80 pp, replicated at -3.55 pp on the 2011 window. low_pe gains 0.49 and 0.53 pp.
- **120 to 180 days** is identical for the quarterly calendars and moves factor_composite +0.18 pp.

**Exits.**
- **Which ordering is tradeable depends on the fill.**
  - A next-open exit and a next-open entry happen at the same open, so the realistic order is exits first.
  - A close exit happens after that day's open entries, so exits first is not tradeable there. TABLES.md marks those rows.
  - The tradeable pairs are exits first for eod_breakout and eod_technical, whose stops already fill at the next open, and next-open fills with exits first for the other five.
- **Five of seven move inside their floors.** eod_technical's two measurements disagree (+0.36, +2.82).
- **eod_breakout loses 7.26 pp, and 4.89 pp on the 2011 window.** These counts come from a one-off comparison of the two runs' trade lists:
  - Exits first refills a slot on the day it frees (1,252 entries on exit days against 525).
  - The extra trades average +1.06%, against +3.23% for the trades they displace.
  - The gap is mostly 2021 (78 pp of that year's return) and 2020 (20 pp).
  - This assumes sale proceeds fund a buy at the same open, as the simulator credits them.
- **Next-open fills alone are an ordering artifact.** With entries first, a next-open exit frees its slot a day late. momentum_cascade loses 7.42 pp that way, and 1.10 pp with exits first.

**Slippage in trades.** The engine's slippage in trades (since `81d568c`) leaves CAGR, drawdown, Sharpe and the curve unchanged. Win rate falls by up to 0.4 pp, profit factor by 0.01 to 0.03, and reported costs rise 43% to 45%.

## Rerun
- **Commands** are in [CLAUDE.md](CLAUDE.md). Run the baseline and the 2011 window cold, and replay the rest with `--replay-only`.
- **Order.** Each next-open and lag run compares its orders with the baseline's (`--compare-orders`), so the baseline runs first.
- **Expected outcome.** A rerun on the same engine and a later data vintage repeats the method, not necessarily these digits.
