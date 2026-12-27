"""Cross-sectional factor checks on supplied observations."""

from datetime import date
from math import inf, nan

import polars as pl
from polars.testing import assert_frame_equal
import pytest

from lib.factor_validation import evaluate_factor


def test_each_date_has_its_own_score_buckets_and_rank_correlation():
    jan, feb = date(2025, 1, 31), date(2025, 2, 28)
    observations = pl.DataFrame({
        "period": [feb, jan] * 4,
        "instrument": ["D", "B", "A", "D", "B", "A", "C", "C"],
        "score": [140, 2, 110, 4, 120, 1, 130, 3],
        "forward_return": [-0.08, 0.02, 0.10, 0.12, 0.04, -0.02, 0.0, 0.04],
    })
    expected = pl.DataFrame({
        "period": [jan, jan, feb, feb],
        "bucket": [1, 2, 1, 2],
        "count": [2, 2, 2, 2],
        "mean_forward_return": [0.0, 0.08, 0.07, -0.04],
        "rank_correlation": [1.0, 1.0, -1.0, -1.0],
    }, schema_overrides={"count": pl.UInt32})
    assert_frame_equal(evaluate_factor(observations, n_buckets=2), expected)


def test_ties_use_average_ranks_and_leave_a_gap_regardless_of_input_order():
    observations = pl.DataFrame({
        "period": ["2025-01"] * 4,
        "score": [1, 2, 2, 4],
        "forward_return": [-0.01, 0.07, -0.01, 0.03],
    })
    result = evaluate_factor(observations, n_buckets=4)
    assert_frame_equal(result, evaluate_factor(observations.reverse(), n_buckets=4))
    assert result["bucket"].to_list() == [1, 2, 3, 4]
    assert result["count"].to_list() == [1, 2, 0, 1]
    assert result["mean_forward_return"].to_list() == pytest.approx([-0.01, 0.03, None, 0.03])
    # Score ranks (1, 2.5, 2.5, 4) and return ranks (1.5, 4, 1.5, 3).
    assert result["rank_correlation"].to_list() == pytest.approx([0.5] * 4)


def test_tied_midpoint_on_a_bucket_boundary_stays_in_the_lower_bucket():
    scores = list(range(1, 26))
    scores[7] = 7
    observations = pl.DataFrame({"period": [1] * 25, "score": scores, "forward_return": range(1, 26)})
    # Ranks 7 and 8 have midpoint 7/25. Rounding this before scaling can put both in bucket 8.
    result = evaluate_factor(observations, n_buckets=25)
    assert result["count"].to_list() == [1] * 6 + [2, 0] + [1] * 17


def test_correlation_uses_observations_even_with_one_bucket():
    observations = pl.DataFrame({
        "period": [1] * 4,
        "score": [1, 2, 100, 200],
        "forward_return": [1, 3, 2, 4],
    })
    result = evaluate_factor(observations, n_buckets=1)
    assert result.row(0) == pytest.approx((1, 1, 4, 2.5, 0.8))


def test_only_finite_pairs_count_and_a_period_with_no_pairs_stays_visible():
    observations = pl.DataFrame({
        "period": [1] * 8 + [2, 2],
        "score": [0.0, 1.0, None, nan, -inf, 4.0, 5.0, 6.0, None, 1.0],
        "forward_return": [0.02, -0.01, 1.0, 1.0, 1.0, None, nan, inf, 0.0, None],
    })
    result = evaluate_factor(observations, n_buckets=3)
    assert result["period"].to_list() == [1, 1, 1, 2, 2, 2]
    assert result["bucket"].to_list() == [1, 2, 3] * 2
    assert result["count"].to_list() == [1, 0, 1, 0, 0, 0]
    assert result["mean_forward_return"].to_list() == [0.02, None, -0.01, None, None, None]
    assert result["rank_correlation"].to_list() == [-1.0] * 3 + [None] * 3


@pytest.mark.parametrize("scores, returns, counts", [
    ([2], [0.0], [0, 0, 1, 0, 0]),
    ([1, 1, 1], [1, 2, 3], [0, 0, 3, 0, 0]),
    ([1, 2, 3], [1, 1, 1], [1, 0, 1, 0, 1]),
    ([1, 2], [None, None], [0] * 5),
])
def test_default_quintiles_survive_undefined_correlation(scores, returns, counts):
    observations = pl.DataFrame({"period": [1] * len(scores), "score": scores, "forward_return": returns})
    result = evaluate_factor(observations)
    assert result["bucket"].to_list() == [1, 2, 3, 4, 5]
    assert result["count"].to_list() == counts
    assert result["rank_correlation"].to_list() == [None] * 5
    assert result["mean_forward_return"].is_null().to_list() == [count == 0 for count in counts]


def test_empty_input_keeps_the_result_schema_without_inventing_a_period():
    observations = pl.DataFrame(schema={"period": pl.Date, "score": pl.Float64, "forward_return": pl.Float64})
    result = evaluate_factor(observations)
    assert result.is_empty()
    assert result.schema == {
        "period": pl.Date, "bucket": pl.Int64, "count": pl.UInt32,
        "mean_forward_return": pl.Float64, "rank_correlation": pl.Float64,
    }


@pytest.mark.parametrize("n_buckets", [0, -1, 2.5, True])
def test_bucket_count_must_be_a_positive_integer(n_buckets):
    observations = pl.DataFrame({"period": [1], "score": [1], "forward_return": [0.0]})
    with pytest.raises(ValueError, match="n_buckets"):
        evaluate_factor(observations, n_buckets=n_buckets)


@pytest.mark.parametrize("period", [None, nan])
def test_missing_period_cant_form_a_cross_section(period):
    observations = pl.DataFrame({"period": [period], "score": [1], "forward_return": [0.0]})
    with pytest.raises(ValueError, match="period"):
        evaluate_factor(observations)


@pytest.mark.parametrize("column", ["score", "forward_return"])
def test_text_values_cant_be_ranked_as_numbers(column):
    observations = pl.DataFrame({"period": [1, 1], "score": [2, 10], "forward_return": [10, 2]})
    with pytest.raises(ValueError, match=column):
        evaluate_factor(observations.cast({column: pl.String}))
