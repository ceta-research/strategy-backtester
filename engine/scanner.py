"""Scanner step: filter instruments by price, avg turnover, and n-day gain.

Ported from ATO_Simulator/simulator/steps/scanner_step/process_step.py.

Instrument format: ``{exchange}:{symbol}`` (e.g. ``NSE:RELIANCE``).
Scanner config ``instruments`` field is a list of dicts::

    [{"exchange": "NSE", "symbols": ["RELIANCE", "TCS"]}]

When ``symbols`` is an empty list ``[]``, all symbols for that exchange
present in the tick-data DataFrame are included.
"""

import polars as pl

from engine.calendar import date_grid_epochs
from engine.config_loader import get_scanner_config_iterator
from engine.data_provider import CRDataProvider


_SCAN_BATCH_SIZE = 256


def fill_missing_dates(
    df_tick_data: pl.DataFrame,
    *,
    exchange: str | None = None,
    calendar_only: bool = False,
    provider: str | None = None,
    clock_shift: int | None = None,
) -> pl.DataFrame:
    """Fill missing trading dates per instrument so rolling windows work correctly.

    When `calendar_only=True`, fills only trading days from the shared exchange calendar
    (inferred from `exchange` or a single-exchange frame, honoring provider `clock_shift`)
    instead of every UTC calendar day.
    """
    min_epoch = df_tick_data["date_epoch"].min()
    max_epoch = df_tick_data["date_epoch"].max()

    resolved_exchange = exchange
    if resolved_exchange is None and calendar_only and "exchange" in df_tick_data.columns:
        exchanges = df_tick_data["exchange"].drop_nulls().unique().to_list()
        if len(exchanges) == 1:
            resolved_exchange = exchanges[0]

    all_epochs = date_grid_epochs(
        min_epoch,
        max_epoch,
        exchange=resolved_exchange,
        calendar_only=calendar_only,
        provider=provider,
        clock_shift=clock_shift,
    )
    epoch_df = pl.DataFrame({"date_epoch": all_epochs}).cast({"date_epoch": pl.Int64})

    return _fill_grid(df_tick_data, epoch_df)


def _fill_grid(df_tick_data, epoch_df):
    # US:<symbol> identifies the instrument across feeds but doesn't encode its listing venue.
    fields = ("exchange", "symbol")
    present = [name for name in fields if name in df_tick_data.columns]
    instruments = df_tick_data.select("instrument", *present).unique(subset="instrument", keep="first")

    # Keep the full grid narrow. Only missing rows need their metadata attached.
    full_grid = instruments.select("instrument").join(epoch_df, how="cross")

    # Anti-join to find missing combos
    existing = df_tick_data.select("instrument", "date_epoch")
    missing = full_grid.join(existing, on=["instrument", "date_epoch"], how="anti")

    if missing.height > 0:
        missing = missing.join(instruments, on="instrument", how="left")
        for i, name in enumerate(fields):
            if name not in present:
                missing = missing.with_columns(pl.col("instrument").str.split(":").list.get(i).alias(name))
        df_tick_data = pl.concat([df_tick_data, missing], how="diagonal")
        df_tick_data = df_tick_data.sort(["instrument", "date_epoch"])

    return df_tick_data


def fetch_matches_scanner(config):
    """The fetch uses one symbol list across exchanges. Holdouts reuse the training sweep's bars."""
    groups = config["scanner_config_input"]["instruments"]
    return "walk_forward" not in config and len(groups) == 1 and len(groups[0]) == 1


def filter_instruments(bars, instruments):
    """Match the union of a scanner's exchange and optional symbol lists."""
    conditions = []
    for inst in instruments:
        exchange = inst["exchange"]
        match = (pl.col("exchange").is_in(CRDataProvider.US_EXCHANGES) if exchange == "US"
                 else pl.col("exchange") == exchange)
        if inst["symbols"]:
            match &= pl.col("symbol").is_in(inst["symbols"])
        conditions.append(match)
    return bars.filter(pl.any_horizontal(conditions)) if conditions else bars


