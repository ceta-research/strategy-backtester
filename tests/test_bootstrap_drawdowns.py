"""Offline drawdown scenarios for a completed return series."""

import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from lib import metrics


ROOT = Path(__file__).resolve().parents[1]
RETURNS = (-0.5, 1.0, -0.25, 0.25, -0.5)


def test_moving_blocks_preserve_order_and_trim_the_last_block():
    # Seed 0 draws start offsets (3,3,0), (2,3,3), (2,3,2), (1,1,2).
    # Keeping five periods gives drops of 27/32, 1/2, 5/8 and 7/16.
    # Keeping six would deepen the second drop to 11/16 and change p50.
    report = metrics.bootstrap_drawdowns(RETURNS, seed=0, block_size=2, runs=4)
    assert report == {
        "method": "moving_block_bootstrap",
        "seed": 0,
        "block_size": 2,
        "runs": 4,
        "periods": 5,
        "observed_max_drawdown": -17 / 32,
        "percentile_method": "nearest_rank",
        "max_drawdown_percentiles": {"p05": -27 / 32, "p50": -5 / 8, "p95": -7 / 16},
    }


def test_percentiles_use_observed_ranks_inside_both_extremes():
    # Ranks 2, 20 and 38. The extremes for these draws are -61/64 and -19/64.
    report = metrics.bootstrap_drawdowns(RETURNS, seed=0, block_size=1, runs=40)
    assert report["max_drawdown_percentiles"] == {"p05": -15 / 16, "p50": -13 / 16, "p95": -1 / 2}


def test_seed_replays_without_changing_returns_prior_report_or_global_rng():
    returns = list(RETURNS)
    state = random.getstate()
    first = metrics.bootstrap_drawdowns(returns, seed=0, block_size=2, runs=4)
    snapshot = json.dumps(first)
    other = metrics.bootstrap_drawdowns(returns, seed=7, block_size=2, runs=4)
    assert other["max_drawdown_percentiles"] != first["max_drawdown_percentiles"]
    assert other["observed_max_drawdown"] == first["observed_max_drawdown"]
    assert json.dumps(first) == snapshot
    assert metrics.bootstrap_drawdowns(returns, seed=0, block_size=2, runs=4) == first
    assert random.getstate() == state
    assert returns == list(RETURNS)


@pytest.mark.parametrize("returns, expected", [
    ([-0.25], -0.25),
    ([-0.5, -0.25, 1.0], -0.625),
    ([1.0, -0.25, -0.25, 1.0], -7 / 16),
    ([0.0, 0.125, 0.0], 0.0),
    ([0.25, -1.0, 0.5], -1.0),
])
def test_full_length_block_reproduces_the_observed_drawdown(returns, expected):
    report = metrics.bootstrap_drawdowns(returns, seed=23, block_size=len(returns), runs=3)
    assert report["observed_max_drawdown"] == expected
    assert report["max_drawdown_percentiles"] == dict.fromkeys(("p05", "p50", "p95"), expected)


def test_one_period_blocks_can_draw_the_same_return_repeatedly():
    # Both draws with seed 0 pick the last period.
    report = metrics.bootstrap_drawdowns([1.0, -0.5], seed=0, block_size=1, runs=1)
    assert report["observed_max_drawdown"] == -0.5
    assert report["max_drawdown_percentiles"] == {"p05": -0.75, "p50": -0.75, "p95": -0.75}


@pytest.mark.parametrize("field, value", [
    ("seed", None), ("seed", -1), ("seed", False),
    ("block_size", 0), ("block_size", 6), ("block_size", 1.5),
    ("runs", 0), ("runs", -2), ("runs", True),
])
def test_invalid_sampling_settings(field, value):
    settings = {"seed": 0, "block_size": 2, "runs": 4, field: value}
    with pytest.raises(ValueError, match=field):
        metrics.bootstrap_drawdowns(RETURNS, **settings)


