# US Low P/E

`rule.json` registers `us_low_pe`. It uses the screen from `../config_us.yaml`
on the first trading day of each quarter. The close must exceed $5. Average
daily traded value over 50 sessions must exceed $10 million.

The screen uses the latest fiscal year (FY) that ended at least 120 days ago.
P/E must be above 0 and below 15. ROE must exceed 10%. Debt to equity must be
at least 0 and below 1. Market cap must exceed $1 billion.

The rule buys up to 30 stocks with the lowest P/E. It stays in cash if fewer
than 10 qualify. Each order is capped at $33,000. Entries fill at the next
session's open. Positions exit at the next rebalance's close.

## Pinning the rule

Downstream users pin `{id, revision, commit}`. The Git commit holds the record,
config, replay fixture and engine together. Every config change needs a new
revision in `rule.json`. Include the date, a note and the SHA-256 of the config
file bytes. `tests/test_us_rule.py` checks the hash against the last revision.

## Redrawing the universe

The draw selects actively trading NASDAQ, NYSE and AMEX stocks in `fmp.profile`
with a market cap of at least $1 billion. It excludes ETFs and funds.
`fmp.profile` has no type column and gives a preferred or a note its issuer's
market cap, so `is_stock` in the script also drops preferreds, notes, warrants,
units and rights four ways: a dash suffix (`-P`, `-PA` to `-PZ`, `-WT`, `-WS`,
`-U`, `-R`, `-RI`), NASDAQ's fifth letter (`G`, `H`, `I`, `L`, `M` to `P`, `R`,
`T`, `U`, `W`, `Z`, keeping `GOOGL`), a name that reads as a coupon, note,
debenture, warrant or preferred stock, and `NOT_STOCK_SYMBOLS`, a hand list of
baby bonds and units under plain symbols such as AMG's `MGRB`. Share classes
such as `BRK-B` and `LBTYK` stay. The script prints every kept symbol whose
issuer has another US symbol of any market cap: check those by hand on each
redraw. A note can carry an issuer-only name and a cap above its issuer's, as
Redwood Trust's `RWTQ` does beside `RWT`, whose cap is under the floor.
The list in `config.yaml` was drawn on 2026-12-17 and holds 2,424 symbols.

Run `.venv/bin/python scripts/draw_us_universe.py` from the repo root with
`CR_API_KEY` set. The script replaces the US symbol list in `config.yaml`.
Use the printed count and UTC date for `universe.count` and `universe.as_of`
in `rule.json`. Append a new revision with the printed `config_sha256`.

The pinned list has three limits.

1. The $1 billion floor on today's profile cap is an extra selection rule.
   A stock whose cap fell below $1 billion can pass the lagged FY screen
   and still be left out of the draw.
2. US fundamentals join today's `fmp.profile`. A delisted or reclassified
   stock can drop out of the screen even when its symbol is pinned.
3. A 2018-2026 backtest on a 2026 list has survivorship bias. The list is for
   forward paper and live trading. Only the fixture reproduces to the cent.

## Replay fixture

The replay uses made-up tickers and data on real NYSE sessions from 2023-09-25
through 2024-07-31. It replaces the rule's dates and symbols and keeps the
100-day prefetch. The tests stub the API calls and run the CR provider and
Low P/E generator.

| Screen | Rebalance | Latest FY end included | Entry at open | Exit at close | Orders |
|---|---|---|---|---|---|
| Q1 | 2024-01-02 | 2023-09-04 | 2024-01-03 | 2024-04-01 | 12 |
| Q2 | 2024-04-01 | 2023-12-03 | 2024-04-02 | 2024-07-01 | 14 |

Unless shown below, the FY ends on 2022-12-31. P/E is 10, ROE is 0.2,
D/E is 0.5 and market cap is $5 billion. An empty field means null.
Closes rise linearly from starting prices of $20 to $60. Each open is the
previous close times 1.004. Daily volume is 2 million shares.

| Symbol | Fundamentals or prices | Q1 | Q2 |
|---|---|---|---|
| T01..T11 | P/E 4..14 | in | in |
| T01 | Also FY ending 2023-12-31 with P/E 50 | in | in |
| T12 | P/E 15 | out | out |
| T13 | ROE 0.10 | out | out |
| T14 | D/E 1.0 | out | out |
| T15 | Market cap $1 billion | out | out |
| T16 | Closes between $3.50 and $4.50, volume 10 million | out | out |
| T17 | Volume 1,000 | out | out |
| T18 | P/E -5 | out | out |
| T19 | FY 2022-09-30 P/E 30, FY 2023-09-30 P/E 3 | out | in |
| T20 | No fundamentals | out | out |
| T21 | All prices $5.00 every day, volume 10 million | out | out |
| T22 | All prices $25.00 every day, volume 400,000, traded value exactly $10 million | out | out |
| T23 | Close near $30, volume 1,000 except 10 million on 2024-01-02 and 2024-04-01 | out | out |
| T24 | Only FY ending 2023-12-03, P/E 2 | out | in |
| T25 | Only FY ending 2023-12-04, P/E 2 | out | out |
| T26 | P/E 0 | out | out |
| T27 | D/E 0, P/E 9.5 | in | in |
| T28 | D/E -0.5 | out | out |
| T29 | D/E empty (null) | out | out |
