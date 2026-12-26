"""The strategy_rule v1 document: what the engine accepts, and the path it names in a refusal."""

import pytest

from engine import strategy_rule
from engine.config_loader import ConfigError
from tests.rule_bars import cash_rule, edited, momentum, rotation, without

COND = "allocation.if.condition.compare"
FIXED = "allocation.if.else.weight"
TRUE = {"compare": {"left": {"value": 1}, "op": "gt", "right": {"value": 0}}}


def refused(rule):
    with pytest.raises(ConfigError) as e:
        strategy_rule.check(rule)
    return e.value.field


def cash(i):
    return {"cash": {"id": f"c{i}"}}


@pytest.mark.parametrize("rule", [momentum(), rotation(), cash_rule()])
def test_the_format_docs_rules_pass(rule):
    strategy_rule.check(rule)


@pytest.mark.parametrize("path,value", [
    ("allocation.if.then.select.count", 10.0),
    ("allocation.if.then.select.count", 1),
    ("allocation.if.then.select.count", 500),
    ("signals.avg_turnover.lookback", 1260),
    ("parameters.top_n.default", 1),
    ("parameters.top_n.default", 30),
    ("name", "x" * 120),
    ("name", "तेज़ी"),
    ("description", "line\nbreak"),
    ("universe.symbols", ["M&M", "BAJAJ-AUTO", "BRK.B", "20MICRONS"]),
    (f"{FIXED}.weights", [0.999999, 0.000001]),
    (f"{FIXED}", {"id": "w", "method": "fixed", "children": [cash(1), cash(2), cash(3)],
                  "weights": [0.01, 0.29, 0.7]}),  # its float sum is just under 1
    ("schema_version", 1.0),
])
def test_values_on_a_bound_pass(path, value):
    strategy_rule.check(edited(momentum(), path, value))


