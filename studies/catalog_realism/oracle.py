"""Compare two runs' orders: which are identical, which moved one bar to the next open, which differ.

An order is matched on everything but its exit. "moved" means the first run exits at a bar's close and
the second exits at the next bar of the same instrument, at that bar's open: what a next-open fill of a
close-triggered exit does and nothing else. Anything else is "other"; unmatched orders are counted on
their side. Over every matched order, moved ones included, "earlier" and "later" count exits that moved to
another day and "ties" exits on the same day at another price. The bars are the frame the generator saw.
"""
import polars as pl

KEY = ["instrument", "entry_epoch", "entry_price", "scanner_config_ids", "entry_config_ids", "exit_config_ids"]
TOL = 1e-9


def _next_bars(bars):
    return (bars.select(["instrument", "date_epoch", "open", "close"]).sort(["instrument", "date_epoch"])
            .with_columns(pl.col("date_epoch").shift(-1).over("instrument").alias("next_epoch"),
                          pl.col("open").shift(-1).over("instrument").alias("next_open")))


def compare(base, new, bars, examples=5):
    nb = _next_bars(bars)
    joined = base.select(KEY + ["exit_epoch", "exit_price"]).join(
        new.select(KEY + ["exit_epoch", "exit_price"]), on=KEY, how="full", suffix="_new", coalesce=True)
    only_base = joined.filter(pl.col("exit_epoch_new").is_null()).height
    only_new = joined.filter(pl.col("exit_epoch").is_null()).height
    both = (joined.filter(pl.col("exit_epoch").is_not_null() & pl.col("exit_epoch_new").is_not_null())
            .join(nb, left_on=["instrument", "exit_epoch"], right_on=["instrument", "date_epoch"], how="left"))
    same = (pl.col("exit_epoch") == pl.col("exit_epoch_new")) & ((pl.col("exit_price") - pl.col("exit_price_new")).abs() <= TOL)
    moved = (~same & ((pl.col("exit_price") - pl.col("close")).abs() <= TOL)
             & (pl.col("exit_epoch_new") == pl.col("next_epoch"))
             & ((pl.col("exit_price_new") - pl.col("next_open")).abs() <= TOL))
    both = both.with_columns(same.alias("same"), moved.fill_null(False).alias("moved"))
    other = both.filter(~pl.col("same") & ~pl.col("moved"))
    shift = pl.col("exit_epoch_new") - pl.col("exit_epoch")
    return {"identical": both.filter(pl.col("same")).height, "moved": both.filter(pl.col("moved")).height,
            "other": other.height, "only_base": only_base, "only_new": only_new,
            "earlier": both.filter(shift < 0).height, "later": both.filter(shift > 0).height,
            "ties": both.filter((shift == 0) & ~pl.col("same")).height,
            "examples": other.head(examples).select(["instrument", "entry_epoch", "exit_epoch", "exit_price",
                                                     "exit_epoch_new", "exit_price_new"]).to_dicts()}
