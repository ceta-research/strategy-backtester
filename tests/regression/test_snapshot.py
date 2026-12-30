"""A non-finite metric must never make the comparison pass."""

import json
import math

import pytest

from tests.regression import snapshot


@pytest.mark.parametrize(("expected", "actual"), [
    (1.0, math.nan), (math.nan, 1.0), (math.inf, math.inf), (-math.inf, -math.inf),
])
def test_non_finite_metric_fails_comparison(tmp_path, monkeypatch, expected, actual):
    monkeypatch.setattr(snapshot, "SNAPSHOT_DIR", tmp_path)
    result = tmp_path / "result.json"
    result.write_text(json.dumps({"summary": {"final_value": expected}}))
    snapshot.capture(result, "baseline")
    result.write_text(json.dumps({"summary": {"final_value": actual}}))
    assert snapshot.main(["snapshot", "compare", "baseline", result]) == 2
