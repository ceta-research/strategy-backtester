"""HOLP/LOHP Reversal signal generator.

Entry (LOHP - long only): Stock makes new N-period low, then a subsequent
       bar closes above the high of that low bar (reversal confirmation).
Exit: Initial stop at low bar's low, then 2-bar trailing stop after day 3.

Based on John Carter "Mastering the Trade" Chapter 15.
"""

import time

import polars as pl

from engine.config_loader import get_entry_config_iterator, get_exit_config_iterator
from engine.signals.base import (
    register_strategy, add_next_day_values, run_scanner,
    exit_fill_param, exit_bars, fill_exit_bar, finalize_orders,
)


class HolpLohpSignalGenerator:
    """HOLP/LOHP reversal strategy (long only via LOHP)."""

    def generate_orders(self, context: dict, df_tick_data: pl.DataFrame) -> pl.DataFrame:
        print("\n--- HOLP/LOHP Signal Generation ---")
        t0 = time.time()

        # Phase 1: Scanner (liquidity filter)
        _, df = run_scanner(context, df_tick_data)
        start_epoch = context.get("start_epoch", context["static_config"]["start_epoch"])

        # Phase 2: Compute indicators on full data
        df_ind = df_tick_data.clone()
        df_ind = add_next_day_values(df_ind, keep_last=True)

        # Phase 3: Generate orders
        t1 = time.time()
        all_order_rows = []

        for entry_config in get_entry_config_iterator(context):
            lookback_period = entry_config["lookback_period"]

            df_signals = df_ind.clone().sort(["instrument", "date_epoch"])

            # Rolling min low over lookback period
            df_signals = df_signals.with_columns(
                pl.col("low")
                .rolling_min(window_size=lookback_period, min_samples=lookback_period)
                .over("instrument")
                .alias("rolling_min_low")
            )

            # Identify "low bar": the bar where low == rolling_min_low (new N-period low)
            df_signals = df_signals.with_columns(
                (pl.col("low") == pl.col("rolling_min_low")).alias("is_low_bar")
            )

            # For LOHP: we need the high and low of the most recent low bar
            # We'll track this per instrument in the forward walk
            # For entry detection: find bars where close > high of the most recent low bar

            # Trim to simulation range and merge scanner signals
            df_signals = df_signals.filter(pl.col("date_epoch") >= start_epoch)
            df_signals = df_signals.with_columns(
                (pl.col("instrument").cast(pl.Utf8) + pl.lit(":") + pl.col("date_epoch").cast(pl.Utf8)).alias("uid")
            )

            scanner_ids_df = df.select(["uid", "scanner_config_ids"]).unique(subset=["uid"])
            df_signals = df_signals.join(scanner_ids_df, on="uid", how="left")

            # Build per-instrument data for forward walk entry detection + exit
            inst_data = {}
            for inst_tuple, group in df_signals.group_by("instrument", maintain_order=True):
                inst_name = inst_tuple[0]
                g = group.sort("date_epoch")
                inst_data[inst_name] = {
                    **exit_bars(g),
                    "highs": g["high"].to_list(),
                    "lows": g["low"].to_list(),
                    "is_low_bar": g["is_low_bar"].to_list(),
                    "scanner_ids": g["scanner_config_ids"].to_list(),
                    "next_epochs": g["next_epoch"].to_list(),
                    "next_opens": g["next_open"].to_list(),
                    "next_volumes": g["next_volume"].to_list(),
                }

            for exit_config in get_exit_config_iterator(context):
                trailing_start_day = exit_config["trailing_start_day"]
                max_hold_days = exit_config["max_hold_days"]

                for inst_name, id_ in inst_data.items():
                    n = len(id_["epochs"])
                    last_low_bar_high = None
                    last_low_bar_low = None

                    i = 0
                    while i < n:
                        # Track most recent low bar
                        if id_["is_low_bar"][i]:
                            last_low_bar_high = id_["highs"][i]
                            last_low_bar_low = id_["lows"][i]

                        # Check LOHP entry: close > high of last low bar
                        if (last_low_bar_high is not None
                                and id_["closes"][i] is not None
                                and id_["closes"][i] > last_low_bar_high
                                and id_["scanner_ids"][i] is not None
                                and id_["next_epochs"][i] is not None
                                and id_["next_opens"][i] is not None):

                            entry_epoch = id_["next_epochs"][i]
                            entry_price = id_["next_opens"][i]
                            stop_price = last_low_bar_low

                            if entry_price is None or stop_price is None:
                                i += 1
                                continue

                            for j in range(i + 1, n):
                                c = id_["closes"][j]
                                if c is None:
                                    continue

                                hold_days = (id_["epochs"][j] - entry_epoch) / 86400

                                if hold_days >= trailing_start_day and j >= 2:
                                    low_1 = id_["lows"][j - 1]
                                    low_2 = id_["lows"][j - 2]
                                    if low_1 is not None and low_2 is not None:
                                        stop_price = max(stop_price, min(low_1, low_2))

                                if c <= stop_price or hold_days >= max_hold_days:
                                    break

                            exit_epoch, exit_price, exit_at_close = fill_exit_bar(id_, exit_config, j)
                            if exit_epoch is not None and exit_price is not None:
                                all_order_rows.append({
                                    "instrument": inst_name,
                                    "entry_epoch": entry_epoch,
                                    "exit_epoch": exit_epoch,
                                    "entry_price": entry_price,
                                    "exit_price": exit_price,
                                    "exit_at_close": exit_at_close,
                                    "entry_volume": id_["next_volumes"][i] or 0,
                                    "exit_volume": 0,
                                    "scanner_config_ids": id_["scanner_ids"][i],
                                    "entry_config_ids": str(entry_config["id"]),
                                    "exit_config_ids": str(exit_config["id"]),
                                })

                            # Skip forward past this trade and reset low bar refs
                            last_low_bar_high = None
                            last_low_bar_low = None
                            i = j + 1
                            continue

                        i += 1

        entry_elapsed = round(time.time() - t1, 2)
        return finalize_orders(all_order_rows, entry_elapsed)

    @staticmethod
    def build_entry_config(entry_cfg: dict) -> dict:
        return {
            "lookback_period": entry_cfg.get("lookback_period", [20]),
        }

    @staticmethod
    def build_exit_config(exit_cfg: dict) -> dict:
        return {
            **exit_fill_param(exit_cfg),
            "trailing_start_day": exit_cfg.get("trailing_start_day", [3]),
            "max_hold_days": exit_cfg.get("max_hold_days", [20]),
        }

register_strategy("holp_lohp", HolpLohpSignalGenerator)
