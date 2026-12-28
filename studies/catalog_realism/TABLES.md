### eod_breakout

Engine 2abbc12 (every run's engine/, lib/ and run.py trees match it), provider nse_charting, NSE, every symbol the default's scanner passes. B: 2010-01-01 to 2026-03-19, fetch from 2008-08-19. W: 2012-05-15 to 2026-03-19, fetch from 2011-01-01.

| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| B | form default |  | 17.28% | -28.17% | 0.97 | 0.61 | 2009 | 43.50% | 1.36 | 25,698,891 |  |  |  |  |  |  |
| B-slice | B from W's start |  | 19.74% | -28.17% | 1.08 | 0.70 | 1777 | 44.46% | 1.36 | 25,179,280 |  |  |  |  |  |  |
| PL7 | placebo: start +7 days | B | 17.30% | -28.17% | 0.97 | 0.61 | 2009 | 43.50% | 1.36 | 25,698,891 | +0.02 | +0.00 | +0.00 | +0.00 | +0 | no |
| PLM | placebo: margin +1% | B | 17.08% | -28.16% | 0.95 | 0.61 | 2017 | 43.23% | 1.35 | 25,608,051 | -0.20 | +0.01 | -0.02 | -0.01 | +8 | no |
| W | fetch from 2011, form prefetch | B-slice | 17.66% | -28.39% | 0.93 | 0.62 | 1830 | 43.99% | 1.32 | 19,682,611 | -2.08 | -0.22 | -0.15 | -0.08 | +53 |  |
| WMIN | fetch from 2011, trimmed prefetch |  | 17.24% | -31.24% | 0.93 | 0.55 | 1876 | 43.66% | 1.32 | 20,765,277 |  |  |  |  |  |  |
| P | W's start, raw-era warm-up | B-slice | 17.66% | -28.39% | 0.93 | 0.62 | 1830 | 43.99% | 1.32 | 19,682,611 | -2.08 | -0.22 | -0.15 | -0.08 | +53 |  |
| X | exits first | B | 10.01% | -36.22% | 0.50 | 0.28 | 2087 | 41.93% | 1.19 | 14,582,562 | -7.26 | -8.05 | -0.47 | -0.34 | +78 | cagr, max_drawdown, sharpe_ratio, calmar_ratio |
| A | all (lag 120) | W | 12.77% | -37.33% | 0.64 | 0.34 | 1918 | 42.13% | 1.20 | 15,421,413 | -4.89 | -8.95 | -0.29 | -0.28 | +88 | cagr, max_drawdown, sharpe_ratio, calmar_ratio |
| R | repaired provider | B | 13.08% | -35.00% | 0.68 | 0.37 | 2072 | 42.81% | 1.27 | 17,501,490 | -4.20 | -6.84 | -0.29 | -0.24 | +63 | cagr, max_drawdown, sharpe_ratio, calmar_ratio |
| R-slice | R from W's start | W | 14.60% | -35.00% | 0.74 | 0.42 | 1839 | 43.01% | 1.27 | 16,965,981 | -3.07 | -6.62 | -0.19 | -0.21 | +9 | cagr, max_drawdown, sharpe_ratio, calmar_ratio |
| S-before | engine without slippage in trades |  | 17.28% | -28.17% | 0.97 | 0.61 | 2009 | 43.70% | 1.39 | 17,749,031 |  |  |  |  |  |  |
| S-after | engine with slippage in trades | S-before | 17.28% | -28.17% | 0.97 | 0.61 | 2009 | 43.50% | 1.36 | 25,698,891 | +0.00 | +0.00 | +0.00 | +0.00 | +0 |  |

- G1b, B against the earlier 2abbc12 run: trades equal, equity equal, 0 summary fields differ
- G1a, plain engine replay of B: trades equal, equity equal, 0 summary fields differ
- Slippage identity: holds in 10 of 10 runs
- End-of-run force-closed trades: none. Same-day orders: {'R': 1}.
- B trades spanning a raw split event on or after 2011-01-01: 1 (NSE:BALKRISIND)
- A trades spanning a raw split event on or after 2011-01-01: 1 (NSE:BALKRISIND)
- R trades spanning a raw split event on or after 2011-01-01: 1 (NSE:BALKRISIND)
- Across B's whole fetch window: 224 raw split events; 3 B trades span one, 2 exit on the jump bar itself, and 0 enter within 10 days after one
- Noise floor (largest move either placebo makes against B, or W against B-slice): CAGR +2.08 pp, max DD +0.22 pp, Sharpe +0.15, Calmar +0.08, trades +53

### eod_technical

Engine 2abbc12 (every run's engine/, lib/ and run.py trees match it), provider nse_charting, NSE, every symbol the default's scanner passes. B: 2010-01-01 to 2026-03-19, fetch from 2008-08-19. W: 2012-05-15 to 2026-03-19, fetch from 2011-01-01.

| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| B | form default |  | 14.33% | -37.24% | 0.57 | 0.38 | 1412 | 40.72% | 1.35 | 12,956,146 |  |  |  |  |  |  |
| B-slice | B from W's start |  | 17.14% | -37.24% | 0.68 | 0.46 | 1225 | 41.14% | 1.36 | 12,548,369 |  |  |  |  |  |  |
| PL7 | placebo: start +7 days | B | 14.59% | -37.24% | 0.59 | 0.39 | 1396 | 40.90% | 1.37 | 12,912,138 | +0.26 | -0.00 | +0.01 | +0.01 | -16 | no |
| PLM | placebo: margin +1% | B | 14.51% | -37.24% | 0.58 | 0.39 | 1402 | 40.80% | 1.36 | 13,260,388 | +0.18 | +0.00 | +0.01 | +0.00 | -10 | no |
| W | fetch from 2011, form prefetch | B-slice | 16.52% | -37.52% | 0.65 | 0.44 | 1228 | 41.12% | 1.35 | 12,253,223 | -0.62 | -0.28 | -0.03 | -0.02 | +3 |  |
| WMIN | fetch from 2011, trimmed prefetch |  | 18.09% | -37.52% | 0.72 | 0.48 | 1241 | 41.18% | 1.37 | 15,115,810 |  |  |  |  |  |  |
| P | W's start, raw-era warm-up | B-slice | 16.52% | -37.52% | 0.65 | 0.44 | 1228 | 41.12% | 1.35 | 12,253,223 | -0.62 | -0.28 | -0.03 | -0.02 | +3 |  |
| X | exits first | B | 14.69% | -37.14% | 0.59 | 0.40 | 1407 | 40.65% | 1.41 | 12,197,873 | +0.36 | +0.09 | +0.02 | +0.01 | -5 | no |
| A | all (lag 120) | W | 19.34% | -37.65% | 0.77 | 0.51 | 1241 | 41.34% | 1.45 | 14,292,515 | +2.82 | -0.13 | +0.12 | +0.07 | +13 | cagr, sharpe_ratio |
| R | repaired provider | B | 15.56% | -29.26% | 0.75 | 0.53 | 1439 | 41.07% | 1.38 | 14,825,115 | +1.24 | +7.98 | +0.18 | +0.15 | +27 | cagr, max_drawdown, sharpe_ratio, calmar_ratio |
| R-slice | R from W's start | W | 18.02% | -29.26% | 0.87 | 0.62 | 1244 | 41.40% | 1.39 | 14,385,487 | +1.50 | +8.26 | +0.22 | +0.18 | +16 | cagr, max_drawdown, sharpe_ratio, calmar_ratio |
| S-before | engine without slippage in trades |  | 14.33% | -37.24% | 0.57 | 0.38 | 1412 | 40.86% | 1.38 | 8,953,687 |  |  |  |  |  |  |
| S-after | engine with slippage in trades | S-before | 14.33% | -37.24% | 0.57 | 0.38 | 1412 | 40.72% | 1.35 | 12,956,146 | +0.00 | +0.00 | +0.00 | +0.00 | +0 |  |

- G1b, B against the earlier 2abbc12 run: trades equal, equity equal, 0 summary fields differ
- G1a, plain engine replay of B: trades equal, equity equal, 0 summary fields differ
- Slippage identity: holds in 9 of 9 runs
- End-of-run force-closed trades: none. Same-day orders: {'R': 1}.
- B trades spanning a raw split event on or after 2011-01-01: 2 (NSE:BALKRISIND, NSE:DWARKESH)
- A trades spanning a raw split event on or after 2011-01-01: 2 (NSE:BALKRISIND, NSE:DWARKESH)
- R trades spanning a raw split event on or after 2011-01-01: 2 (NSE:BALKRISIND, NSE:DWARKESH)
- Across B's whole fetch window: 224 raw split events; 3 B trades span one, 2 exit on the jump bar itself, and 0 enter within 10 days after one
- Noise floor (largest move either placebo makes against B, or W against B-slice): CAGR +0.62 pp, max DD +0.28 pp, Sharpe +0.03, Calmar +0.02, trades +16

### factor_composite

Engine 2abbc12 (every run's engine/, lib/ and run.py trees match it), provider nse_charting, NSE, every symbol the default's scanner passes. B: 2010-01-01 to 2026-03-19, fetch from 2008-02-01. W: 2012-12-01 to 2026-03-19, fetch from 2011-01-01.

| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| B | form default |  | 13.96% | -42.92% | 0.50 | 0.33 | 2708 | 52.22% | 1.29 | 17,460,224 |  |  |  |  |  |  |
| B-slice | B from W's start |  | 17.13% | -42.92% | 0.62 | 0.40 | 2218 | 52.89% | 1.31 | 16,466,894 |  |  |  |  |  |  |
| PL7 | placebo: start +7 days | B | 13.96% | -42.92% | 0.51 | 0.33 | 2705 | 52.35% | 1.29 | 17,423,331 | +0.01 | -0.00 | +0.00 | +0.00 | -3 | no |
| PLM | placebo: margin +1% | B | 14.08% | -42.92% | 0.51 | 0.33 | 2705 | 52.31% | 1.30 | 17,926,455 | +0.13 | +0.00 | +0.01 | +0.00 | -3 | no |
| W | fetch from 2011, form prefetch | B-slice | 16.71% | -43.19% | 0.60 | 0.39 | 2217 | 53.04% | 1.30 | 15,636,829 | -0.42 | -0.27 | -0.02 | -0.01 | -1 |  |
| WMIN | fetch from 2011, trimmed prefetch |  | 17.67% | -43.20% | 0.65 | 0.41 | 2368 | 53.34% | 1.31 | 20,456,744 |  |  |  |  |  |  |
| P | W's start, raw-era warm-up | B-slice | 17.05% | -42.93% | 0.62 | 0.40 | 2215 | 52.91% | 1.31 | 16,055,781 | -0.08 | -0.00 | -0.00 | -0.00 | -3 |  |
| L60 | lag 60 | B | 13.96% | -42.92% | 0.50 | 0.33 | 2708 | 52.22% | 1.29 | 17,460,224 | +0.00 | +0.00 | +0.00 | +0.00 | +0 | no |
| L120 | lag 120 | B | 14.06% | -42.09% | 0.51 | 0.33 | 2705 | 52.31% | 1.28 | 18,658,747 | +0.10 | +0.83 | +0.01 | +0.01 | -3 | no |
| L180 | lag 180 | B | 14.24% | -40.44% | 0.52 | 0.35 | 2707 | 52.49% | 1.29 | 18,839,894 | +0.28 | +2.48 | +0.02 | +0.03 | -1 | max_drawdown |
| X | exits first (not tradeable: close exits fund open entries) | B | 13.96% | -42.92% | 0.50 | 0.33 | 2708 | 52.22% | 1.29 | 17,460,224 | +0.00 | +0.00 | +0.00 | +0.00 | +0 |  |
| N | next-open fills | B | 13.94% | -43.85% | 0.50 | 0.32 | 2707 | 52.27% | 1.29 | 17,514,195 | -0.02 | -0.92 | -0.00 | -0.01 | -1 | no |
| NX | next-open + exits first | B | 13.94% | -43.85% | 0.50 | 0.32 | 2707 | 52.27% | 1.29 | 17,514,195 | -0.02 | -0.92 | -0.00 | -0.01 | -1 | no |
| A | all (lag 120) | W | 17.13% | -42.80% | 0.63 | 0.40 | 2218 | 53.20% | 1.29 | 17,350,685 | +0.42 | +0.39 | +0.02 | +0.01 | +1 | no |
| A60 | all (lag 60) | W | 16.70% | -44.12% | 0.60 | 0.38 | 2215 | 53.09% | 1.30 | 15,692,859 | -0.02 | -0.93 | -0.00 | -0.01 | -2 | no |
| R | repaired provider | B | 13.55% | -44.02% | 0.48 | 0.31 | 2705 | 51.35% | 1.25 | 18,272,147 | -0.41 | -1.10 | -0.02 | -0.02 | -3 | no |
| R-slice | R from W's start | W | 16.57% | -44.02% | 0.59 | 0.38 | 2215 | 51.87% | 1.26 | 17,276,530 | -0.15 | -0.83 | -0.02 | -0.01 | -2 | no |
| S-before | engine without slippage in trades |  | 13.96% | -42.92% | 0.50 | 0.33 | 2708 | 52.58% | 1.32 | 12,078,875 |  |  |  |  |  |  |
| S-after | engine with slippage in trades | S-before | 13.96% | -42.92% | 0.50 | 0.33 | 2708 | 52.22% | 1.29 | 17,460,224 | +0.00 | +0.00 | +0.00 | +0.00 | +0 |  |

- G1b, B against the earlier 2abbc12 run: trades equal, equity equal, 0 summary fields differ
- G1a, plain engine replay of B: trades equal, equity equal, 0 summary fields differ
- N orders against B: 5633 identical, 96 exits moved one bar to the next open, 0 other, 0 only in B, 0 only in N
- NX orders against B: 5633 identical, 96 exits moved one bar to the next open, 0 other, 0 only in B, 0 only in NX
- L60 orders against B: 5729 identical, 0 exits moved one bar to the next open, 0 other, 0 only in B, 0 only in L60
- L120 orders against B: 5528 identical, 0 exits moved one bar to the next open, 0 other, 201 only in B, 201 only in L120
- L180 orders against B: 5347 identical, 0 exits moved one bar to the next open, 0 other, 382 only in B, 382 only in L180
- Slippage identity: holds in 16 of 16 runs
- End-of-run force-closed trades: none. Same-day orders: none.
- B trades spanning a raw split event on or after 2011-01-01: 4 (NSE:DIXON, NSE:LAURUSLABS, NSE:TITAGARH, NSE:WELSPUNLIV)
- A trades spanning a raw split event on or after 2011-01-01: 4 (NSE:DIXON, NSE:LAURUSLABS, NSE:TITAGARH, NSE:WELSPUNLIV)
- R trades spanning a raw split event on or after 2011-01-01: 5 (NSE:COSMOFIRST, NSE:DIXON, NSE:LAURUSLABS, NSE:TITAGARH, NSE:WELSPUNLIV)
- Across B's whole fetch window: 242 raw split events; 6 B trades span one, 6 exit on the jump bar itself, and 0 enter within 10 days after one
- Noise floor (largest move either placebo makes against B, or W against B-slice): CAGR +0.42 pp, max DD +0.27 pp, Sharpe +0.02, Calmar +0.01, trades +3

### low_pe

Engine 2abbc12 (every run's engine/, lib/ and run.py trees match it), provider nse_charting, NSE, every symbol the default's scanner passes. B: 2018-01-01 to 2026-03-19, fetch from 2017-03-07.

| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| B | form default |  | 12.65% | -12.08% | 1.04 | 1.05 | 746 | 53.62% | 2.18 | 905,652 |  |  |  |  |  |  |
| PL7 | placebo: start +7 days | B | 12.68% | -12.08% | 1.04 | 1.05 | 746 | 53.62% | 2.18 | 905,652 | +0.03 | +0.00 | +0.00 | +0.00 | +0 | no |
| PLM | placebo: margin +1% | B | 12.65% | -12.08% | 1.04 | 1.05 | 746 | 53.62% | 2.18 | 914,530 | +0.00 | -0.00 | +0.00 | +0.00 | +0 | no |
| L60 | lag 60 | B | 12.65% | -12.08% | 1.04 | 1.05 | 746 | 53.62% | 2.18 | 905,652 | +0.00 | +0.00 | +0.00 | +0.00 | +0 | no |
| L120 | lag 120 | B | 13.14% | -12.41% | 1.08 | 1.06 | 729 | 54.05% | 2.23 | 934,132 | +0.49 | -0.33 | +0.04 | +0.01 | -17 | no |
| L180 | lag 180 | B | 13.14% | -12.41% | 1.08 | 1.06 | 729 | 54.05% | 2.23 | 934,132 | +0.49 | -0.33 | +0.04 | +0.01 | -17 | no |
| X | exits first (not tradeable: close exits fund open entries) | B | 12.65% | -12.08% | 1.04 | 1.05 | 746 | 53.62% | 2.18 | 905,652 | +0.00 | +0.00 | +0.00 | +0.00 | +0 |  |
| N | next-open fills | B | 12.85% | -12.00% | 1.06 | 1.07 | 746 | 53.62% | 2.23 | 912,062 | +0.20 | +0.08 | +0.02 | +0.02 | +0 | no |
| NX | next-open + exits first | B | 12.85% | -12.00% | 1.06 | 1.07 | 746 | 53.62% | 2.23 | 912,062 | +0.20 | +0.08 | +0.02 | +0.02 | +0 | no |
| A | all (lag 120) | B | 13.38% | -12.03% | 1.10 | 1.11 | 729 | 54.05% | 2.28 | 942,427 | +0.73 | +0.04 | +0.06 | +0.06 | -17 | cagr |
| A60 | all (lag 60) | B | 12.85% | -12.00% | 1.06 | 1.07 | 746 | 53.62% | 2.23 | 912,062 | +0.20 | +0.08 | +0.02 | +0.02 | +0 | no |
| R | repaired provider | B | 12.68% | -12.08% | 1.04 | 1.05 | 745 | 53.69% | 2.19 | 906,536 | +0.04 | +0.00 | +0.00 | +0.00 | -1 | no |
| S-before | engine without slippage in trades |  | 12.65% | -12.08% | 1.04 | 1.05 | 746 | 53.62% | 2.21 | 635,097 |  |  |  |  |  |  |
| S-after | engine with slippage in trades | S-before | 12.65% | -12.08% | 1.04 | 1.05 | 746 | 53.62% | 2.18 | 905,652 | +0.00 | +0.00 | +0.00 | +0.00 | +0 |  |

- G1b, B against the earlier 2abbc12 run: trades equal, equity equal, 0 summary fields differ
- G1a, plain engine replay of B: trades equal, equity equal, 0 summary fields differ
- N orders against B: 446 identical, 302 exits moved one bar to the next open, 0 other, 0 only in B, 0 only in N
- NX orders against B: 446 identical, 302 exits moved one bar to the next open, 0 other, 0 only in B, 0 only in NX
- L60 orders against B: 748 identical, 0 exits moved one bar to the next open, 0 other, 0 only in B, 0 only in L60
- L120 orders against B: 623 identical, 0 exits moved one bar to the next open, 0 other, 125 only in B, 109 only in L120
- L180 orders against B: 623 identical, 0 exits moved one bar to the next open, 0 other, 125 only in B, 109 only in L180
- Slippage identity: holds in 13 of 13 runs
- End-of-run force-closed trades: none. Same-day orders: none.
- B trades spanning a raw split event on or after 2011-01-01: 0
- A trades spanning a raw split event on or after 2011-01-01: 0
- R trades spanning a raw split event on or after 2011-01-01: 0
- Across B's whole fetch window: 95 raw split events; 0 B trades span one, 0 exit on the jump bar itself, and 0 enter within 10 days after one
- Noise floor (largest move either placebo makes against B, or W against B-slice): CAGR +0.03 pp, max DD +0.00 pp, Sharpe +0.00, Calmar +0.00, trades +0

### momentum_cascade

Engine 2abbc12 (every run's engine/, lib/ and run.py trees match it), provider nse_charting, NSE, every symbol the default's scanner passes. B: 2010-01-01 to 2026-03-19, fetch from 2008-05-11. W: 2012-08-23 to 2026-03-19, fetch from 2011-01-01.

| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| B | form default |  | 17.88% | -23.29% | 0.94 | 0.77 | 548 | 48.36% | 2.03 | 7,065,235 |  |  |  |  |  |  |
| B-slice | B from W's start |  | 21.84% | -23.29% | 1.13 | 0.94 | 482 | 50.83% | 2.06 | 6,937,355 |  |  |  |  |  |  |
| PL7 | placebo: start +7 days | B | 18.14% | -24.29% | 0.95 | 0.75 | 544 | 48.90% | 2.07 | 7,081,552 | +0.27 | -1.00 | +0.01 | -0.02 | -4 | no |
| PLM | placebo: margin +1% | B | 17.87% | -23.29% | 0.94 | 0.77 | 548 | 48.36% | 2.03 | 7,127,487 | -0.00 | -0.00 | +0.00 | -0.00 | +0 | no |
| W | fetch from 2011, form prefetch | B-slice | 20.20% | -28.13% | 1.01 | 0.72 | 503 | 51.09% | 2.02 | 5,957,793 | -1.64 | -4.84 | -0.12 | -0.22 | +21 |  |
| WMIN | fetch from 2011, trimmed prefetch |  | 20.83% | -28.12% | 1.04 | 0.74 | 510 | 49.80% | 2.03 | 6,445,859 |  |  |  |  |  |  |
| P | W's start, raw-era warm-up | B-slice | 20.20% | -28.13% | 1.01 | 0.72 | 503 | 51.09% | 2.02 | 5,957,793 | -1.64 | -4.84 | -0.12 | -0.22 | +21 |  |
| X | exits first (not tradeable: close exits fund open entries) | B | 12.01% | -30.88% | 0.55 | 0.39 | 552 | 42.57% | 1.52 | 4,152,178 | -5.86 | -7.59 | -0.39 | -0.38 | +4 |  |
| N | next-open fills | B | 10.46% | -41.29% | 0.50 | 0.25 | 558 | 43.73% | 1.47 | 3,769,222 | -7.42 | -18.00 | -0.44 | -0.51 | +10 | cagr, max_drawdown, sharpe_ratio, calmar_ratio |
| NX | next-open + exits first | B | 16.78% | -25.56% | 0.86 | 0.66 | 548 | 49.09% | 1.87 | 6,566,083 | -1.10 | -2.27 | -0.08 | -0.11 | +0 | no |
| A | all (lag 120) | W | 19.32% | -30.24% | 0.95 | 0.64 | 499 | 51.10% | 1.89 | 5,738,319 | -0.88 | -2.11 | -0.06 | -0.08 | -4 | no |
| R | repaired provider | B | 18.08% | -29.92% | 0.94 | 0.60 | 568 | 48.42% | 2.00 | 7,395,832 | +0.20 | -6.63 | -0.00 | -0.16 | +20 | max_drawdown |
| R-slice | R from W's start | W | 21.65% | -29.92% | 1.11 | 0.72 | 499 | 50.30% | 2.02 | 7,256,625 | +1.45 | -1.80 | +0.10 | +0.01 | -4 | no |
| S-before | engine without slippage in trades |  | 17.88% | -23.29% | 0.94 | 0.77 | 548 | 48.54% | 2.05 | 4,877,229 |  |  |  |  |  |  |
| S-after | engine with slippage in trades | S-before | 17.88% | -23.29% | 0.94 | 0.77 | 548 | 48.36% | 2.03 | 7,065,235 | +0.00 | +0.00 | +0.00 | +0.00 | +0 |  |

- G1b, B against the earlier 2abbc12 run: trades equal, equity equal, 0 summary fields differ
- G1a, plain engine replay of B: trades equal, equity equal, 0 summary fields differ
- N orders against B: 467 identical, 24857 exits moved one bar to the next open (1788 max-hold exits, 23069 stop exits), 0 other, 0 only in B, 0 only in N
- NX orders against B: 467 identical, 24857 exits moved one bar to the next open (1788 max-hold exits, 23069 stop exits), 0 other, 0 only in B, 0 only in NX
- Slippage identity: holds in 12 of 12 runs
- End-of-run force-closed trades: none. Same-day orders: none.
- B trades spanning a raw split event on or after 2011-01-01: 2 (NSE:ASTRAL, NSE:LAURUSLABS)
- A trades spanning a raw split event on or after 2011-01-01: 3 (NSE:ASTRAL, NSE:DIXON, NSE:LAURUSLABS)
- R trades spanning a raw split event on or after 2011-01-01: 2 (NSE:ASTRAL, NSE:LAURUSLABS)
- Across B's whole fetch window: 230 raw split events; 4 B trades span one, 4 exit on the jump bar itself, and 0 enter within 10 days after one
- Noise floor (largest move either placebo makes against B, or W against B-slice): CAGR +1.64 pp, max DD +4.84 pp, Sharpe +0.12, Calmar +0.22, trades +21

### quality_dip_tiered

Engine 2abbc12 (every run's engine/, lib/ and run.py trees match it), provider nse_charting, NSE, every symbol the default's scanner passes. B: 2010-01-01 to 2026-03-19, fetch from 2005-11-23. W: 2015-02-09 to 2026-03-19, fetch from 2011-01-01.

| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| B | form default |  | 16.81% | -39.30% | 0.71 | 0.43 | 528 | 69.51% | 2.35 | 4,899,917 |  |  |  |  |  |  |
| B-slice | B from W's start |  | 23.52% | -33.60% | 0.97 | 0.70 | 380 | 70.53% | 2.41 | 4,586,154 |  |  |  |  |  |  |
| PL7 | placebo: start +7 days | B | 14.65% | -41.53% | 0.62 | 0.35 | 533 | 66.42% | 2.05 | 4,118,168 | -2.16 | -2.24 | -0.09 | -0.07 | +5 | no |
| PLM | placebo: margin +1% | B | 16.46% | -39.30% | 0.70 | 0.42 | 524 | 69.27% | 2.28 | 4,806,628 | -0.35 | -0.00 | -0.01 | -0.01 | -4 | no |
| W | fetch from 2011, form prefetch | B-slice | 16.03% | -47.11% | 0.60 | 0.34 | 391 | 65.98% | 2.01 | 2,140,807 | -7.49 | -13.51 | -0.37 | -0.36 | +11 |  |
| WMIN | fetch from 2011, trimmed prefetch |  | 16.05% | -33.50% | 0.70 | 0.48 | 399 | 64.91% | 2.17 | 2,742,576 |  |  |  |  |  |  |
| P | W's start, raw-era warm-up | B-slice | 16.03% | -47.11% | 0.60 | 0.34 | 391 | 65.98% | 2.01 | 2,140,807 | -7.49 | -13.51 | -0.37 | -0.36 | +11 |  |
| X | exits first (not tradeable: close exits fund open entries) | B | 8.97% | -63.27% | 0.31 | 0.14 | 488 | 64.14% | 1.58 | 2,255,547 | -7.84 | -23.98 | -0.40 | -0.29 | -40 |  |
| N | next-open fills | B | 13.19% | -44.01% | 0.53 | 0.30 | 491 | 69.25% | 2.10 | 3,077,832 | -3.62 | -4.71 | -0.18 | -0.13 | -37 | total_trades |
| NX | next-open + exits first | B | 14.16% | -41.48% | 0.58 | 0.34 | 514 | 67.12% | 2.10 | 3,639,861 | -2.65 | -2.18 | -0.13 | -0.09 | -14 | no |
| A | all (lag 120) | W | 16.62% | -44.72% | 0.63 | 0.37 | 398 | 66.58% | 2.04 | 2,256,268 | +0.59 | +2.40 | +0.02 | +0.03 | +7 | no |
| R | repaired provider | B | 15.25% | -44.52% | 0.64 | 0.34 | 510 | 69.02% | 2.07 | 4,350,033 | -1.56 | -5.22 | -0.08 | -0.09 | -18 | no |
| R-slice | R from W's start | W | 18.58% | -44.52% | 0.73 | 0.42 | 368 | 70.11% | 2.09 | 3,963,355 | +2.55 | +2.59 | +0.13 | +0.08 | -23 | total_trades |
| S-before | engine without slippage in trades |  | 16.81% | -39.30% | 0.71 | 0.43 | 528 | 69.51% | 2.37 | 3,384,156 |  |  |  |  |  |  |
| S-after | engine with slippage in trades | S-before | 16.81% | -39.30% | 0.71 | 0.43 | 528 | 69.51% | 2.35 | 4,899,917 | +0.00 | +0.00 | +0.00 | +0.00 | +0 |  |

- G1b, B against the earlier 2abbc12 run: trades equal, equity equal, 0 summary fields differ
- G1a, plain engine replay of B: trades equal, equity equal, 0 summary fields differ
- N orders against B: 42888 identical, 334777 exits moved one bar to the next open (90389 max-hold exits, 244388 stop exits), 0 other, 0 only in B, 0 only in N
- NX orders against B: 42888 identical, 334777 exits moved one bar to the next open (90389 max-hold exits, 244388 stop exits), 0 other, 0 only in B, 0 only in NX
- Slippage identity: holds in 12 of 12 runs
- End-of-run force-closed trades: none. Same-day orders: {'R': 2}.
- B trades spanning a raw split event on or after 2011-01-01: 1 (NSE:PCBL)
- A trades spanning a raw split event on or after 2011-01-01: 0
- R trades spanning a raw split event on or after 2011-01-01: 1 (NSE:PCBL)
- Across B's whole fetch window: 359 raw split events; 6 B trades span one, 3 exit on the jump bar itself, and 0 enter within 10 days after one
- Noise floor (largest move either placebo makes against B, or W against B-slice): CAGR +7.49 pp, max DD +13.51 pp, Sharpe +0.37, Calmar +0.36, trades +11

### trending_value

Engine 2abbc12 (every run's engine/, lib/ and run.py trees match it), provider nse_charting, NSE, every symbol the default's scanner passes. B: 2010-01-01 to 2026-03-19, fetch from 2007-10-24. W: 2013-03-11 to 2026-03-19, fetch from 2011-01-01.

| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| B | form default |  | 14.07% | -52.59% | 0.59 | 0.27 | 178 | 53.37% | 2.20 | 1,405,048 |  |  |  |  |  |  |
| B-slice | B from W's start |  | 15.89% | -52.59% | 0.66 | 0.30 | 142 | 55.63% | 2.24 | 1,322,789 |  |  |  |  |  |  |
| PL7 | placebo: start +7 days | B | 11.26% | -49.09% | 0.46 | 0.23 | 178 | 51.12% | 2.07 | 946,718 | -2.81 | +3.50 | -0.13 | -0.04 | +0 | no |
| PLM | placebo: margin +1% | B | 14.07% | -52.58% | 0.59 | 0.27 | 178 | 53.37% | 2.20 | 1,419,061 | +0.00 | +0.00 | +0.00 | +0.00 | +0 | no |
| W | fetch from 2011, form prefetch | B-slice | 19.45% | -54.48% | 0.86 | 0.36 | 139 | 57.55% | 3.01 | 1,311,644 | +3.55 | -1.90 | +0.20 | +0.05 | -3 |  |
| WMIN | fetch from 2011, trimmed prefetch |  | 13.56% | -44.43% | 0.57 | 0.31 | 161 | 52.80% | 2.55 | 939,118 |  |  |  |  |  |  |
| P | W's start, raw-era warm-up | B-slice | 19.45% | -54.48% | 0.86 | 0.36 | 139 | 57.55% | 3.01 | 1,311,644 | +3.55 | -1.90 | +0.20 | +0.05 | -3 |  |
| L60 | lag 60 | B | 14.07% | -52.59% | 0.59 | 0.27 | 178 | 53.37% | 2.20 | 1,405,048 | +0.00 | +0.00 | +0.00 | +0.00 | +0 | no |
| L120 | lag 120 | B | 10.27% | -44.08% | 0.41 | 0.23 | 184 | 50.00% | 1.73 | 1,277,396 | -3.80 | +8.50 | -0.18 | -0.03 | +6 | cagr, max_drawdown |
| L180 | lag 180 | B | 10.27% | -44.08% | 0.41 | 0.23 | 184 | 50.00% | 1.73 | 1,277,396 | -3.80 | +8.50 | -0.18 | -0.03 | +6 | cagr, max_drawdown |
| X | exits first (not tradeable: close exits fund open entries) | B | 16.27% | -46.81% | 0.70 | 0.35 | 187 | 55.08% | 2.52 | 1,843,716 | +2.20 | +5.78 | +0.11 | +0.08 | +9 |  |
| N | next-open fills | B | 14.21% | -52.03% | 0.60 | 0.27 | 178 | 53.93% | 2.22 | 1,429,799 | +0.14 | +0.55 | +0.01 | +0.01 | +0 | no |
| NX | next-open + exits first | B | 14.21% | -52.03% | 0.60 | 0.27 | 178 | 53.93% | 2.22 | 1,429,799 | +0.14 | +0.55 | +0.01 | +0.01 | +0 | no |
| A | all (lag 120) | W | 16.31% | -49.49% | 0.70 | 0.33 | 143 | 55.24% | 2.06 | 1,357,910 | -3.14 | +4.99 | -0.16 | -0.03 | +4 | max_drawdown |
| A60 | all (lag 60) | W | 19.86% | -54.94% | 0.89 | 0.36 | 138 | 57.97% | 3.07 | 1,336,580 | +0.41 | -0.46 | +0.03 | +0.00 | -1 | no |
| R | repaired provider | B | 15.19% | -56.59% | 0.66 | 0.27 | 180 | 52.22% | 2.51 | 1,468,433 | +1.12 | -4.01 | +0.08 | +0.00 | +2 | max_drawdown |
| R-slice | R from W's start | W | 17.82% | -56.59% | 0.78 | 0.31 | 143 | 54.55% | 2.60 | 1,386,480 | -1.63 | -2.11 | -0.08 | -0.04 | +4 | no |
| S-before | engine without slippage in trades |  | 14.07% | -52.59% | 0.59 | 0.27 | 178 | 53.37% | 2.21 | 969,822 |  |  |  |  |  |  |
| S-after | engine with slippage in trades | S-before | 14.07% | -52.59% | 0.59 | 0.27 | 178 | 53.37% | 2.20 | 1,405,048 | +0.00 | +0.00 | +0.00 | +0.00 | +0 |  |

- G1b, B against the earlier 2abbc12 run: trades equal, equity equal, 0 summary fields differ
- G1a, plain engine replay of B: trades equal, equity equal, 0 summary fields differ
- N orders against B: 296 identical, 666 exits moved one bar to the next open, 0 other, 0 only in B, 0 only in N
- NX orders against B: 296 identical, 666 exits moved one bar to the next open, 0 other, 0 only in B, 0 only in NX
- L60 orders against B: 962 identical, 0 exits moved one bar to the next open, 0 other, 0 only in B, 0 only in L60
- L120 orders against B: 556 identical, 0 exits moved one bar to the next open, 28 other, 378 only in B, 390 only in L120
- L180 orders against B: 556 identical, 0 exits moved one bar to the next open, 28 other, 378 only in B, 390 only in L180
- Slippage identity: holds in 16 of 16 runs
- End-of-run force-closed trades: none. Same-day orders: none.
- B trades spanning a raw split event on or after 2011-01-01: 2 (NSE:DIXON, NSE:LAURUSLABS)
- A trades spanning a raw split event on or after 2011-01-01: 0
- R trades spanning a raw split event on or after 2011-01-01: 3 (NSE:DIXON, NSE:LAURUSLABS, NSE:WELSPUNLIV)
- Across B's whole fetch window: 256 raw split events; 2 B trades span one, 0 exit on the jump bar itself, and 0 enter within 10 days after one
- Noise floor (largest move either placebo makes against B, or W against B-slice): CAGR +3.55 pp, max DD +3.50 pp, Sharpe +0.20, Calmar +0.05, trades +3

### enhanced_breakout

Engine 2abbc12 (every run's engine/, lib/ and run.py trees match it), provider nse_charting, NSE, every symbol the config's scanner passes. Config strategies/enhanced_breakout/config_champion.yaml. B: 2010-01-01 to 2025-01-01, fetch from 2007-10-24. W: 2014-02-17 to 2025-01-01, fetch from 2011-01-01.

| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| B | the champion config |  | 15.44% | -24.92% | 0.79 | 0.62 | 439 | 51.25% | 2.10 | 404,811 |  |  |  |  |  |  |
| B-slice | B from W's start |  | 19.08% | -24.92% | 0.89 | 0.77 | 372 | 52.42% | 2.13 | 378,992 |  |  |  |  |  |  |
| END | B to the catalog end date | B | 13.21% | -24.92% | 0.65 | 0.53 | 490 | 50.20% | 1.62 | 544,240 | -2.23 | +0.00 | -0.14 | -0.09 | +51 |  |
| PL7 | placebo: start +7 days | B | 17.85% | -26.62% | 0.92 | 0.67 | 425 | 54.12% | 2.44 | 480,948 | +2.40 | -1.70 | +0.14 | +0.05 | -14 | no |
| PLM | placebo: margin +1% | B | 16.74% | -25.57% | 0.86 | 0.65 | 437 | 52.86% | 2.17 | 467,042 | +1.29 | -0.65 | +0.07 | +0.03 | -2 | no |
| W | fetch from 2011, prefetch 1,143 days (its warm-up) | B-slice | 14.04% | -38.62% | 0.60 | 0.36 | 382 | 49.21% | 1.64 | 246,752 | -5.04 | -13.71 | -0.29 | -0.40 | +10 |  |
| P | W's start, raw-era warm-up | B-slice | 14.04% | -38.62% | 0.60 | 0.36 | 382 | 49.21% | 1.64 | 246,752 | -5.04 | -13.71 | -0.29 | -0.40 | +10 |  |
| X | exits first (not tradeable: close exits fund open entries) | B | 17.34% | -26.90% | 0.85 | 0.64 | 461 | 51.41% | 2.14 | 512,372 | +1.90 | -1.98 | +0.06 | +0.02 | +22 |  |
| N | next-open fills | B | 14.28% | -31.01% | 0.70 | 0.46 | 441 | 50.34% | 1.92 | 375,861 | -1.16 | -6.09 | -0.09 | -0.16 | +2 | no |
| NX | next-open + exits first | B | 16.21% | -24.64% | 0.83 | 0.66 | 446 | 51.35% | 2.21 | 442,985 | +0.77 | +0.28 | +0.04 | +0.04 | +7 | no |
| A | all (lag 120) | W | 15.10% | -39.68% | 0.66 | 0.38 | 387 | 49.87% | 1.79 | 255,785 | +1.05 | -1.06 | +0.06 | +0.02 | +5 | no |
| R | repaired provider | B | 17.26% | -25.76% | 0.89 | 0.67 | 439 | 53.99% | 2.43 | 468,723 | +1.82 | -0.85 | +0.10 | +0.05 | +0 | no |
| R-slice | R from W's start | W | 20.66% | -25.76% | 0.98 | 0.80 | 368 | 54.35% | 2.44 | 440,856 | +6.62 | +12.86 | +0.37 | +0.44 | -14 | cagr, sharpe_ratio, calmar_ratio |
| RX | repaired + tradeable exits | R | 15.65% | -29.18% | 0.78 | 0.54 | 452 | 53.32% | 2.03 | 459,425 | -1.61 | -3.41 | -0.11 | -0.13 | +13 | no |

- G1a, plain engine replay of B: trades equal, equity equal, 0 summary fields differ
- N orders against B: 798 identical, 13317 exits moved one bar to the next open (7327 max-hold exits, 5990 stop exits), 0 other, 0 only in B, 0 only in N
- NX orders against B: 798 identical, 13317 exits moved one bar to the next open (7327 max-hold exits, 5990 stop exits), 0 other, 0 only in B, 0 only in NX
- Slippage identity: holds in 13 of 13 runs
- End-of-run force-closed trades: {'A': 9, 'NX': 8, 'RX': 8, 'X': 8}. Same-day orders: {'A': 9, 'B': 11, 'END': 12, 'N': 8, 'NX': 8, 'P': 13, 'PL7': 13, 'PLM': 11, 'R': 11, 'RX': 8, 'W': 13, 'X': 11}.
- B trades spanning a raw split event on or after 2011-01-01: 1 (NSE:COSMOFIRST)
- A trades spanning a raw split event on or after 2011-01-01: 4 (NSE:ASTRAL, NSE:BALKRISIND, NSE:GOLDIAM, NSE:WELSPUNLIV)
- R trades spanning a raw split event on or after 2011-01-01: 2 (NSE:COSMOFIRST, NSE:KARURVYSYA)
- Across B's whole fetch window: 253 raw split events; 1 B trades span one, 1 exit on the jump bar itself, and 0 enter within 10 days after one
- Noise floor (largest move either placebo makes against B, or W against B-slice): CAGR +5.04 pp, max DD +13.71 pp, Sharpe +0.29, Calmar +0.40, trades +14

### eod_technical_atsl

Engine 2abbc12 (every run's engine/, lib/ and run.py trees match it), provider nse_charting, NSE, every symbol the config's scanner passes. Config strategies/eod_technical/config_adaptive_tsl_30_3.yaml. B: 2010-01-01 to 2026-03-19, fetch from 2008-08-19. W: 2012-05-15 to 2026-03-19, fetch from 2011-01-01.

| Arm | What | vs | CAGR | Max DD | Sharpe | Calmar | Trades | Win rate | PF | Costs (Rs) | ΔCAGR pp | ΔMax DD pp | ΔSharpe | ΔCalmar | ΔTrades | Material |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| B | the champion config |  | 18.03% | -27.83% | 0.79 | 0.65 | 1638 | 40.90% | 1.36 | 22,507,989 |  |  |  |  |  |  |
| B-slice | B from W's start |  | 21.77% | -27.83% | 0.95 | 0.78 | 1426 | 41.23% | 1.37 | 22,061,484 |  |  |  |  |  |  |
| PL7 | placebo: start +7 days | B | 18.14% | -27.83% | 0.80 | 0.65 | 1637 | 40.75% | 1.36 | 22,767,017 | +0.11 | -0.00 | +0.01 | +0.00 | -1 | no |
| PLM | placebo: margin +1% | B | 18.13% | -27.83% | 0.80 | 0.65 | 1637 | 40.93% | 1.36 | 23,021,843 | +0.10 | -0.00 | +0.01 | +0.00 | -1 | no |
| W | fetch from 2011, config prefetch | B-slice | 22.31% | -28.22% | 0.96 | 0.79 | 1468 | 41.55% | 1.37 | 24,809,674 | +0.54 | -0.39 | +0.01 | +0.01 | +42 |  |
| P | W's start, raw-era warm-up | B-slice | 22.31% | -28.22% | 0.96 | 0.79 | 1468 | 41.55% | 1.37 | 24,809,674 | +0.54 | -0.39 | +0.01 | +0.01 | +42 |  |
| X | exits first | B | 20.32% | -27.36% | 0.90 | 0.74 | 1647 | 41.65% | 1.42 | 27,199,529 | +2.30 | +0.47 | +0.10 | +0.10 | +9 | cagr, sharpe_ratio |
| A | all (lag 120) | W | 23.37% | -27.51% | 1.01 | 0.85 | 1472 | 41.98% | 1.41 | 25,338,926 | +1.06 | +0.71 | +0.05 | +0.06 | +4 | cagr |
| R | repaired provider | B | 16.05% | -28.22% | 0.79 | 0.57 | 1673 | 41.06% | 1.34 | 18,039,054 | -1.98 | -0.39 | -0.00 | -0.08 | +35 | cagr |
| R-slice | R from W's start | W | 18.94% | -28.22% | 0.94 | 0.67 | 1452 | 41.32% | 1.35 | 17,562,312 | -3.38 | -0.00 | -0.02 | -0.12 | -16 | cagr, calmar_ratio |
| RX | repaired + tradeable exits | R | 17.55% | -27.52% | 0.87 | 0.64 | 1690 | 41.83% | 1.39 | 19,900,594 | +1.50 | +0.71 | +0.08 | +0.07 | +17 | cagr |

- G1a, plain engine replay of B: trades equal, equity equal, 0 summary fields differ
- B orders against eod_technical's B: 165613 identical, exits 30200 earlier, 0 later, 3 the same day at another price, 0 only in eod_technical's B, 0 only in B
- Slippage identity: holds in 10 of 10 runs
- End-of-run force-closed trades: none. Same-day orders: {'R': 1, 'RX': 1}.
- B trades spanning a raw split event on or after 2011-01-01: 2 (NSE:BALKRISIND, NSE:DWARKESH)
- A trades spanning a raw split event on or after 2011-01-01: 2 (NSE:BALKRISIND, NSE:DWARKESH)
- R trades spanning a raw split event on or after 2011-01-01: 2 (NSE:BALKRISIND, NSE:DWARKESH)
- Across B's whole fetch window: 224 raw split events; 3 B trades span one, 2 exit on the jump bar itself, and 0 enter within 10 days after one
- Noise floor (largest move either placebo makes against B, or W against B-slice): CAGR +0.54 pp, max DD +0.39 pp, Sharpe +0.01, Calmar +0.01, trades +42

