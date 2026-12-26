"""Repairs for nse.nse_charting_day.

Pure functions over the full charting frame (columns symbol, date_epoch, open, high, low,
close, average_price, volume) and the splits SPLITS_SQL lists (symbol, ex_epoch, ex_date, num,
den): fmp.splits_calendar's rows for the stock on NSE, on Bombay's exchange and under an old
ticker. For early windows, NseChartingRepairedProvider also passes raw exchange prints (symbol,
date_epoch, close, volume) to `repair()`.

  0. scale_breaks uses bhavcopy prints to put prices before 3 Jan 2000 on the later scale; volume has no break.
  1. detect_raw_events / back_adjust repair splits the feed left raw or adjusted twice.
     If no jump matches within five days of the ex-date, raw splits of 2:1 or larger
     get a wider match, up to seven days early with log error under 0.25, if the fall came in one
     session and the next bars stay down.
  2. drop_interleaved: a second thin price series interleaved into a symbol's history
     (TATASTEEL 2018-20 partly-paid shares at Rs 7 vs the stock at Rs 55), listing stubs on
     another scale (IDEAFORGE x551), and two quarantined stretches.
  3. split_stitches: an older company's history keyed to a recycled ticker (AWL, INDIGO,
     RATEGAIN ...) is split at any >1-year gap into separate instruments ("AWL~0"), and the splits
     that came after an instrument's last bar are taken back off it.
"""
import math

import polars as pl

from engine.constants import SECONDS_IN_ONE_DAY

PRICE_COLS = ["open", "high", "low", "close", "average_price"]
MATCH_TOL = 0.10          # |ln(bar ratio / split ratio)| must be under this
WINDOW_DAYS = 5           # search +-5 calendar days around the FMP ex-date
WIDE_LEAD_DAYS = 7        # a split of 2:1 or larger is also looked for this far before the ex-date,
WIDE_MATCH_TOL = 0.25     # and at this tolerance: a one-day fall of over 35%, which few crashes make
MIN_EFFECT = 0.05         # ignore raw events whose |ln ratio| is below this
DOUBLE_MIN_EFFECT = 0.2   # double-adjusted (inverse) jumps are only repaired at >=22%

JUMP = 2.0                # a bar >2x away from the last kept close is off-level
PERSIST = 10              # an off-level run this long is a real level change, not a stray series
QUARANTINE = {            # symbol: (from_epoch, to_epoch) dropped outright; interleaved at ~1.6-2.5x
    "BFUTILITIE": (1325376000, 1451606399),   # 2012-01-01 .. 2015-12-31
    "WEWIN": (1483228800, 1546300799),        # 2017-01-01 .. 2018-12-31
}
STITCH_GAP_DAYS = 365
BREAK_EPOCH = 946857600   # 3 Jan 2000 UTC
PRINTS_FROM = BREAK_EPOCH - (STITCH_GAP_DAYS + 1) * SECONDS_IN_ONE_DAY  # the oldest last bar a repair can use
PRINTS_UNTIL = 978307200  # 1 Jan 2001 UTC

PRINTS_SQL = f"""SELECT SYMBOL AS symbol, date_epoch, CLOSE AS close, VOLUME AS volume
                 FROM nse.nse_bhavcopy_historical
                 WHERE SERIES = 'EQ' AND CLOSE > 0
                   AND date_epoch >= {PRINTS_FROM} AND date_epoch < {PRINTS_UNTIL}"""

# A Bombay (.BO) row can be a split's only one, or hold the whole of a split and a bonus where the .NS row holds
# a leg. Its small and inverted ratios matched ordinary days, hence the 3:2 floor. A listing counts for a ticker
# when both are the same share by ISIN: a company's first nine characters, since a face-value split changes the
# rest, or a fund's whole ISIN. That finds old tickers, and leaves out another company with the ticker in Bombay.
# With no NSE profile to compare, the Bombay ticker is taken as the same company.
SPLITS_SQL = """WITH listed AS (
    SELECT symbol AS listing, dateEpoch AS ex_epoch, date AS ex_date, numerator AS num, denominator AS den
    FROM fmp.splits_calendar
    WHERE numerator > 0 AND denominator > 0 AND numerator <> denominator
      AND (symbol LIKE '%.NS' OR (symbol LIKE '%.BO' AND numerator >= 1.5 * denominator))),
shares AS (
    SELECT symbol AS listing, substr(symbol, 1, length(symbol) - 3) AS ticker,
           CASE WHEN isin LIKE 'INE%' THEN substr(isin, 1, 9) ELSE isin END AS share
    FROM fmp.profile
    WHERE (symbol LIKE '%.NS' OR symbol LIKE '%.BO') AND length(isin) = 12),
names AS (
    SELECT listing, substr(listing, 1, length(listing) - 3) AS symbol FROM listed WHERE listing LIKE '%.NS'
    UNION ALL
    SELECT other.listing, nse.ticker FROM shares other JOIN shares nse ON nse.share = other.share
    WHERE nse.listing LIKE '%.NS'
    UNION ALL
    SELECT listing, ticker FROM shares
    WHERE listing LIKE '%.BO' AND ticker NOT IN (SELECT ticker FROM shares WHERE listing LIKE '%.NS'))
SELECT DISTINCT names.symbol, ex_epoch, ex_date, num, den
FROM listed JOIN names ON names.listing = listed.listing"""