@pytest.mark.parametrize("returns", [
    [], [0, None], [True], ["0.25"], [-1.01], [float("nan")], [float("inf")],
])
def test_invalid_returns_are_rejected_even_if_a_draw_would_skip_them(returns):
    with pytest.raises(ValueError, match="return"):
        metrics.bootstrap_drawdowns(returns, seed=1, block_size=1, runs=1)


def test_overflow_in_a_resampled_path_is_reported():
    # The observed path stays finite. Seed 0 draws the second period twice.
    with pytest.raises(ValueError, match="overflow"):
        metrics.bootstrap_drawdowns([0.0, 1e308], seed=0, block_size=1, runs=1)


def cli(source, *args, seed=0):
    return subprocess.run(
        [sys.executable, "scripts/bootstrap_drawdowns.py", source, "--seed", str(seed),
         "--block-size", "2", "--runs", "4", *args],
        cwd=ROOT, capture_output=True, text=True,
    )


def test_cli_keeps_the_input_and_previous_study_when_the_seed_changes(tmp_path):
    source = tmp_path / "returns.json"
    original = json.dumps(RETURNS)
    source.write_text(original)
    study = tmp_path / "study.json"
    first = cli(source, "--output", study)
    assert first.returncode == 0, first.stderr
    saved = study.read_bytes()
    assert cli(source).stdout.encode() == saved
    second_study = tmp_path / "study-7.json"
    second = cli(source, "--output", second_study, seed=7)
    assert second.returncode == 0, second.stderr
    other = json.loads(second_study.read_text())
    assert other["seed"] == 7
    assert other["max_drawdown_percentiles"] != json.loads(saved)["max_drawdown_percentiles"]
    for existing in (source, study):
        refused = cli(source, "--output", existing, seed=7)
        assert refused.returncode == 2
        assert "File exists" in refused.stderr
    assert source.read_text() == original
    assert study.read_bytes() == saved


@pytest.mark.parametrize("sweep", [False, True])
def test_cli_reads_portfolio_returns_from_the_selected_saved_curve(tmp_path, sweep):
    source = tmp_path / "result.json"
    curve = [{"epoch": i, "value": v, "benchmark": 100}
             for i, v in enumerate([256, 128, 256, 192, 240, 120])]
    row = {"equity_curve": curve, "summary": {"max_drawdown": -0.9}}
    data = {"type": "sweep", "detailed": [{}, row]} if sweep else {"type": "single", **row}
    original = json.dumps(data)
    source.write_text(original)
    result = cli(source, "--rank", "2") if sweep else cli(source)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["source"] == str(source)
    if sweep:
        assert report["rank"] == 2
    assert report["periods"] == 5
    assert report["observed_max_drawdown"] == -17 / 32
    assert report["max_drawdown_percentiles"]["p05"] == -27 / 32
    assert source.read_text() == original


@pytest.mark.parametrize("data, message", [
    (list(RETURNS), "only applies to a sweep"),
    ({"type": "sweep", "detailed": [{}]}, "rank 2 out of range"),
])
def test_cli_refuses_an_unavailable_rank(tmp_path, data, message):
    source = tmp_path / "result.json"
    source.write_text(json.dumps(data))
    result = cli(source, "--rank", "2")
    assert result.returncode == 2
    assert message in result.stderr
    assert not result.stdout


@pytest.mark.parametrize("data, message", [
    ({"type": "sweep", "detailed": []}, "detailed"),
    ({"type": "sweep", "detailed": [None]}, "detailed"),
    ({"type": "single", "equity_curve": []}, "equity_curve"),
    ({"type": "single", "equity_curve": [{"epoch": 1, "value": 100}]}, "at least one period"),
    ({"type": "single", "equity_curve": [{"epoch": 1, "value": 0}]}, "positive"),
    ([0.1, -0.2, None], "return"),
    ([1e308, 1e308], "overflow"),
])
def test_cli_refuses_unusable_input_before_creating_a_report(tmp_path, data, message):
    source, output = tmp_path / "input.json", tmp_path / "output.json"
    source.write_text(json.dumps(data))
    result = cli(source, "--output", output)
    assert result.returncode == 2
    assert message in result.stderr
    assert "Traceback" not in result.stderr
    assert not output.exists()
