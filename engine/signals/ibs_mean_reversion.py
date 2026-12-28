"""IBS (Internal Bar Strength) mean reversion signal generator.

Entry: IBS < entry_threshold AND close > SMA(trend_period)
Exit: IBS > exit_threshold OR held > max_hold_days

IBS = (close - low) / (high - low)
Range: 0 (closed at low) to 1 (closed at high).
Low IBS = selling pressure exhaustion, mean reversion buy signal.

Literature: 13-40% CAGR on indices/ETFs, 74% win rate, 15-22% max DD.
"""

import time

import polars as pl

from engine.config_loader import get_entry_config_iterator, get_exit_config_iterator
from engine.signals.base import (
    register_strategy, add_next_day_values, run_scanner,
    exit_fill_param, exit_bars, fill_exit_bar, finalize_orders,
)


class IbsReversionSignalGenerator:
    """IBS mean reversion strategy."""

    def generate_orders(self, context: dict, df_tick_data: pl.DataFrame) -> pl.DataFrame:
        print("\n--- IBS Mean Reversion Signal Generation ---")
        start_epoch = context.get("start_epoch", context["static_config"]["start_epoch"])

        # Phase 1: Scanner (liquidity filter)
        _, df_trimmed = run_scanner(context, df_tick_data)

        # Phase 2: Compute indicators on full data
        df_ind = df_tick_data.clone()
        df_ind = add_next_day_values(df_ind, keep_last=True)

        # IBS = (close - low) / (high - low)
        df_ind = df_ind.with_columns(
            pl.when((pl.col("high") - pl.col("low")).abs() < 1e-10)
            .then(0.5)
            .otherwise((pl.col("close") - pl.col("low")) / (pl.col("high") - pl.col("low")))
            .alias("ibs")
        )

        # Phase 3: Generate orders for each entry x exit config
        t1 = time.time()
        all_order_rows = []

        for entry_config in get_entry_config_iterator(context):
            ibs_entry_threshold = entry_config["ibs_entry_threshold"]
            sma_trend_period = entry_config["sma_trend_period"]

            # Compute trend SMA
            df_signals = df_ind.sort(["instrument", "date_epoch"]).with_columns(
                pl.col("close")
                .rolling_mean(window_size=sma_trend_period, min_samples=sma_trend_period)
                .over("instrument")
                .alias("sma_trend")
            )

            # Trim to simulation range and merge scanner signals
            df_signals = df_signals.filter(pl.col("date_epoch") >= start_epoch)
            df_signals = df_signals.with_columns(
                (pl.col("instrument").cast(pl.Utf8) + pl.lit(":") + pl.col("date_epoch").cast(pl.Utf8)).alias("uid")
            )
            scanner_ids_df = df_trimmed.select(["uid", "scanner_config_ids"]).unique(subset=["uid"])
            df_signals = df_signals.join(scanner_ids_df, on="uid", how="left")

            # Entry: IBS < threshold AND close > SMA AND scanner passed
            df_entries = df_signals.filter(
                (pl.col("ibs") < ibs_entry_threshold)
                & (pl.col("close") > pl.col("sma_trend"))
                & (pl.col("scanner_config_ids").is_not_null())
                & (pl.col("next_epoch").is_not_null())
            )

            if df_entries.is_empty():
                continue

            for exit_config in get_exit_config_iterator(context):
                ibs_exit_threshold = exit_config["ibs_exit_threshold"]
                max_hold_days = exit_config["max_hold_days"]

                # Build per-instrument exit lookup
                exit_data = {}
                for inst_tuple, group in df_signals.group_by("instrument", maintain_order=True):
                    inst_name = inst_tuple[0]
                    g = group.sort("date_epoch")
                    exit_data[inst_name] = {
                        **exit_bars(g),
                        "ibs_vals": g["ibs"].to_list(),
                        "volumes": g["volume"].to_list(),
                    }

                entry_rows = df_entries.select([
                    "instrument", "date_epoch", "next_epoch", "next_open", "next_volume",
                    "scanner_config_ids",
                ]).to_dicts()

                for entry in entry_rows:
                    inst = entry["instrument"]
                    if inst not in exit_data or entry["next_open"] is None:
                        continue

                    ed = exit_data[inst]
                    entry_epoch = entry["next_epoch"]

                    try:
                        start_idx = ed["epochs"].index(entry_epoch)
                    except ValueError:
                        continue

                    for j in range(start_idx, len(ed["epochs"])):
                        if ed["closes"][j] is None or ed["ibs_vals"][j] is None:
                            continue

                        hold_days = (ed["epochs"][j] - entry_epoch) / 86400

                        # Exit: IBS > threshold (mean reversion complete) OR max hold
                        if ed["ibs_vals"][j] > ibs_exit_threshold or hold_days >= max_hold_days:
                            break

                    exit_epoch, exit_price, exit_at_close = fill_exit_bar(ed, exit_config, j)
                    if exit_epoch is None or exit_price is None:
                        continue

                    all_order_rows.append({
                        "instrument": inst,
                        "entry_epoch": entry_epoch,
                        "exit_epoch": exit_epoch,
                        "entry_price": entry["next_open"],
                        "exit_price": exit_price,
                        "exit_at_close": exit_at_close,
                        "entry_volume": entry["next_volume"],
                        "exit_volume": 0 if exit_at_close else ed["volumes"][j + 1],
                        "scanner_config_ids": entry["scanner_config_ids"],
                        "entry_config_ids": str(entry_config["id"]),
                        "exit_config_ids": str(exit_config["id"]),
                    })

        entry_elapsed = round(time.time() - t1, 2)
        return finalize_orders(all_order_rows, entry_elapsed)

    @staticmethod
    def build_entry_config(entry_cfg: dict) -> dict:
        return {
            "ibs_entry_threshold": entry_cfg.get("ibs_entry_threshold", [0.2]),
            "sma_trend_period": entry_cfg.get("sma_trend_period", [200]),
        }

    @staticmethod
    def build_exit_config(exit_cfg: dict) -> dict:
        return {
            **exit_fill_param(exit_cfg),
            "ibs_exit_threshold": exit_cfg.get("ibs_exit_threshold", [0.8]),
            "max_hold_days": exit_cfg.get("max_hold_days", [10]),
        }

register_strategy("ibs_mean_reversion", IbsReversionSignalGenerator)
