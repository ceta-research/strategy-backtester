"""One rebalance's target weights and the nodes behind them, from signals already computed."""

import pytest

from engine.rule_decision import decide
from engine.rule_signals import signal_column, volatility_column
from tests.rule_bars import cash_rule, momentum

SIGNALS = {"price": {"indicator": "close"}, "mom": {"indicator": "total_return", "lookback": 5}}


def columns(values):
    """{symbol: {signal id: value}} under the columns the signals are computed into."""
    return {s: {k if ":" in k else signal_column(k): v for k, v in row.items()} for s, row in values.items()}


def choose(rule, params, members, named):
    return decide(rule, params, columns(members), columns(named))


def rule(allocation, **changes):
    return cash_rule(allocation=allocation, signals=SIGNALS, **changes)


def asset(symbol, node_id=None):
    return {"asset": {"id": node_id or symbol.lower(), "symbol": symbol}}


def cash(node_id="cash"):
    return {"cash": {"id": node_id}}


def split(node_id, method, children, **more):
    return {"weight": {"id": node_id, "method": method, "children": children, **more}}


def pick(count=2, order="descending", weighting="equal", **more):
    return {"select": {"id": "pick", "rank_by": "mom", "order": order, "count": count, "weighting": weighting, **more}}


def branch(condition, then=None, other=None, node_id="check"):
    return {"if": {"id": node_id, "condition": condition, "then": then or asset("YES"), "else": other or asset("NO")}}


def compare(left, op, right):
    def operand(v):
        return v if isinstance(v, dict) else {"value": v}
    return {"compare": {"left": operand(left), "op": op, "right": operand(right)}}


def moms(**values):
    return {symbol: {"price": 100.0, "mom": v} for symbol, v in values.items()}


def weights(decision):
    return {k: pytest.approx(v) for k, v in decision.weights.items()}


def taken(condition, named=None, params=None):
    got = choose(rule(branch(condition)), params or {}, {}, named or {})
    return None if got is None else next(iter(got.weights))


# --- conditions ----------------------------------------------------------------------------------

@pytest.mark.parametrize("op,below,equal,above", [
    ("gt", "NO", "NO", "YES"), ("gte", "NO", "YES", "YES"), ("lt", "YES", "NO", "NO"), ("lte", "YES", "YES", "NO"),
])
def test_each_operator_on_both_sides_and_at_equality(op, below, equal, above):
    assert [taken(compare(v, op, 5)) for v in (4, 5, 6)] == [below, equal, above]


T, F = compare(1, "gt", 0), compare(0, "gt", 1)
UNKNOWN = compare({"signal": "mom", "symbol": "SPY"}, "gt", 0)


@pytest.mark.parametrize("condition,want", [
    ({"all": [T, T]}, "YES"), ({"all": [T, F]}, "NO"), ({"any": [F, T]}, "YES"), ({"any": [F, F]}, "NO"),
    ({"not": T}, "NO"), ({"not": F}, "YES"),
    # An unknown side decides nothing unless the other side already does.
    (UNKNOWN, None), ({"not": UNKNOWN}, None), ({"all": [T, UNKNOWN]}, None), ({"any": [F, UNKNOWN]}, None),
    ({"all": [UNKNOWN, F]}, "NO"), ({"any": [UNKNOWN, T]}, "YES"),
])
def test_conditions_with_an_unknown_part(condition, want):
    assert taken(condition, named={"SPY": {"mom": None}}) == want
    assert taken(condition, named={}) == want


def test_operands_read_signals_parameters_and_values():
    named = {"SPY": {"mom": 0.2, "price": 7.0}}
    assert taken(compare({"signal": "mom", "symbol": "SPY"}, "gt", {"param": "p"}), named, {"p": 0.1}) == "YES"
    assert taken(compare({"signal": "mom", "symbol": "SPY"}, "gt", {"param": "p"}), named, {"p": 0.3}) == "NO"
    assert taken(compare({"param": "p"}, "lt", {"signal": "price", "symbol": "SPY"}), named, {"p": 6}) == "YES"


def test_an_undecided_if_under_a_weight_leaves_the_whole_rebalance_undecided():
    unknown = branch(compare({"signal": "price", "symbol": "GONE"}, "gt", 1))
    tree = split("half", "fixed", [asset("AAA"), unknown], weights=[0.5, 0.5])
    assert choose(rule(tree), {}, {}, {"AAA": {"price": 2}}) is None


def test_a_branch_not_taken_may_be_undecidable():
    other = branch(UNKNOWN, node_id="inner")
    assert weights(choose(rule(branch(T, other=other)), {}, {}, {})) == {"YES": 1.0}
    assert choose(rule(branch(F, other=other)), {}, {}, {}) is None


# --- selection -----------------------------------------------------------------------------------

