"""Offline replay of two authored rules at the same NYSE half-day close."""

import json
from pathlib import Path

import pytest

from engine.rule_evaluator import Branch, RuleEvaluation, evaluate_rule
from scripts.strategy_artifact import Observation, TargetWeight


EXAMPLES = Path(__file__).resolve().parents[1] / "templates" / "rules"
CLOSE = 1764352800  # 2025-11-28 18:00 UTC


def example(name):
    return json.loads((EXAMPLES / f"{name}.json").read_text())


@pytest.fixture
def inputs():
    return example("inputs")


def test_two_authored_rules_replay_the_same_close(inputs):
    blend, dip = example("blend"), example("dip")
    aaa = Observation("US:AAA", CLOSE, 2)
    bbb = Observation("US:BBB", CLOSE - 60, -1)
    expected_blend = RuleEvaluation(
        CLOSE,
        (TargetWeight("US:AAA", 0.75), TargetWeight("US:BBB", 0.25)),
        (Branch("root", aaa, ">=", 2, "then"), Branch("root.then", bbb, ">=", 0, "else")),
    )
    expected_dip = RuleEvaluation(
        CLOSE, (TargetWeight("US:BBB", 0.5),), (Branch("root", bbb, "<", 0, "then"),),
    )
    for data in (inputs, dict(inputs, observations=inputs["observations"][::-1]), inputs):
        assert evaluate_rule(blend, **data) == expected_blend
        assert evaluate_rule(dip, **data) == expected_dip
    assert inputs == example("inputs")
    assert blend == example("blend")
    assert dip == example("dip")


def test_next_session_sees_the_later_score_and_skips_the_nested_decision(inputs):
    inputs["session_date"] = "2025-12-01"
    result = evaluate_rule(example("blend"), **inputs)
    assert result == RuleEvaluation(
        1764622800, (), (Branch("root", Observation("US:AAA", CLOSE + 1, -3), ">=", 2, "else"),),
    )


def test_unconditional_allocations_have_no_decisions(inputs):
    targets = [{"instrument": "US:AAA", "weight": 1}]
    assert evaluate_rule(targets, **inputs) == RuleEvaluation(CLOSE, (TargetWeight("US:AAA", 1),), ())
    inputs["observations"] = []
    assert evaluate_rule([], **inputs) == RuleEvaluation(CLOSE, (), ())


@pytest.mark.parametrize("day", ["2025-11-27", "2025-11-29"])
def test_holiday_and_weekend_have_no_close(inputs, day):
    inputs["session_date"] = day
    with pytest.raises(ValueError, match=f"NYSE has no market close on {day}"):
        evaluate_rule(example("dip"), **inputs)


@pytest.mark.parametrize("op, outcomes", [
    ("<",  [True, False, False]),
    ("<=", [True, True, False]),
    ("==", [False, True, False]),
    ("!=", [True, False, True]),
    (">=", [False, True, True]),
    (">",  [False, False, True]),
])
def test_comparison_below_at_and_above_threshold(inputs, op, outcomes):
    rule = example("dip")
    rule["if"]["op"] = op
    for value, matched in zip((-1, 0, 1), outcomes):
        inputs["observations"] = [{"instrument": "US:BBB", "available_epoch": CLOSE, "value": value}]
        result = evaluate_rule(rule, **inputs)
        assert result.target_weights == ((TargetWeight("US:BBB", 0.5),) if matched else ())
        assert result.trace[0].taken == ("then" if matched else "else")


def test_only_the_selected_path_needs_visible_instruments(inputs):
    rule = example("dip")
    inputs["observations"].append({"instrument": "US:CCC", "available_epoch": CLOSE + 1, "value": 1})
    rule["else"] = {
        "if": {"instrument": "US:CCC", "op": ">", "threshold": 0},
        "then": [{"instrument": "US:CCC", "weight": 1}],
        "else": [],
    }
    assert evaluate_rule(rule, **inputs) == evaluate_rule(example("dip"), **inputs)
    rule["if"]["threshold"] = -2
    with pytest.raises(ValueError, match=r"root\.else\.if.*US:CCC"):
        evaluate_rule(rule, **inputs)
    rule["else"] = rule["else"]["then"]
    with pytest.raises(ValueError, match=r"root\.else\[0\]\.instrument.*US:CCC.*as-of"):
        evaluate_rule(rule, **inputs)


def test_duplicate_visible_observations_are_ambiguous(inputs):
    inputs["observations"].append({"instrument": "US:AAA", "available_epoch": CLOSE, "value": 8})
    with pytest.raises(ValueError, match="duplicates US:AAA"):
        evaluate_rule(example("blend"), **inputs)


@pytest.mark.parametrize("field, value", [
    ("instrument", " "), ("op", "contains"), ("op", []),
    ("threshold", True), ("threshold", "0"), ("threshold", float("nan")), ("threshold", float("inf")),
])
def test_invalid_condition_names_the_field(inputs, field, value):
    rule = example("dip")
    rule["if"][field] = value
    with pytest.raises(ValueError, match=rf"root\.if\.{field}"):
        evaluate_rule(rule, **inputs)


@pytest.mark.parametrize("invalid, reason", [
    (None, "if, then and else"),
    ({"if": {}, "then": []}, "if, then and else"),
    (dict(example("dip"), typo=True), "if, then and else"),
    ({"if": {}, "then": [], "else": []}, "instrument, op and threshold"),
    ([{"instrument": "US:AAA"}], "instrument and weight"),
    ([{"instrument": " ", "weight": 1}], "instrument must be"),
    ([{"instrument": "US:AAA", "weight": 0.3}] * 2, "Duplicate target"),
    ([{"instrument": "US:AAA", "weight": 0.8}, {"instrument": "US:BBB", "weight": 0.3}], "Total target"),
    *[([{"instrument": "US:AAA", "weight": w}], "weight must be")
      for w in (-0.1, 1.1, True, float("nan"), float("inf"))],
])
def test_invalid_rules_fail_even_on_the_unused_branch(inputs, invalid, reason):
    rule = example("dip")
    rule["else"] = invalid
    with pytest.raises(ValueError, match=rf"root\.else.*{reason}"):
        evaluate_rule(rule, **inputs)


def test_nested_else_path_and_depth_limit(inputs):
    rule = example("dip")
    rule["if"]["op"] = ">"
    nested = []
    for _ in range(64):
        nested = {**rule, "else": nested}
    result = evaluate_rule(nested, **inputs)
    assert result.target_weights == ()
    assert [step.path for step in result.trace] == ["root" + ".else" * i for i in range(64)]
    with pytest.raises(ValueError, match="64 decisions"):
        evaluate_rule({**rule, "else": nested}, **inputs)