def _session_day(epoch: str) -> pl.Expr:
    # Bhavcopy stamps midnight in India and charting stamps midnight UTC.
    return (pl.col(epoch).cast(pl.Int64) + 19800) // SECONDS_IN_ONE_DAY


def _has_price() -> pl.Expr:
    # Polars orders NaN above zero.
    return pl.col("close").is_finite() & (pl.col("close") > 0)


def _next_high() -> pl.Expr:
    """The highest close after a bar, over the longest run drop_interleaved calls stray. Null on a last bar."""
    return pl.col("close").reverse().rolling_max(PERSIST - 1, min_samples=1).reverse().shift(-1).over("symbol")


def _after_gap() -> pl.Expr:
    """True on a bar over STITCH_GAP_DAYS after its symbol's last one, null on a symbol's first bar."""
    epoch = pl.col("date_epoch").cast(pl.Int64)
    return (epoch - epoch.shift(1).over("symbol")) > STITCH_GAP_DAYS * SECONDS_IN_ONE_DAY


def covers_break(prints: pl.DataFrame) -> bool:
    """Whether the prints hold sessions on both sides of the break, without which no symbol has a factor."""
    day, first = prints.select(_session_day("date_epoch"))["date_epoch"], BREAK_EPOCH // SECONDS_IN_ONE_DAY
    return not day.is_empty() and day.min() < first <= day.max()


def _break_anchors(df: pl.DataFrame) -> pl.DataFrame:
    """Nearest priced bars on either side of the break, within one instrument, and where that instrument starts."""
    gap = STITCH_GAP_DAYS * SECONDS_IN_ONE_DAY
    before = pl.col("date_epoch") < BREAK_EPOCH
    starts = (df.select("symbol", "date_epoch").filter(before).sort(["symbol", "date_epoch"])
                .filter(_after_gap().fill_null(True))
                .group_by("symbol", maintain_order=True).agg(pl.col("date_epoch").last().alias("from_epoch")))
    return (df.select("symbol", "date_epoch", "close", "volume")
              .filter(pl.col("date_epoch").is_between(BREAK_EPOCH - gap, BREAK_EPOCH + gap) & _has_price())
              .sort(["symbol", "date_epoch", "close", "volume"])
              .group_by("symbol", maintain_order=True)
              .agg(pl.col("date_epoch", "close", "volume").filter(before).last(),
                   pl.col("date_epoch").filter(~before).first().alias("jump_epoch"))
              .filter(pl.col("jump_epoch") - pl.col("date_epoch") <= gap)
              .join(starts, on="symbol")
              .with_columns(_session_day("date_epoch").alias("day"), pl.col("volume").cast(pl.Float64)))


