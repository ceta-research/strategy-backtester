"""Order generation: entry/exit signal computation.

Ported from ATO_Simulator/simulator/steps/order_generation_step/process_step.py.
Pseudo-future-epoch logic removed (not needed for in-memory pipeline).
"""

import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from multiprocessing import cpu_count, get_context

import polars as pl

from engine.config_loader import get_entry_config_iterator, get_exit_config_iterator
from engine.exits import (
    ExitTracker, anomalous_drop, end_of_data, trailing_stop, below_min_hold,
)
from engine.signals.base import EXIT_ORDERS_SCHEMA, OrderBuffer, add_next_day_values, epoch_index, last_valid_close
from engine.utils import numeric_column
from lib.provenance import warn


_ORDER_SCHEMA = {**EXIT_ORDERS_SCHEMA, "entry_epoch": pl.Int64, "exit_epoch": pl.Int64}
_SORT = ["instrument", "entry_epoch", "exit_epoch", "exit_at_close"]


class OrderGenerationUtil:

    def __init__(self, df_tick_data: pl.DataFrame, audit_mode: bool = False,
                 audit_collector: dict = None):
        self.df_tick_data = df_tick_data
        self._signals = []
        self.order_config_mapping = {}
        # Audit hooks (Phase 2c, 2026-04-28). When audit_mode is False the
        # collector is never touched and the code path is byte-identical to
        # the pre-hook version.
        self.audit_mode = bool(audit_mode)
        self.audit_collector = audit_collector if self.audit_mode else None
        # (instrument, entry_epoch, entry_config_id) -> at_entry_context dict.
        # Populated in update_config_order_map when audit_mode; consumed in
        # the post-pool join to build trade_log_audits.
        self._audit_at_entry: dict = {}

    @staticmethod
    def add_direction_score(df_tick_data: pl.DataFrame, direction_score_config: dict) -> pl.DataFrame:
        df_tick_data = df_tick_data.sort(["instrument", "date_epoch"])
        df_tick_data = df_tick_data.with_columns(
            pl.col("close")
            .rolling_mean(window_size=direction_score_config["n_day_ma"], min_samples=1)
            .over("instrument")
            .alias("direction_score_n_day_ma")
        )

        df_tick_data = df_tick_data.with_columns(
            pl.when(pl.col("close") > pl.col("direction_score_n_day_ma"))
            .then(1.0)
            .otherwise(0.0)
            .alias("direction_score")
        )

        df_direction = df_tick_data.group_by("date_epoch", maintain_order=True).agg(
            pl.col("direction_score").mean()
        )

        df_tick_data = df_tick_data.drop(["direction_score", "direction_score_n_day_ma"])
        df_tick_data = df_tick_data.join(df_direction, on="date_epoch", how="left")
        df_tick_data = df_tick_data.sort(["instrument", "date_epoch"])
        return df_tick_data

    def add_entry_signal_inplace(self, df_tick_data: pl.DataFrame, entry_config: dict) -> pl.DataFrame:
        df_tick_data = df_tick_data.with_columns(pl.col("instrument").cast(pl.Utf8))
        df_tick_data = self.add_direction_score(df_tick_data, entry_config["direction_score"])
        df_tick_data = df_tick_data.sort(["instrument", "date_epoch"]).with_columns([
            pl.col("close")
            .rolling_mean(window_size=entry_config["n_day_ma"], min_samples=1)
            .over("instrument")
            .alias("n_day_ma"),
            pl.col("close")
            .rolling_max(window_size=entry_config["n_day_high"], min_samples=1)
            .over("instrument")
            .alias("n_day_high"),
        ])

        ds_thr = entry_config["direction_score"]["score"]
        # Phase 4 (2026-04-28): optional flag to drop the `close > n_day_ma`
        # clause. Default False preserves byte-identical behavior. When True
        # the clause is replaced with pl.lit(True) — both in can_enter_expr
        # and in the audit clause-mirror columns. The MA column itself is
        # still computed because the direction-score path may use a related
        # rolling mean independently.
        disable_close_gt_ma = bool(entry_config.get("disable_close_gt_ma", False))
        ma_clause_expr = (
            pl.lit(True) if disable_close_gt_ma
            else (pl.col("close") > pl.col("n_day_ma"))
        )
        can_enter_expr = (
            ma_clause_expr
            & (pl.col("close") >= pl.col("n_day_high"))
            & (pl.col("close") > pl.col("open"))
            & (pl.col("scanner_config_ids").is_not_null())
            & (pl.col("direction_score") > ds_thr)
        )
        new_cols = [can_enter_expr.alias("can_enter")]
        # HOOK C: per-clause flag mirror columns. When audit_mode=False the
        # only column added is `can_enter` (identical to pre-hook).
        if self.audit_mode:
            new_cols.extend([
                ma_clause_expr.alias("clause_close_gt_ma"),
                (pl.col("close") >= pl.col("n_day_high")).alias("clause_close_ge_ndhigh"),
                (pl.col("close") > pl.col("open")).alias("clause_close_gt_open"),
                pl.col("scanner_config_ids").is_not_null().alias("clause_scanner_pass"),
                (pl.col("direction_score") > ds_thr).alias("clause_ds_gt_thr"),
            ])
        df_tick_data = df_tick_data.with_columns(new_cols)
        return df_tick_data

    def update_config_order_map(self, df_tick_data: pl.DataFrame, entry_config_id: int):
        # HOOK D: emit per-clause flags + all_clauses_pass over the FULL
        # candidate set (passed and failed) before the can_enter filter.
        # When audit_mode=False this block is skipped entirely.
        if self.audit_mode and self.audit_collector is not None:
            clause_names = [
                "clause_close_gt_ma", "clause_close_ge_ndhigh",
                "clause_close_gt_open", "clause_scanner_pass",
                "clause_ds_gt_thr",
            ]
            df_audit = df_tick_data.with_columns(
                pl.col("can_enter").alias("all_clauses_pass")
            ).select(
                ["instrument", "date_epoch"] + clause_names + ["all_clauses_pass"]
            ).with_columns(
                pl.lit(entry_config_id).alias("entry_config_id")
            )
            self.audit_collector.setdefault("entry_audits", []).append(df_audit)

            # Capture at-entry context (close, n_day_high, direction_score)
            # for can_enter==True rows. Keyed by (instrument, entry_epoch,
            # entry_config_id) — entry_epoch is next_epoch (MOC convention).
            df_at_entry = df_tick_data.filter(pl.col("can_enter")).select([
                "instrument", "next_epoch", "close", "n_day_high",
                "direction_score",
            ])
            for row in df_at_entry.iter_rows(named=True):
                key = (row["instrument"], row["next_epoch"], entry_config_id)
                self._audit_at_entry[key] = {
                    "entry_close_signal": row["close"],
                    "entry_n_day_high": row["n_day_high"],
                    "entry_direction_score": row["direction_score"],
                }

        self._signals.append(df_tick_data.select(
            "instrument", pl.col("next_epoch").alias("entry_epoch"),
            pl.col("next_open").alias("entry_price"), pl.col("next_volume").alias("entry_volume"),
            "scanner_config_ids", pl.lit(str(entry_config_id)).alias("entry_config_ids"), "can_enter",
        ).filter("can_enter").drop("can_enter"))

    def _entries(self):
        """Share one exit walk across all entry configs that picked the same bar."""
        signals = pl.concat(self._signals)
        self._signals.clear()
        return signals.group_by("instrument", "entry_epoch", maintain_order=True).agg(
            pl.col("entry_price", "entry_volume", "scanner_config_ids").first(),
            pl.col("entry_config_ids").str.join(","),
        )

    def generate_order_df(self) -> pl.DataFrame:
        """Combine worker frames, also accepting the original mapping for direct callers."""
        frames = []
        for instrument, entries in self.order_config_mapping.items():
            if isinstance(entries, pl.DataFrame):
                frames.append(entries)
            else:
                orders = OrderBuffer(_ORDER_SCHEMA)
                for epoch, exits in entries.items():
                    _append_exits(orders, instrument, epoch, exits)
                frames.append(orders.finish())
        if not frames:
            return pl.DataFrame(schema=EXIT_ORDERS_SCHEMA)
        orders = pl.concat(frames, rechunk=False)
        return orders.sort(_SORT) if orders.height else pl.DataFrame(schema=EXIT_ORDERS_SCHEMA)

    def generate_exit_attributes(self, context: dict):
        """Keep only a bounded number of instruments in flight, returning columnar results."""
        if not self._signals:
            return
        signals = self._entries().partition_by("instrument", maintain_order=True, as_dict=True)
        if not signals:
            return
        bars = self.df_tick_data.select(
            "instrument", "date_epoch", "close", "next_open", "next_epoch", "next_volume"
        )
        worker_context = {key: context[key] for key in ("exit_config_input", "total_exit_configs")}
        threshold = context.get("anomalous_drop_threshold_pct", 20)
        workers = min(max(cpu_count() - 1, 1), context.get("multiprocessing_workers", 4))
        results = {}
        dropped = 0
        pending = set()
        with ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn")) as pool:
            for key, group in bars.group_by("instrument", maintain_order=True):
                if key not in signals:
                    continue
                pending.add(pool.submit(
                    generate_exit_attributes_for_instrument, key[0], signals.pop(key),
                    group.sort("date_epoch"), worker_context, threshold,
                ))
                if len(pending) >= 2 * workers:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        instrument, orders, count = future.result()
                        results[instrument] = orders
                        dropped += count
            for future in pending:
                instrument, orders, count = future.result()
                results[instrument] = orders
                dropped += count

        # A dead worker breaks the pool. Publish nothing until every result arrived.
        self.order_config_mapping = results
        warn("position_dropped", dropped)