def create_scanner_signals(df: pl.DataFrame, signal_dict: dict) -> pl.DataFrame:
    """Add scanner_config_ids column based on which scanner configs shortlisted each row."""
    matches = []
    for key in sorted(signal_dict, key=str):
        uids = signal_dict[key]
        if not isinstance(uids, pl.Series):
            uids = pl.Series(list(uids), dtype=pl.String)
        matches.append(pl.when(pl.col("uid").is_in(uids.implode())).then(pl.lit(str(key))))
    tags = pl.concat_str(matches, separator=",", ignore_nulls=True) if matches else pl.lit("")
    return df.with_columns(tags.replace("", None).alias("scanner_config_ids"))


def process(context: dict, df_tick_data_original: pl.DataFrame) -> pl.DataFrame:
    """Run scanner step: filter by price/turnover/gain, produce scanner_config_ids column.

    Args:
        context: dict with scanner_config_input, start_epoch, etc.
        df_tick_data_original: pl.DataFrame with columns:
            date_epoch, open, high, low, close, average_price, volume, symbol, instrument, exchange

    Returns:
        pl.DataFrame with scanner_config_ids column added.
    """
    df = df_tick_data_original
    dates = df["date_epoch"]
    grid = pl.DataFrame({"date_epoch": date_grid_epochs(dates.min(), dates.max())}, schema={"date_epoch": pl.Int64})
    count = df["instrument"].n_unique()
    # The sparse grid sorts by instrument and date. Keep the same global dates for
    # every batch, including instruments that start late or stop trading early.
    # Audit summaries aggregate across the universe and need a single pass.
    if context.get("audit_mode") or count <= _SCAN_BATCH_SIZE or count * grid.height <= df.height:
        return _scan_batch(context, _fill_grid(df, grid))

    df = df.sort(["instrument", "date_epoch"])
    sizes = df["instrument"].rle().struct.field("len")
    batches = []
    offset = 0
    for start in range(0, count, _SCAN_BATCH_SIZE):
        length = sizes.slice(start, _SCAN_BATCH_SIZE).sum()
        batch = _fill_grid(df.slice(offset, length), grid)
        batches.append(_scan_batch(context, batch))
        offset += length
    return pl.concat(batches)