def scale_breaks(df: pl.DataFrame, prints: pl.DataFrame) -> pl.DataFrame:
    """Identify the traded name by the last raw bar, then measure the scale on the first adjusted day."""
    prices = (prints.filter(_has_price())
                    .select(pl.col("symbol").alias("name"), _session_day("date_epoch").alias("day"),
                            pl.col("close").alias("raw_close"), pl.col("volume").cast(pl.Float64))
                    .unique()
                    .filter(pl.len().over("name", "day") == 1))  # two different prints for a day say nothing
    names = (_break_anchors(df).join(prices, on=["day", "volume"])
             .filter((pl.col("close") - pl.col("raw_close")).abs() < 0.006)
             .filter((pl.col("name") == pl.col("symbol")) | (pl.col("name").n_unique().over("symbol") == 1))
             .select("symbol", "name", "from_epoch", "jump_epoch"))
    after = (df.select("symbol", "date_epoch", "close")
               .filter(pl.col("date_epoch").is_between(BREAK_EPOCH, PRINTS_UNTIL) & _has_price())
               .with_columns(_session_day("date_epoch").alias("day")))
    ratio = pl.col("close") / pl.col("raw_close")
    # A stray first bar shows as a ratio the next sessions don't share.
    return (names.join(after, on="symbol").join(prices, on=["name", "day"])
                 .sort(["symbol", "date_epoch"])
                 .group_by("symbol", maintain_order=True).head(PERSIST)
                 .group_by(["symbol", "from_epoch", "jump_epoch"], maintain_order=True)
                 .agg(pl.col("date_epoch").first(), ratio.first().alias("raw_ratio"),
                      (ratio.max() / ratio.min()).alias("spread"))
                 .filter((pl.col("date_epoch") == pl.col("jump_epoch")) & (pl.col("spread") < 1.01)
                         & (pl.col("raw_ratio").log().abs() > 0.005))
                 .select("symbol", "from_epoch", "jump_epoch", "raw_ratio"))


def detect_raw_events(df: pl.DataFrame, splits: pl.DataFrame) -> pl.DataFrame:
    """Split events whose jump is visible in df, with the bar it lands on and its kind."""
    # Sub-5% factors (FMP files rights issues as 1017:1000 splits) are skipped: too small to
    # move a stop, and an ordinary down day near the ex-date matches them by chance.
    raw = (splits.with_columns((pl.col("den") / pl.col("num")).alias("raw_ratio"), pl.lit("raw").alias("kind"))
                 .filter(pl.col("raw_ratio").log().abs() >= MIN_EFFECT))
    dbl = (splits.with_columns((pl.col("num") / pl.col("den")).alias("raw_ratio"), pl.lit("double").alias("kind"))
                 .filter(pl.col("raw_ratio").log().abs() >= DOUBLE_MIN_EFFECT))
    ev = pl.concat([raw, dbl])
    bars = (df.select(["symbol", "date_epoch", "close"])
              .join(ev.select("symbol").unique(), on="symbol", how="semi")
              .sort(["symbol", "date_epoch"])
              .with_columns((pl.col("close") / pl.col("close").shift(1).over("symbol")).alias("bar_ratio"),
                            (_next_high() / pl.col("close").shift(1).over("symbol")).alias("next_high"),
                            pl.col("date_epoch").cast(pl.Int64).diff().over("symbol").alias("gap"))
              .drop_nulls("bar_ratio"))
    hits = _match_jumps(ev, bars)
    # The calendar has duplicate rows. Prefer a tight match even when two events claim the same bar.
    return (hits.sort(["symbol", "date_epoch", "priority", "err", "ex_epoch"])
                .group_by(["symbol", "date_epoch"], maintain_order=True).first()
                .select(["symbol", "ex_epoch", "ex_date", "num", "den", "raw_ratio", "kind",
                         pl.col("date_epoch").alias("jump_epoch"), "bar_ratio"]))


def _match_jumps(events: pl.DataFrame, bars: pl.DataFrame) -> pl.DataFrame:
    """Pick each event's best tight match before considering a wider raw split match."""
    offset = pl.col("date_epoch").cast(pl.Int64) - pl.col("ex_epoch").cast(pl.Int64)
    window = WINDOW_DAYS * SECONDS_IN_ONE_DAY
    size = pl.col("raw_ratio").log().abs()
    # Half the split's size keeps an ordinary down day from matching a small bonus.
    tight = (offset >= -window) & (pl.col("err") < pl.min_horizontal(MATCH_TOL, size * 0.5))
    # A stray run goes back to near the old price or above it, and a fall over a halt can be the stock's own.
    stays = (pl.col("next_high") < math.exp(-WIDE_MATCH_TOL)).fill_null(True)
    one_session = pl.col("gap") <= WIDE_LEAD_DAYS * SECONDS_IN_ONE_DAY
    wide = ((pl.col("kind") == "raw") & (size >= math.log(2) - 1e-12) & (pl.col("err") < WIDE_MATCH_TOL)
            & stays & one_session)
    return (events.join(bars, on="symbol")
                  .filter(offset.is_between(-WIDE_LEAD_DAYS * SECONDS_IN_ONE_DAY, window))
                  .with_columns((pl.col("bar_ratio") / pl.col("raw_ratio")).log().abs().alias("err"))
                  .with_columns(pl.when(tight).then(0).when(wide).then(1).alias("priority"))
                  .drop_nulls("priority")
                  .sort(["symbol", "ex_epoch", "priority", "err", "date_epoch", "kind", "num", "den"])
                  .group_by(["symbol", "ex_epoch"], maintain_order=True).first())