def _append_exits(orders, instrument, entry_epoch, exits):
    for key, attrs in exits.items():
        if isinstance(attrs, dict):
            orders.append({
                **attrs, "instrument": instrument, "entry_epoch": entry_epoch,
                "exit_epoch": key[0] if isinstance(key, tuple) else key,
                "exit_reason": attrs.get("exit_reason") or "natural",
                "exit_at_close": bool(attrs.get("exit_at_close")),
            })


def generate_exit_attributes_for_instrument(instrument, instrument_order_config, df_instrument_tick_data, context,
                                             drop_threshold=20):
    """Walk one instrument. Only the current entry needs a map to coalesce coincident exits."""
    bars = {name: numeric_column(df_instrument_tick_data[name])
            for name in ("date_epoch", "close", "next_open", "next_volume", "next_epoch")}
    configs = list(get_exit_config_iterator(context))
    # Direct callers can still pass and receive the original per-instrument mapping.
    columnar = isinstance(instrument_order_config, pl.DataFrame)
    if columnar:
        entries = ((row.pop("entry_epoch"), row) for row in instrument_order_config.iter_rows(named=True))
    else:
        entries = instrument_order_config.items()
    orders = OrderBuffer(_ORDER_SCHEMA)
    dropped = 0
    for epoch, entry in entries:
        try:
            idx = epoch_index(bars["date_epoch"], epoch)
        except ValueError:
            continue
        if bars["close"][idx] is None:
            continue

        exits = _walk_exits(bars, idx, entry, configs, drop_threshold)
        if not columnar:
            instrument_order_config[epoch] = exits
            continue
        _append_exits(orders, instrument, epoch, exits)
        recorded = sum(attrs["exit_config_ids"].count(",") + 1 for attrs in exits.values())
        dropped += (entry["entry_config_ids"].count(",") + 1) * (context["total_exit_configs"] - recorded)

    if columnar:
        return instrument, orders.finish(), dropped
    return instrument, instrument_order_config


