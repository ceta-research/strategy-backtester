"""Evaluate one rebalance and record the allocation paths that gave each symbol weight."""

import operator
from dataclasses import dataclass

from engine.rule_signals import signal_column, volatility_column
from engine.strategy_rule import amount

COMPARE = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}


@dataclass
class Decision:
    weights: dict[str, float]
    nodes: dict[str, tuple[str, ...]]
    reached: tuple[str, ...]


def _value(operand, params, named, member):
    if "value" in operand:
        return operand["value"]
    if "param" in operand:
        return params[operand["param"]]
    row = named.get(operand["symbol"], {}) if "symbol" in operand else member
    return row.get(signal_column(operand["signal"]))


def _condition(condition, params, named, member=None):
    kind, body = next(iter(condition.items()))
    if kind == "compare":
        left = _value(body["left"], params, named, member)
        right = _value(body["right"], params, named, member)
        if left is None or right is None:
            return None
        return COMPARE[body["op"]](left, right)
    if kind == "not":
        result = _condition(body, params, named, member)
        return None if result is None else not result

    decisive = kind == "any"
    result = not decisive
    for part in body:
        value = _condition(part, params, named, member)
        if value is decisive:
            return decisive
        if value is None:
            result = None
    return result


def _factor(row, column):
    if column is None:
        return 1.0
    vol = row.get(column)
    return 1 / vol if vol and vol > 0 else 0.0


def _shares(items):
    total = sum(factor for _, factor in items)
    return [(item, factor / total) for item, factor in items if factor > 0]


def _select(node, params, members):
    rank = signal_column(node["rank_by"])
    direction = -1 if node["order"] == "descending" else 1
    vol = volatility_column(amount(node["lookback"], params)) if "lookback" in node else None
    ranked = []
    for symbol, row in members.items():
        score = row.get(rank)
        factor = _factor(row, vol)
        if score is not None and factor:
            ranked.append((direction * score, symbol, factor))
    ranked.sort()
    top = ranked[:amount(node["count"], params)]
    return _shares([(symbol, factor) for _, symbol, factor in top])


def _children(node, params, named):
    children = node["children"]
    if node["method"] == "fixed":
        return zip(children, node["weights"])
    if node["method"] == "equal":
        return [(child, 1 / len(children)) for child in children]
    vol = volatility_column(amount(node["lookback"], params))
    return _shares([(child, _factor(named.get(child["asset"]["symbol"], {}), vol)) for child in children])


def _screen(filters, params, members, named, rejected):
    if not filters:
        return members
    eligible = {}
    for symbol, row in members.items():
        for index, condition in enumerate(filters):
            passed = _condition(condition, params, named, row)
            if not passed:
                if rejected is not None:
                    rejected[symbol] = ("filter_unknown" if passed is None else "filter_failed", index)
                break
        else:
            eligible[symbol] = row
    return eligible


def decide(rule, params, members, named, *, rejected=None):
    """Return None for an undecided branch. Record the first unsuccessful filter per symbol in rejected,
    when supplied, even if the allocation never reaches a select.
    """
    weights, paths, reached = {}, {}, []
    eligible = _screen(rule["universe"].get("filters"), params, members, named, rejected)

    def assign(symbol, weight, path):
        weights[symbol] = weights.get(symbol, 0) + weight
        paths[symbol] = tuple(dict.fromkeys(paths[symbol] + path)) if symbol in paths else path

    def visit(node, weight, path):
        kind, body = next(iter(node.items()))
        reached.append(body["id"])
        path = (*path, body["id"])
        if kind == "asset":
            assign(body["symbol"], weight, path)
        elif kind == "if":
            result = _condition(body["condition"], params, named)
            if result is None:
                return False
            return visit(body["then" if result else "else"], weight, path)
        elif kind == "weight":
            for child, share in _children(body, params, named):
                if not visit(child, weight * share, path):
                    return False
        elif kind == "select":
            for symbol, share in _select(body, params, eligible):
                assign(symbol, weight * share, path)
        return True

    if visit(rule["allocation"], 1.0, ()):
        return Decision(weights, paths, tuple(reached))
    return None
