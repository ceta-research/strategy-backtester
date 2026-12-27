"""Cross-sectional factor evaluation from observed scores and forward returns."""

import polars as pl


def _rank_pairs(data: pl.DataFrame) -> pl.DataFrame:
    pairs = data.drop_nulls()
    for name in ("score", "forward_return"):
        dtype = data.schema[name]
        if dtype.is_float():
            pairs = pairs.filter(pl.col(name).is_finite())
        elif dtype != pl.Null and not dtype.is_numeric():
            raise ValueError(f"{name} must be numeric")

    return pairs.with_columns(
        score_rank=pl.col("score").rank("average").over("period"),
        return_rank=pl.col("forward_return").rank("average").over("period"),
    )


def evaluate_factor(observations: pl.DataFrame, n_buckets: int = 5) -> pl.DataFrame:
    """Group finite score and forward_return pairs by observation period and score rank.

    Supply one row per instrument and period. Each distinct non-null period
    gets all buckets in ascending score order, including empty ones (count
    zero, null mean). The period's Spearman correlation repeats across its
    buckets and is null for fewer than two pairs or either rank being constant.
    """
    if type(n_buckets) is not int or n_buckets < 1:
        raise ValueError("n_buckets must be a positive integer")

    data = observations.select("period", "score", "forward_return")
    period = data["period"]
    if period.has_nulls() or (period.dtype.is_float() and not period.is_finite().all()):
        raise ValueError("period must not be missing or non-finite")

    ranked = _rank_pairs(data)
    # Use the midpoint of each score's share of the period, keeping ties together.
    midpoint = pl.col("score_rank") - 0.5
    bucket = (midpoint * n_buckets / pl.len().over("period")).ceil().cast(pl.Int64)
    stats = (
        ranked.with_columns(bucket=bucket)
        .group_by("period", "bucket", maintain_order=True)
        .agg(count=pl.len(), mean_forward_return=pl.col("forward_return").cast(pl.Float64).mean())
    )
    correlations = ranked.group_by("period", maintain_order=True).agg(
        rank_correlation=pl.corr("score_rank", "return_rank").fill_nan(None),
    )

    buckets = pl.DataFrame({"bucket": range(1, n_buckets + 1)})
    return (
        data.select("period").unique()
        .join(buckets, how="cross")
        .join(stats, on=["period", "bucket"], how="left")
        .join(correlations, on="period", how="left")
        .with_columns(pl.col("count").fill_null(0))
        .sort("period", "bucket")
    )
