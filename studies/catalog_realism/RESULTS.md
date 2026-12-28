# Catalog defaults under realism variants (2026-12-03)

**Question:** four engine behaviours make the seven catalog defaults look better than a trader could get. By how much?
Two engine champions outside the catalog have their own section: [Two engine champions](#two-engine-champions).

1. The fetch reaches into 2003-2010, when `nse_charting_day` mostly prints splits raw.
2. FY fundamentals are used 45 days after period end.
3. Some stops fill at the close that triggered them.
4. Entries are processed before same-day exits.

**Setup.**
- **Engine.** Every run's engine/, lib/ and run.py trees are those of `2abbc12`.
- **Configs.** Each default is what the platform's form sends (`scripts/benchmark/configs/`).
- **Data.** `nse_charting`, NSE, end 2026-03-19, read once on 2026-12-03 into a snapshot that every arm replays.
- **Environment.** Python 3.13.12, polars 1.37.1, pandas 3.1.2, numpy 2.5.5, pyarrow 26.0.1.
- **Runs.** The original study covered the seven defaults in 88 runs and read the split calendar once. The later `eod_technical` WMIN replay also passed the slippage check, separately from the nine runs counted in [TABLES.md](TABLES.md). See `arms.py` for the arm definitions.

**Checks that held on every run of the seven defaults:**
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
  - For `eod_technical`, the scanner fills every calendar day before measuring the 360-day gain. The 30 trading rows for ranking fit inside that window. With the study's 30-day margin, WMIN replays W's 2011-01-01 fetch with 390 days of prefetch and starts on 2012-01-26, 110 days earlier than W. Its first trade opened on 2012-02-01.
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

## Two engine champions
**Question:** the same, for two configs under `strategies/` that the catalog doesn't send: `enhanced_breakout/config_champion.yaml` and `eod_technical/config_adaptive_tsl_30_3.yaml`, eod_technical with an adaptive trailing stop (once a position is up 30%, the stop tightens from 10% to 3%). TABLES.md has them as `enhanced_breakout` and `eod_technical_atsl`.

**Setup.**
- **Engine and data** as above: 2abbc12's trees, the same environment and the same snapshot. The adaptive config sends eod_technical's queries. enhanced_breakout ends 2025-01-01, so its two windows were cut from the snapshot's full-table read; each cut equals the API's stored answer for the same dates, row for row.
- **The adaptive config is eod_technical's default plus the stop.** After the config loader they differ in those two keys only. Its baseline's orders have eod_technical's baseline's entries; 30,200 of 195,816 exits come earlier and none later.
- **Runs.** 23. Neither config reads fundamentals, so no lag arms. The adaptive config's stops already fill at the next open, so it has no next-open arms. Two arms are new:
  - **RX**, repaired prices with the tradeable exit order (the repaired provider, exits first, and next-open fills for enhanced_breakout), against R;
  - **END**, enhanced_breakout's baseline run to 2026-03-19, the seven's end date.
- **enhanced_breakout starts idle.** Its quality screen needs three positive years, 756 trading rows, and its config prefetches 800 calendar days. Its baseline makes no trade until 2011-05-30, 17 months into the window (2011-01-19 on repaired prices), and its 2010-2025 CAGR counts that stretch. Its W fetches from 2011 with 1,143 days, enough for the screen, and starts 2014-02-17. P, which reads the older history, equals W, so W is warm at its start.

**What each behaviour costs (ΔCAGR in pp; * = material)**

| Config | Baseline CAGR / max DD | Floor, CAGR pp | Repaired splits, same dates | Exits: the tradeable fill and order (same window / 2011 window) | Repaired + tradeable exits |
|---|---|---|---|---|---|
| enhanced_breakout | 15.44% / -24.92% | 5.04 | +1.82 | next open + exits first: +0.77 / +1.05 | 15.65% / -29.18% (-1.61 against R) |
| eod_technical_atsl | 18.03% / -27.83% | 0.54 | -1.98* | exits first: +2.30* / +1.06* | 17.55% / -27.52% (+1.50* against R) |

- **enhanced_breakout moves more on noise than on any behaviour.**
  - A start one week later adds 2.40 pp, and a 1% larger margin 1.29 pp.
  - Starting empty at W's start instead of carrying the baseline's book moves it 5.04 pp of CAGR and 13.7 pp of max drawdown.
  - No arm clears that floor. It holds ten positions on Rs 10 lakh, where its liquidity cap barely binds.
  - Run to 2026-03-19 (END) it is 13.21%: the first quarter of 2026 loses 15.3%.
- **eod_technical_atsl has a small floor** (placebos 0.11 pp, fresh start 0.54 pp).
  - **Repaired prices cost 1.98 pp, mostly one trade.** In April 2019 the baseline buys TATASTEEL on the stray Rs 7 series and sells on the real Rs 47 one, for Rs 80 lakh. The repaired provider drops it, and 2019 falls from +42.8% to +4.8%. A 2011 start keeps it: R against W from W's start is -3.38 pp.
  - **Exits first adds return here:** 2.30 pp on raw prices, 1.50 on repaired ones and 1.06 on the 2011 window, all material. The tightened stop frees slots often, and exits first refills them at the same open.
- **Same-day orders.** enhanced_breakout makes 8 to 13 per run: a stop on the entry bar, or an entry on an instrument's last bar. Under exits first the simulator never exits a same-day order, so 8 or 9 trades per exits-first run end as end-of-run closes. All of them entered on 2024-12-31, the window's last bar, so none held a slot. The adaptive config has one same-day order, in R and RX, and no end-of-run trade.
- **Fills that stay at a close.** After the next-open patch, enhanced_breakout still exits at the close on an instrument's last bar in the frame. The oracle counts those as identical. The adaptive config's anomalous-drop exits fill on the trigger bar at 80% of the prior close, as eod_technical's do above.
- **No slippage rows.** The slippage-in-trades change leaves returns unchanged on the seven, and the engine here already has it.

**Against the October figures.** On 9 Oct 2026 data these configs ran at 15.87% (enhanced_breakout) and 18.47% (adaptive) on raw prices, and 16.84% and 16.26% on a repaired snapshot. That repaired run used the long-window study's own snapshot provider (`studies/long_window/providers.py`), not `nse_charting_repaired`.
- **Raw prices.**
  - enhanced_breakout's 15.44% has the October run's trades, one for one, until 2017-08-22, and 430 of its 439 entries. Most of the -0.43 pp is one 2021 trade the October run took and this one didn't: its slot went to another name.
  - The adaptive 18.03% matches until 2017-10-29 and shares 1,623 of 1,638 entries. Its -0.44 pp is the drift eod_technical's default shows between the two vintages (14.77% to 14.33%).
- **No engine change since then touches these runs.** The charting provider, both generators, ranking, the scanner and the order generator are unchanged, and the simulator's change only alters sizing under exits first. So the raw gaps are data revisions.
- **Repaired prices:** 17.26% against 16.84%, and 16.05% against 16.26%, with 382 of 439 and 1,657 of 1,673 entries in common. Both the data vintage and the repair path differ.

**What can be quoted.** The figure to quote is RX: repaired prices, the tradeable exit order and the config's own dates.
- **eod_technical_atsl: 17.55% CAGR, -27.52% max drawdown,** 2010-01-01 to 2026-03-19, within 0.54 pp. The October 16.26% is 1.3 pp under it, because it fills entries before exits.
- **enhanced_breakout: no single figure.** RX is 15.65% for 2010-01-01 to 2025-01-01, idle until 2011-01-19. But a start one week later moves it 2.4 pp and a fresh start 5 pp, so quote a range, about 13% to 18% across the start and end dates tried here, or nothing.

## Rerun
- **The engine has moved.** Since 2026-12 its defaults are what arms N, NX and A turn on (next-open fills, exits first, a 120-day lag), and its catalog defaults fetch from 2011. To repeat these tables, check out `8338623`; on later engines `run_arm.py` refuses those arms ([CLAUDE.md](CLAUDE.md)).
  - To reproduce the later `eod_technical` WMIN row, bring its `WARMUP` entry in `arms.py` into that checkout and run `eod_technical WMIN` with `--replay-only` against W's cache.
- **Commands** are in [CLAUDE.md](CLAUDE.md). Run the baselines, the 2011 windows and one R cold, and replay the rest with `--replay-only`. Every R and RX run replays that R's full-table read and its split calendar.
- **Order.** Each next-open and lag run compares its orders with the baseline's (`--compare-orders`), so the baseline runs first.
- **The champions alone.** Some of their runs lean on the seven's:
  - R and RX replay one R's cold reads (above), so run one of the champions' R runs cold first.
  - enhanced_breakout's END sends trending_value's baseline query, so run that cold first, or END cold.
  - eod_technical_atsl's baseline compares its orders with eod_technical's baseline run, whose folder must hold its `orders.parquet` and `meta.json`.
- **Expected outcome.** A rerun on the same engine and a later data vintage repeats the method, not necessarily these digits.