def test_selection_takes_the_top_or_the_bottom():
    members = moms(A=0.1, B=0.4, C=0.3, D=0.2)
    assert weights(choose(rule(pick(2)), {}, members, {})) == {"B": 0.5, "C": 0.5}
    assert weights(choose(rule(pick(2, "ascending")), {}, members, {})) == {"A": 0.5, "D": 0.5}


@pytest.mark.parametrize("order", ["ascending", "descending"])
def test_ties_go_to_the_first_symbols(order):
    members = moms(D=0.1, C=0.1, B=0.1, A=0.1)
    assert list(choose(rule(pick(2, order)), {}, members, {}).weights) == ["A", "B"]


def test_fewer_than_count_share_the_whole_weight_and_none_is_cash():
    assert weights(choose(rule(pick(5)), {}, moms(A=0.1, B=0.2, C=None), {})) == {"A": 0.5, "B": 0.5}
    got = choose(rule(pick(5)), {}, moms(A=None), {})
    assert got.weights == {} and got.nodes == {} and got.reached == ("pick",)


def test_count_reads_its_parameter():
    assert weights(choose(rule(pick({"param": "n"})), {"n": 1}, moms(A=0.1, B=0.2), {})) == {"B": 1.0}


def test_inverse_volatility_skips_before_it_counts():
    vol = volatility_column(21)
    members = {s: {"mom": m, vol: v} for s, m, v in [
        ("A", 0.9, None), ("B", 0.8, 0.0), ("C", 0.7, 0.1), ("D", 0.6, 0.3), ("E", 0.5, 0.2)]}
    got = choose(rule(pick(2, weighting="inverse_volatility", lookback=21)), {}, members, {})
    assert weights(got) == {"C": 0.75, "D": 0.25}


def test_filters_decide_who_may_be_selected():
    filters = [compare({"signal": "price"}, "gte", {"param": "floor"}),
               compare({"signal": "price"}, "lt", {"signal": "price", "symbol": "SPY"})]
    members = {"LOW": {"price": 9.0, "mom": 0.9}, "OK": {"price": 10.0, "mom": 0.1},
               "HIGH": {"price": 50.0, "mom": 0.9}, "BLANK": {"price": None, "mom": 0.9}}
    filtered = rule(pick(4), universe={"exchange": "NSE", "filters": filters})
    assert weights(choose(filtered, {"floor": 10}, members, {"SPY": {"price": 50.0}})) == {"OK": 1.0}
    assert choose(filtered, {"floor": 10}, members, {"SPY": {"price": None}}).weights == {}


# --- weights -------------------------------------------------------------------------------------

def test_equal_and_fixed_weights_scale_down_the_tree():
    tree = split("root", "fixed", [asset("A"), split("rest", "equal", [asset("B"), cash("c1")]), cash("c2")],
                 weights=[0.5, 0.3, 0.2])
    got = choose(rule(tree), {}, {}, {})
    assert weights(got) == {"A": 0.5, "B": 0.15}
    assert got.nodes == {"A": ("root", "a"), "B": ("root", "rest", "b")}
    assert got.reached == ("root", "a", "rest", "b", "c1", "c2")


def test_a_symbol_on_two_paths_adds_up_and_keeps_both():
    tree = split("root", "equal", [asset("B", "fixed_b"), pick(2)])
    got = choose(rule(tree), {}, moms(A=0.1, B=0.2), {})
    assert weights(got) == {"A": 0.25, "B": 0.75}
    assert got.nodes == {"A": ("root", "pick"), "B": ("root", "fixed_b", "pick")}


def test_inverse_volatility_children_share_by_reciprocal():
    vol = volatility_column(63)
    tree = split("core", "inverse_volatility", [asset("A"), asset("B"), asset("C")], lookback=63)
    named = {"A": {vol: 0.1}, "B": {vol: 0.4}, "C": {vol: None}}
    assert weights(choose(rule(tree), {}, {}, named)) == {"A": 0.8, "B": 0.2}
    assert choose(rule(tree), {}, {}, {"A": {vol: 0.0}}).weights == {}


def test_the_reached_nodes_name_the_branch_taken():
    good = {"NIFTYBEES": {"trend_fast": 2.0, "trend_slow": 1.0}}
    bad = {"NIFTYBEES": {"trend_fast": 1.0, "trend_slow": 2.0}}
    params = {"lookback_days": 126, "top_n": 1, "min_turnover": 5}
    members = {"TCS": {"avg_turnover": 9.0, "price": 30.0, "momentum": 0.2}}
    up, down = choose(momentum(), params, members, good), choose(momentum(), params, members, bad)
    assert (up.reached, weights(up), up.nodes) == (
        ("market_trend", "top_momentum"), {"TCS": 1.0}, {"TCS": ("market_trend", "top_momentum")})
    assert (down.reached, weights(down), down.nodes) == (
        ("market_trend", "defensive", "gold", "cash"), {"GOLDBEES": 0.6}, {"GOLDBEES": ("market_trend", "defensive", "gold")})