@pytest.mark.parametrize("path,value,field", [
    ("format", "rule", "rule.format"),
    ("schema_version", 2, "rule.schema_version"),
    ("schema_version", True, "rule.schema_version"),
    ("schema_version", "1", "rule.schema_version"),
    ("name", "", "rule.name"),
    ("name", "x" * 121, "rule.name"),
    ("name", "a\x7fb", "rule.name"),
    ("name", "a\n", "rule.name"),
    ("description", None, "rule.description"),
    ("description", "x" * 2001, "rule.description"),
    ("extra", 1, "rule.extra"),
    ("Extra Key", 1, "rule"),
    ("parameters", [], "rule.parameters"),
    ("parameters.Bad", {"type": "integer", "default": 1, "minimum": 0, "maximum": 2}, "rule.parameters"),
    ("parameters.top_n.type", "float", "rule.parameters.top_n.type"),
    ("parameters.top_n.type", ["integer"], "rule.parameters.top_n.type"),
    ("parameters.top_n.default", 31, "rule.parameters.top_n.default"),
    ("parameters.top_n.default", 0, "rule.parameters.top_n.default"),
    ("parameters.top_n.default", 1.5, "rule.parameters.top_n.default"),
    ("parameters.top_n.default", True, "rule.parameters.top_n.default"),
    ("parameters.top_n.default", float("nan"), "rule.parameters.top_n.default"),
    ("parameters.top_n.maximum", 1, "rule.parameters.top_n.minimum"),
    ("parameters.top_n.step", 1, "rule.parameters.top_n.step"),
    ("universe.exchange", "XNSE", "rule.universe.exchange"),
    ("universe.exchange", "nse", "rule.universe.exchange"),
    ("universe.exchange", "AMEX", "rule.universe.exchange"),
    ("universe.symbols", [], "rule.universe.symbols"),
    ("universe.symbols", ["TCS", "TCS"], "rule.universe.symbols"),
    ("universe.symbols", ["TCS", "x'; DROP"], "rule.universe.symbols[1]"),
    ("universe.symbols", ["TCS\n"], "rule.universe.symbols[0]"),
    ("universe.symbols", [f"S{i}" for i in range(501)], "rule.universe.symbols"),
    ("universe.filters", [], "rule.universe.filters"),
    ("universe.filters", [TRUE] * 21, "rule.universe.filters"),
    ("signals.momentum.indicator", "macd", "rule.signals.momentum.indicator"),
    ("signals.price.lookback", 5, "rule.signals.price.lookback"),
    ("signals.avg_turnover.lookback", 0, "rule.signals.avg_turnover.lookback"),
    ("signals.avg_turnover.lookback", 1261, "rule.signals.avg_turnover.lookback"),
    ("signals.avg_turnover.lookback", 2.5, "rule.signals.avg_turnover.lookback"),
    ("signals.avg_turnover.lookback", True, "rule.signals.avg_turnover.lookback"),
    ("signals.momentum.lookback", {"param": "nope"}, "rule.signals.momentum.lookback.param"),
    ("signals.momentum.lookback", {"param": "min_turnover"}, "rule.signals.momentum.lookback.param"),
    ("signals.momentum.lookback", {"param": "top_n", "x": 1}, "rule.signals.momentum.lookback.x"),
    ("signals.momentum.lookback", {}, "rule.signals.momentum.lookback.param"),
    ("allocation", {}, "rule.allocation"),
    ("allocation", {"cash": {"id": "a"}, "asset": {"id": "b", "symbol": "TCS"}}, "rule.allocation"),
    ("allocation", {"hold": {"id": "a"}}, "rule.allocation.hold"),
    ("allocation.if.id", "Trend", "rule.allocation.if.id"),
    ("allocation.if.id", "gold", f"rule.{FIXED}.children[0].asset.id"),
    (f"{COND}.op", "eq", f"rule.{COND}.op"),
    (f"{COND}.left", {}, f"rule.{COND}.left"),
    (f"{COND}.left", {"symbol": "TCS"}, f"rule.{COND}.left"),
    (f"{COND}.left", {"signal": "trend_fast"}, f"rule.{COND}.left.symbol"),
    (f"{COND}.left", {"signal": "nope", "symbol": "TCS"}, f"rule.{COND}.left.signal"),
    (f"{COND}.left", {"value": 1, "symbol": "TCS"}, f"rule.{COND}.left.symbol"),
    (f"{COND}.left", {"value": 1, "param": "top_n"}, f"rule.{COND}.left.param"),
    (f"{COND}.left", {"signal": "price", "symbol": "TCS", "value": 1}, f"rule.{COND}.left.value"),
    (f"{COND}.left", {"param": "nope"}, f"rule.{COND}.left.param"),
    (f"{COND}.left", {"value": float("inf")}, f"rule.{COND}.left.value"),
    ("allocation.if.condition", {"all": [TRUE]}, "rule.allocation.if.condition.all"),
    ("allocation.if.condition", {"any": [TRUE] * 21}, "rule.allocation.if.condition.any"),
    ("allocation.if.condition", {"not": [TRUE]}, "rule.allocation.if.condition.not"),
    ("allocation.if.condition", {}, "rule.allocation.if.condition"),
    ("allocation.if.then.select.rank_by", "nope", "rule.allocation.if.then.select.rank_by"),
    ("allocation.if.then.select.order", "up", "rule.allocation.if.then.select.order"),
    ("allocation.if.then.select.count", 501, "rule.allocation.if.then.select.count"),
    ("allocation.if.then.select.count", {"param": "lookback_days"}, None),
    ("parameters.top_n.maximum", 501, "rule.allocation.if.then.select.count.param"),
    ("parameters.lookback_days.minimum", 0, "rule.signals.momentum.lookback.param"),
    ("parameters.lookback_days.maximum", 1261, "rule.signals.momentum.lookback.param"),
    ("allocation.if.then.select.weighting", "fixed", "rule.allocation.if.then.select.weighting"),
    ("allocation.if.then.select.weighting", "inverse_volatility", "rule.allocation.if.then.select.lookback"),
    ("allocation.if.then.select.lookback", 21, "rule.allocation.if.then.select.lookback"),
    (f"{FIXED}.method", "equal", f"rule.{FIXED}.weights"),
    (f"{FIXED}.method", "inverse_volatility", f"rule.{FIXED}.lookback"),
    (f"{FIXED}.lookback", 21, f"rule.{FIXED}.lookback"),
    (f"{FIXED}.children", [], f"rule.{FIXED}.children"),
    (f"{FIXED}.weights", [0.6], f"rule.{FIXED}.weights"),
    (f"{FIXED}.weights", [0.6, 0.3], f"rule.{FIXED}.weights"),
    (f"{FIXED}.weights", [1, 0], f"rule.{FIXED}.weights[1]"),
    (f"{FIXED}.weights", [0.3333333, 0.6666667], f"rule.{FIXED}.weights[0]"),
    ("rebalance.frequency", "yearly", "rule.rebalance.frequency"),
    ("rebalance.on", "friday", "rule.rebalance.on"),
    ("rebalance.on", None, "rule.rebalance.on"),
    ("rebalance.execution", "open", "rule.rebalance.execution"),
    ("rebalance", {"frequency": "daily", "on": "friday", "execution": "close"}, "rule.rebalance.on"),
    ("rebalance", {"frequency": "weekly", "execution": "close"}, "rule.rebalance.on"),
    ("rebalance", {"frequency": "weekly", "on": "first_trading_day", "execution": "close"}, "rule.rebalance.on"),
])
def test_a_bad_value_is_refused_at_its_path(path, value, field):
    rule = edited(momentum(), path, value)
    if field is None:
        strategy_rule.check(rule)
    else:
        assert refused(rule) == field