def _walk_exits(bars, idx, entry, configs, drop_threshold):
    epochs, closes = bars["date_epoch"], bars["close"]
    entry_epoch = epochs[idx]
    last_close = max_price = closes[idx]
    tracker = ExitTracker()
    exits = {}
    for j in range(idx, len(epochs)):
        close_price = closes[j]
        if close_price is None:
            continue
        this_epoch = epochs[j]
        max_price = max(max_price, close_price)
        forced = anomalous_drop(close_price, last_close, drop_threshold, this_epoch)
        if forced is None:
            forced = end_of_data(this_epoch, epochs[-1], close_price)

        for config in configs:
            exit_id = config["id"]
            if tracker.has_fired(exit_id):
                continue
            decision = forced
            if decision is None:
                if below_min_hold(this_epoch, entry_epoch, config["min_hold_time_days"]):
                    continue
                decision = trailing_stop(
                    close_price, max_price, config["trailing_stop_pct"],
                    bars["next_epoch"][j], bars["next_open"][j], this_epoch,
                    entry_price=entry.get("entry_price", 0.0),
                    tsl_tighten_after_pct=config.get("tsl_tighten_after_pct", 999.0),
                    tsl_tight_pct=config.get("tsl_tight_pct", 0.0))
            if decision is not None:
                _record_exit(exits, entry, decision, exit_id, None if forced else bars["next_volume"][j])
                tracker.record(exit_id)

        last_close = close_price
        if tracker.all_fired(len(configs)):
            break
    if not tracker.all_fired(len(configs)):
        ep, price = last_valid_close(epochs, closes, idx)
        if ep is not None:
            decision = end_of_data(ep, ep, price)
            for config in configs:
                if not tracker.has_fired(config["id"]):
                    _record_exit(exits, entry, decision, config["id"], None)
    return exits