def back_adjust(df: pl.DataFrame, events: pl.DataFrame, volume: bool = True) -> pl.DataFrame:
    """Scale every bar before each detected jump by its ratio (volume inversely, unless volume is False), back to its
    from_epoch if events has one. Prices and volume come back as floats whether or not there is an event, so a part
    of a table holds the types the whole would."""
    since = pl.col("from_epoch") if "from_epoch" in events.columns else pl.lit(0)
    f = (df.select(["symbol", "date_epoch"])
           .join(events.select(["symbol", "jump_epoch", "raw_ratio", since.alias("from_epoch")]), on="symbol", how="inner")
           .filter((pl.col("date_epoch") < pl.col("jump_epoch")) & (pl.col("date_epoch") >= pl.col("from_epoch")))
           .sort(["symbol", "date_epoch", "jump_epoch"])  # fixes the order of the product
           .group_by(["symbol", "date_epoch"], maintain_order=True)
           .agg(pl.col("raw_ratio").product().alias("_f")))
    df = df.join(f, on=["symbol", "date_epoch"], how="left").with_columns(pl.col("_f").fill_null(1.0))
    return df.with_columns(
        [(pl.col(c) * pl.col("_f")).alias(c) for c in PRICE_COLS]
        + [(pl.col("volume") / (pl.col("_f") if volume else 1.0)).alias("volume")]).drop("_f")