@pytest.mark.parametrize("path", [
    "format", "schema_version", "name", "universe", "allocation", "rebalance", "universe.exchange",
    "parameters.top_n.type", "parameters.top_n.default", "parameters.top_n.minimum", "parameters.top_n.maximum",
    "signals.momentum.indicator", "signals.momentum.lookback", "allocation.if.id", "allocation.if.condition",
    "allocation.if.then", "allocation.if.else", f"{COND}.left", f"{COND}.op", f"{COND}.right",
    "allocation.if.then.select.rank_by", "allocation.if.then.select.order", "allocation.if.then.select.count",
    "allocation.if.then.select.weighting", f"{FIXED}.method", f"{FIXED}.children", f"{FIXED}.weights",
    f"{FIXED}.children[0].asset.symbol", "rebalance.frequency", "rebalance.on", "rebalance.execution",
])
def test_a_missing_field_is_refused_at_its_path(path):
    assert refused(without(momentum(), path)) == f"rule.{path}"


@pytest.mark.parametrize("rule", [None, [], "rule", 1])
def test_a_rule_that_is_no_object_is_refused(rule):
    assert refused(rule) == "rule"


def test_a_refusal_never_repeats_what_was_sent():
    with pytest.raises(ConfigError) as e:
        strategy_rule.check(edited(momentum(), "universe.exchange", "SECRET"))
    assert "SECRET" not in str(e.value)


def test_only_asset_children_share_by_inverse_volatility():
    rule = rotation()
    core = "allocation.if.else.weight.children[1].weight.children"
    strategy_rule.check(rule)
    assert refused(edited(rule, f"{core}[1]", cash(1))) == f"rule.{core}[1]"


def nested_ifs(depth):
    node = cash(0)
    for i in range(1, depth):
        node = {"if": {"id": f"n{i}", "condition": TRUE, "then": node, "else": cash(i)}}
    return node


def nested_nots(depth):
    cond = TRUE
    for _ in range(1, depth):
        cond = {"not": cond}
    return cond