def _scan_batch(context, df_tick_data_original):
    df_tick_data_original = df_tick_data_original.with_columns(
        pl.col("close").backward_fill().over("instrument").alias("close")
    )
    shortlist_tracker = {}

    # Audit hooks (Phase 2c inspection drill, 2026-04-28). When
    # audit_mode is False, the per-clause reject summary is skipped and
    # behavior is byte-identical to the pre-hook version.
    audit_mode = bool(context.get("audit_mode", False))
    audit_collector = context.get("audit_collector") if audit_mode else None

    for scanner_config in get_scanner_config_iterator(context):
        df_tick_data = filter_instruments(df_tick_data_original, scanner_config["instruments"])

        avg_day_transaction_threshold_config = scanner_config["avg_day_transaction_threshold"]
        avg_day_transaction_period = avg_day_transaction_threshold_config["period"]
        avg_day_transaction_threshold = avg_day_transaction_threshold_config["threshold"]

        # avg_txn_turnover: SAME-DAY volume × average_price, rolled.
        # Scanner applies this as a UNIVERSE FILTER at bar close — a known
        # bar includes its own volume, so same-day is correct here.
        # Contrast with engine/ranking.py::sort_orders_by_highest_avg_txn
        # which uses PREV-DAY (shifted by 1) because it ranks order entries
        # and must be look-ahead-safe. Both conventions match ATO_Simulator
        # (util.py:186 uses same-day for stats; util.py:251 uses prev-day
        # for ranking). Audit P3.1 / P3.6 — 2026-04-21.
        df_tick_data = df_tick_data.with_columns(
            (pl.col("volume") * pl.col("average_price")).alias("avg_txn_turnover")
        )
        df_tick_data = df_tick_data.sort(["instrument", "date_epoch"]).with_columns(
            pl.col("avg_txn_turnover")
            .rolling_mean(window_size=avg_day_transaction_period, min_samples=1)
            .over("instrument")
            .alias("avg_txn_turnover")
        )

        n_day_gain_threshold_config = scanner_config["n_day_gain_threshold"]
        n_day_gain_period = n_day_gain_threshold_config["n"]
        n_day_gain_threshold = n_day_gain_threshold_config["threshold"]

        df_tick_data = df_tick_data.with_columns(
            pl.col("close").shift(n_day_gain_period - 1).over("instrument").alias("shifted_close")
        )
        df_tick_data = df_tick_data.with_columns(
            ((pl.col("close") - pl.col("shifted_close")) * 100.0 / pl.col("shifted_close")).alias("gain")
        )

        df_tick_data = df_tick_data.drop_nulls()

        # HOOK B: per-clause reject summary. Compute clause-pass booleans
        # on a sibling DataFrame (df_tick_data unchanged), then group by
        # date_epoch to emit per-(date, scanner_config) reject counts. Done
        # before the filters so we can count rejects accurately.
        if audit_mode and audit_collector is not None:
            df_clause_eval = df_tick_data.with_columns([
                (pl.col("close") > scanner_config["price_threshold"])
                .alias("_price_pass"),
                (pl.col("avg_txn_turnover") > avg_day_transaction_threshold)
                .alias("_avg_txn_pass"),
                (pl.col("gain") > n_day_gain_threshold)
                .alias("_n_day_gain_pass"),
            ])
            summary = (
                df_clause_eval.group_by("date_epoch", maintain_order=True)
                .agg([
                    pl.len().alias("candidate_count"),
                    (~pl.col("_price_pass")).sum().alias("price_rejects"),
                    (~pl.col("_avg_txn_pass")).sum().alias("avg_txn_rejects"),
                    (~pl.col("_n_day_gain_pass")).sum().alias("n_day_gain_rejects"),
                    (pl.col("_price_pass")
                     & pl.col("_avg_txn_pass")
                     & pl.col("_n_day_gain_pass")).sum().alias("pass_count"),
                ])
                .with_columns(
                    pl.lit(scanner_config["id"]).alias("scanner_config_id")
                )
            )
            audit_collector.setdefault("scanner_reject_summaries", []).append(summary)

        # price_threshold is a PER-BAR filter, not a "stock ever exceeded X"
        # filter. A stock trading at ₹55 today and ₹45 last week will have
        # last week's row dropped and today's retained. The universe is
        # day-by-day, which is what we want for strategies that trade on
        # liquidity/price criteria that vary over time. Audit P3.7 —
        # 2026-04-21.
        df_tick_data = df_tick_data.filter(pl.col("close") > scanner_config["price_threshold"])
        df_tick_data = df_tick_data.filter(pl.col("avg_txn_turnover") > avg_day_transaction_threshold)
        df_tick_data = df_tick_data.filter(pl.col("gain") > n_day_gain_threshold)

        uid_series = df_tick_data.select(
            (pl.col("instrument").cast(pl.Utf8) + pl.lit(":") + pl.col("date_epoch").cast(pl.Utf8)).alias("uid")
        )["uid"]
        shortlist_tracker[scanner_config["id"]] = uid_series

    # Remove prefetch data - keep only data within simulation range
    start_epoch = context.get("start_epoch", context["static_config"]["start_epoch"])
    df_tick_data_original = df_tick_data_original.filter(pl.col("date_epoch") >= start_epoch)
    # subset=["open"] drops fill_missing_dates rows (null open,
    # backward-filled close) while keeping real rows with null volume
    # or average_price.
    df_tick_data_original = df_tick_data_original.drop_nulls(subset=["open"])

    df_tick_data_original = df_tick_data_original.with_columns(
        (pl.col("instrument").cast(pl.Utf8) + pl.lit(":") + pl.col("date_epoch").cast(pl.Utf8)).alias("uid")
    )
    df_tick_data_with_scanner_signals = create_scanner_signals(df_tick_data_original, shortlist_tracker)
    return df_tick_data_with_scanner_signals