def drop_interleaved(df: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Drop bars from a second series interleaved into a symbol's history, and listing stubs.

    Walk each symbol that has any >JUMP bar: keep a bar within JUMP of the last kept close; an
    off-level run is dropped unless it lasts PERSIST bars (a real level change). Bars before the
    last >3x jump in a symbol's first 60 are listing stubs (IDEAFORGE x551, AWL x153).
    """
    df = df.sort(["symbol", "date_epoch"])
    q = pl.lit(False)
    for sym, (a, b) in QUARANTINE.items():
        q = q | ((pl.col("symbol") == sym) & pl.col("date_epoch").is_between(a, b))
    quarantined = df.filter(q).select(["symbol", "date_epoch", "close", "volume"])
    df = df.filter(~q)
    r = pl.col("close") / pl.col("close").shift(1).over("symbol")
    hit = df.filter((r > JUMP) | (r < 1 / JUMP))["symbol"].unique(maintain_order=True)
    keep_parts, dropped_parts = [df.filter(~pl.col("symbol").is_in(hit))], []
    for sym in hit:
        s = df.filter(pl.col("symbol") == sym)
        c = s["close"].to_numpy()
        keep = [True] * len(c)
        start = 0
        for k in range(1, min(60, len(c))):
            if not (1 / 3 <= c[k] / c[k - 1] <= 3):
                start = k
        for k in range(start):
            keep[k] = False
        last, i = c[start], start + 1
        while i < len(c):
            if 1 / JUMP <= c[i] / last <= JUMP:
                last = c[i]
                i += 1
                continue
            j = i
            while j < len(c) and not (1 / JUMP <= c[j] / last <= JUMP):
                j += 1
            if j - i >= PERSIST:
                last = c[i]
                i += 1
                continue
            for k in range(i, j):
                keep[k] = False
            i = j
        mask = pl.Series(keep)
        keep_parts.append(s.filter(mask))
        dropped_parts.append(s.filter(~mask).select(["symbol", "date_epoch", "close", "volume"]))
    dropped = pl.concat([quarantined] + dropped_parts)
    return pl.concat(keep_parts).sort(["symbol", "date_epoch"]), dropped


def split_stitches(df: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Split a symbol at any >STITCH_GAP_DAYS data gap into separate instruments.

    Older segments become "<SYM>~<k>"; the newest keeps the symbol. A gap can also be a
    suspension (ROML 2010->2020); a held position then exits at its last pre-gap close, which
    is optimistic, so the returned frame lists every split.
    """
    df = df.sort(["symbol", "date_epoch"]).with_columns(
        _after_gap().fill_null(False).cum_sum().over("symbol").alias("_seg"))
    df = df.with_columns(pl.col("_seg").max().over("symbol").alias("_last"))
    splits = (df.filter(pl.col("_last") > 0).group_by(["symbol", "_seg"], maintain_order=True)
                .agg(pl.col("date_epoch").min().alias("from"), pl.col("date_epoch").max().alias("to"))
                .sort(["symbol", "_seg"]))
    df = df.with_columns(
        pl.when(pl.col("_seg") < pl.col("_last"))
          .then(pl.col("symbol") + "~" + pl.col("_seg").cast(pl.Utf8))
          .otherwise(pl.col("symbol")).alias("symbol")).drop(["_seg", "_last"])
    return df, splits


def _later_splits_undone(events: pl.DataFrame, stitches: pl.DataFrame) -> pl.DataFrame:
    """back_adjust's events for the older instruments: each split after an instrument's last bar, inverted."""
    return (stitches.join(events.select("symbol", "jump_epoch", "raw_ratio"), on="symbol")
                    .filter(pl.col("jump_epoch") > pl.col("to"))
                    .select(pl.col("symbol") + "~" + pl.col("_seg").cast(pl.Utf8), "jump_epoch",
                            pl.col("raw_ratio").pow(-1)))


def repair(df: pl.DataFrame, splits: pl.DataFrame, prints: pl.DataFrame | None = None) -> tuple[pl.DataFrame, dict]:
    """Apply all repairs in order to the full frame and report the rows changed by each step."""
    info = {}
    if prints is not None:
        info["rebased"] = scale_breaks(df, prints)
        # The table's volume is the raw print on both sides of the break.
        df = back_adjust(df, info["rebased"], volume=False)
    info["events"] = detect_raw_events(df, splits)
    df = back_adjust(df, info["events"])
    df, info["dropped"] = drop_interleaved(df)
    df, info["stitches"] = split_stitches(df)
    return back_adjust(df, _later_splits_undone(info["events"], info["stitches"])), info


REPAIR_BATCHES = 16


def repair_window(source: pl.LazyFrame, splits: pl.DataFrame, keep: pl.Expr,
                  batches: int = REPAIR_BATCHES, prints: pl.DataFrame | None = None) -> tuple[pl.DataFrame, dict]:
    """repair() on contiguous batches of symbols read from source, each cut by keep as soon as it is done.

    Every repair works within one symbol, so the frame is repair()'s cut by keep, row for row, and info holds
    repair()'s rows. It holds one batch of the table at a time, never the whole of it."""
    symbols = source.select(pl.col("symbol").unique()).collect()["symbol"].sort()
    if symbols.is_empty():
        out, info = repair(source.collect(), splits, prints)
        return out.filter(keep), info
    size = -(-symbols.len() // batches)
    parts, infos = [], []
    for k in range(0, symbols.len(), size):
        batch = symbols.slice(k, size).to_list()
        part, info = repair(source.filter(pl.col("symbol").is_in(batch)).collect(),
                            splits.filter(pl.col("symbol").is_in(batch)), prints)
        parts.append(part.filter(keep))
        del part
        infos.append(info)
    return pl.concat(parts), {key: pl.concat([i[key] for i in infos]) for key in infos[0]}


def summary(info: dict) -> dict:
    """What repair() changed, as counts: a run's provenance records them."""
    kinds = info["events"]["kind"].to_list()
    counts = {"split_events": {"raw": kinds.count("raw"), "double": kinds.count("double")},
              "dropped_bars": info["dropped"].height, "split_symbols": info["stitches"]["symbol"].n_unique()}
    if "rebased" in info:
        counts["rebased_symbols"] = info["rebased"].height
    return counts


NICE_RATIOS = [1 / 2, 1 / 3, 2 / 3, 1 / 4, 3 / 4, 1 / 5, 2 / 5, 3 / 5, 4 / 5, 1 / 6, 5 / 6, 1 / 7, 1 / 8,
               1 / 10, 10 / 11, 1 / 20, 4 / 7, 5 / 7, 1 / 1.1]


def looks_like_split(ratio: float) -> bool:
    """True if a close/prev-close ratio is a clean split or bonus factor in either direction.
    Used by the live runner to hold an exit when a held name prints a split the calendar
    hasn't listed yet (an unadjusted -50% bar is not a stop trigger)."""
    if not ratio or ratio <= 0:
        return False
    lr = abs(math.log(ratio))
    return lr > 0.08 and any(abs(lr - abs(math.log(n))) < 0.03 for n in NICE_RATIOS)