def test_the_allocation_nests_eight_levels():
    strategy_rule.check(cash_rule(allocation=nested_ifs(8)))
    assert refused(cash_rule(allocation=nested_ifs(9))).startswith("rule.allocation.if")


def test_a_condition_nests_six_levels():
    def rule(depth):
        return cash_rule(allocation={"if": {"id": "a", "condition": nested_nots(depth), "then": cash(1), "else": cash(2)}})
    strategy_rule.check(rule(6))
    assert refused(rule(7)).startswith("rule.allocation.if.condition.not")


def test_a_filter_nests_six_levels():
    def rule(depth):
        return cash_rule(universe={"exchange": "NSE", "filters": [nested_nots(depth)]})
    strategy_rule.check(rule(6))
    assert refused(rule(7)).startswith("rule.universe.filters[0].not")


def test_the_allocation_holds_200_nodes():
    def rule(leaves):  # 1 root + 4 groups + leaves
        groups = [[cash(i) for i in range(g, leaves, 4)] for g in range(4)]
        kids = [{"weight": {"id": f"g{g}", "method": "equal", "children": c}} for g, c in enumerate(groups)]
        return cash_rule(allocation={"weight": {"id": "root", "method": "equal", "children": kids}})
    strategy_rule.check(rule(195))
    assert refused(rule(196)) == "rule.allocation"


def test_named_symbols_are_the_assets_and_the_conditions():
    assert strategy_rule.named_symbols(momentum()) == ["GOLDBEES", "NIFTYBEES"]
    assert strategy_rule.named_symbols(rotation()) == ["QQQ", "SPY", "TLT", "XLP"]
    filters = [{"compare": {"left": {"signal": "price"}, "op": "gt", "right": {"signal": "price", "symbol": "TCS"}}}]
    assert strategy_rule.named_symbols(edited(momentum(), "universe.filters", filters)) == ["GOLDBEES", "NIFTYBEES", "TCS"]


# --- parameter values ----------------------------------------------------------------------------

def test_parameters_take_their_defaults_and_what_was_sent():
    assert strategy_rule.parameter_values(momentum(), {}) == {
        "lookback_days": 126, "top_n": 10, "min_turnover": 50000000}
    got = strategy_rule.parameter_values(momentum(), {"top_n": 5.0, "min_turnover": 0.5})
    assert got == {"lookback_days": 126, "top_n": 5, "min_turnover": 0.5}
    assert isinstance(got["top_n"], int)
    assert strategy_rule.parameter_values(cash_rule(), {}) == {}


@pytest.mark.parametrize("value", [1, 30])
def test_a_parameter_may_sit_on_a_bound(value):
    assert strategy_rule.parameter_values(momentum(), {"top_n": value})["top_n"] == value


@pytest.mark.parametrize("sent,field", [
    ({"top_n": 0}, "parameters.top_n"),
    ({"top_n": 31}, "parameters.top_n"),
    ({"top_n": 2.5}, "parameters.top_n"),
    ({"top_n": "5"}, "parameters.top_n"),
    ({"top_n": True}, "parameters.top_n"),
    ({"top_n": None}, "parameters.top_n"),
    ({"min_turnover": float("nan")}, "parameters.min_turnover"),
    ({"other": 1}, "parameters.other"),
    ({"Other Key": 1}, "parameters.<unknown key>"),
    ([], "parameters"),
])
def test_a_parameter_outside_the_rule_is_refused(sent, field):
    with pytest.raises(ConfigError) as e:
        strategy_rule.parameter_values(momentum(), sent)
    assert e.value.field == field


def test_amount_reads_a_number_or_its_parameter():
    assert strategy_rule.amount(3, {}) == 3
    assert strategy_rule.amount(3.0, {}) == 3
    assert strategy_rule.amount({"param": "top_n"}, {"top_n": 7}) == 7