def _record_exit(exits, entry, decision, exit_id, volume):
    """The first decision at a given epoch and settlement timing sets the price and reason."""
    at_close = bool(decision.exit_at_close)
    key = decision.exit_epoch
    if key in exits and exits[key]["exit_at_close"] != at_close:
        key = (key, at_close)
    if key in exits:
        exits[key]["exit_config_ids"] += f",{exit_id}"
    else:
        exits[key] = {
            **entry, "exit_price": decision.exit_price, "exit_volume": volume,
            "exit_config_ids": str(exit_id), "exit_reason": decision.reason, "exit_at_close": at_close,
        }


def process(context: dict, df_tick_data_original: pl.DataFrame) -> pl.DataFrame:
    """Run order generation: compute entry signals and exit attributes.

    Args:
        context: dict with entry_config_input, exit_config_input, total_exit_configs
        df_tick_data_original: pl.DataFrame from scanner step (with scanner_config_ids)

    Returns:
        pl.DataFrame of orders with columns:
            instrument, entry_epoch, exit_epoch, entry_price, exit_price,
            entry_volume, exit_volume, scanner_config_ids, entry_config_ids,
            exit_config_ids, exit_reason

    generate_order_df sorts the rows by instrument, entry epoch, exit epoch and fill timing.
    """
    df_tick_data_original = add_next_day_values(df_tick_data_original.select(
        "instrument", "date_epoch", "open", "close", "volume", "scanner_config_ids"
    ))

    audit_mode = bool(context.get("audit_mode", False))
    audit_collector = context.get("audit_collector") if audit_mode else None

    order_generation_util = OrderGenerationUtil(
        df_tick_data_original, audit_mode=audit_mode, audit_collector=audit_collector
    )

    print(f"  Order gen: {df_tick_data_original.height} rows, "
          f"{df_tick_data_original['instrument'].n_unique()} instruments")

    _checkpoint = time.time()
    for entry_config in get_entry_config_iterator(context):
        df_tick_data = df_tick_data_original.clone()
        df_tick_data = order_generation_util.add_entry_signal_inplace(df_tick_data, entry_config)
        order_generation_util.update_config_order_map(df_tick_data, entry_config["id"])
        del df_tick_data
    print(f"  Entry signals: {round(time.time() - _checkpoint, 2)}s")

    _checkpoint = time.time()
    order_generation_util.generate_exit_attributes(context)
    print(f"  Exit attributes: {round(time.time() - _checkpoint, 2)}s")

    df_orders = order_generation_util.generate_order_df()
    if audit_mode and audit_collector is not None:
        for row in df_orders.iter_rows(named=True):
            try:
                first_id = int((row["entry_config_ids"] or "").split(",", 1)[0])
            except ValueError:
                first_id = None
            key = row["instrument"], row["entry_epoch"], first_id
            ctx = order_generation_util._audit_at_entry.get(key, {})
            audit_collector.setdefault("trade_log_audits", []).append({
                "instrument": row["instrument"],
                "entry_epoch": row["entry_epoch"],
                "exit_epoch": row["exit_epoch"],
                "entry_price": row["entry_price"],
                "exit_price": row["exit_price"],
                "exit_reason": row["exit_reason"],
                "entry_close_signal": ctx.get("entry_close_signal"),
                "entry_n_day_high": ctx.get("entry_n_day_high"),
                "entry_direction_score": ctx.get("entry_direction_score"),
                "entry_config_ids": row["entry_config_ids"],
                "exit_config_ids": row["exit_config_ids"],
            })

    print(f"  Orders generated: {df_orders.height}")

    return df_orders
