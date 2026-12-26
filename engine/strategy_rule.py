"""Validation and traversal of strategy_rule version 1 documents."""

import re
from decimal import Decimal

from engine.calendar import default_registry
from engine.config_loader import ConfigError, is_number, param_name

ID = re.compile(r"[a-z][a-z0-9_]{0,39}")
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9&._-]{0,29}")
NAME = re.compile(r"[^\x00-\x1f\x7f]{1,120}")
INDICATORS = ("close", "sma", "ema", "total_return", "volatility", "average_turnover", "rsi", "drawdown")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday")
NODE_FIELDS = {
    "cash": (),
    "asset": ("symbol",),
    "if": ("condition", "then", "else"),
    "weight": ("method", "children"),
    "select": ("rank_by", "order", "count", "weighting"),
}


def fields(obj, path, required, optional=()):
    if not isinstance(obj, dict):
        raise ConfigError(path, "an object")
    prefix = path + "." if path else ""
    for key in required:
        if key not in obj:
            raise ConfigError(prefix + key, "a required field")
    for key in obj:
        if key not in required and key not in optional:
            if path.startswith("rule") and not _matches(ID, key):
                raise ConfigError(path, "only known fields")
            raise ConfigError(prefix + param_name(key), "a known field")


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value)


def _symbol(value, path):
    if not _matches(SYMBOL, value):
        raise ConfigError(path, "a symbol of up to 30 characters")


def _choice(value, path, choices):
    if value not in choices:
        raise ConfigError(path, "one of " + ", ".join(choices))


def _array(value, path, low, high):
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise ConfigError(path, f"an array of {low} to {high} items")


def number(value, path, integer=False):
    if isinstance(value, int) and abs(value) >= 10 ** 40:  # one too large for a float breaks is_number
        raise ConfigError(path, "a number of at most 40 characters")
    if not is_number(value) or (integer and int(value) != value):
        raise ConfigError(path, "a whole number" if integer else "a number")
    return int(value) if integer else value


def _description(obj, path, limit):
    if "description" in obj:
        text = obj["description"]
        if not isinstance(text, str) or not 1 <= len(text) <= limit:
            raise ConfigError(path + ".description", f"a string of 1 to {limit} characters")


def _definitions(rule, key, limit):
    items = rule.get(key, {})
    path = "rule." + key
    if not isinstance(items, dict) or len(items) > limit:
        raise ConfigError(path, f"an object of up to {limit} definitions")
    for name, item in items.items():
        if not _matches(ID, name):
            raise ConfigError(path, "valid ids")
        yield item, f"{path}.{name}"


def _parameter(value, definition, path):
    value = number(value, path, definition["type"] == "integer")
    if not definition["minimum"] <= value <= definition["maximum"]:
        raise ConfigError(path, "a value within the parameter's bounds")
    return value


def parameter_values(rule, sent):
    definitions = rule.get("parameters", {})
    fields(sent, "parameters", (), definitions)
    return {name: _parameter(sent.get(name, spec["default"]), spec, "parameters." + name)
            for name, spec in definitions.items()}


def _reference(name, path, definitions):
    if not _matches(ID, name) or name not in definitions:
        raise ConfigError(path, "a defined id")
    return definitions[name]


def _amount(value, path, rule, limit):
    if isinstance(value, dict):
        fields(value, path, ("param",))
        spec = _reference(value["param"], path + ".param", rule.get("parameters", {}))
        if spec["type"] != "integer" or spec["minimum"] < 1 or spec["maximum"] > limit:
            raise ConfigError(path + ".param", f"an integer parameter bounded by 1 and {limit}")
    elif not 1 <= number(value, path, integer=True) <= limit:
        raise ConfigError(path, f"an integer from 1 to {limit}")


def amount(field, params):
    return int(params[field["param"]] if isinstance(field, dict) else field)


def _lookback(obj, path, rule, required):
    if required:
        _amount(obj.get("lookback"), path + ".lookback", rule, 1260)
    elif "lookback" in obj:
        raise ConfigError(path + ".lookback", "omit the lookback here")


def _variant(obj, path, choices):
    if not isinstance(obj, dict) or len(obj) != 1:
        raise ConfigError(path, "exactly one of " + ", ".join(choices))
    fields(obj, path, (), choices)
    return next(iter(obj.items()))


def _operand(obj, path, rule, candidate):
    if not isinstance(obj, dict) or set(obj) <= {"symbol"}:
        raise ConfigError(path, "a comparison operand")
    if "signal" in obj:
        fields(obj, path, ("signal",) if candidate else ("signal", "symbol"), ("symbol",))
        _reference(obj["signal"], path + ".signal", rule.get("signals", {}))
        if "symbol" in obj:
            _symbol(obj["symbol"], path + ".symbol")
    elif "value" in obj:
        fields(obj, path, ("value",))
        number(obj["value"], path + ".value")
    else:
        fields(obj, path, ("param",))
        _reference(obj["param"], path + ".param", rule.get("parameters", {}))


def _condition(obj, path, rule, candidate=False, depth=1):
    if depth > 6:
        raise ConfigError(path, "at most 6 levels of conditions")
    kind, body = _variant(obj, path, ("all", "any", "not", "compare"))
    path += "." + kind
    if kind == "compare":
        fields(body, path, ("left", "op", "right"))
        _operand(body["left"], path + ".left", rule, candidate)
        _choice(body["op"], path + ".op", ("gt", "gte", "lt", "lte"))
        _operand(body["right"], path + ".right", rule, candidate)
    elif kind == "not":
        _condition(body, path, rule, candidate, depth + 1)
    else:
        _array(body, path, 2, 20)
        for i, child in enumerate(body):
            _condition(child, f"{path}[{i}]", rule, candidate, depth + 1)


def check_universe(obj, path):
    fields(obj, path, ("exchange",), ("symbols",))
    if obj["exchange"] not in default_registry().codes:
        raise ConfigError(path + ".exchange", "a canonical exchange code")
    if "symbols" in obj:
        symbols = obj["symbols"]
        _array(symbols, path + ".symbols", 1, 500)
        for i, symbol in enumerate(symbols):
            _symbol(symbol, f"{path}.symbols[{i}]")
        if len(set(symbols)) != len(symbols):
            raise ConfigError(path + ".symbols", "distinct symbols")


def _universe(rule):
    obj = rule["universe"]
    if isinstance(obj, dict) and "filters" in obj:
        check_universe({k: v for k, v in obj.items() if k != "filters"}, "rule.universe")
        _array(obj["filters"], "rule.universe.filters", 1, 20)
        for i, cond in enumerate(obj["filters"]):
            _condition(cond, f"rule.universe.filters[{i}]", rule, candidate=True)
    else:
        check_universe(obj, "rule.universe")


def _weights(obj, path):
    weights = obj.get("weights")
    count = len(obj["children"])
    _array(weights, path, count, count)
    total = Decimal(0)
    for i, weight in enumerate(weights):
        field = f"{path}[{i}]"
        w = Decimal(str(number(weight, field)))
        if not 0 < w <= 1 or w % Decimal("0.000001"):
            raise ConfigError(field, "a positive multiple of one millionth, at most one")
        total += w
    if total != 1:
        raise ConfigError(path, "weights adding up to one")


def _children(kind, obj):
    if kind == "if":
        yield "then", obj["then"]
        yield "else", obj["else"]
    elif kind == "weight":
        for i, child in enumerate(obj["children"]):
            yield f"children[{i}]", child


def _node(node, path, rule, seen, depth=1):
    if depth > 8:
        raise ConfigError(path, "at most 8 levels of allocation")
    if len(seen) >= 200:
        raise ConfigError("rule.allocation", "at most 200 nodes")
    kind, obj = _variant(node, path, NODE_FIELDS)
    path += "." + kind
    optional = {"weight": ("lookback", "weights"), "select": ("lookback",)}
    fields(obj, path, ("id", *NODE_FIELDS[kind]), optional.get(kind, ()))
    if not _matches(ID, obj["id"]) or obj["id"] in seen:
        raise ConfigError(path + ".id", "a unique node id")
    seen.add(obj["id"])
    if kind == "asset":
        _symbol(obj["symbol"], path + ".symbol")
    elif kind == "if":
        _condition(obj["condition"], path + ".condition", rule)
    elif kind == "weight":
        _choice(obj["method"], path + ".method", ("equal", "fixed", "inverse_volatility"))
        _array(obj["children"], path + ".children", 1, 50)
        _lookback(obj, path, rule, obj["method"] == "inverse_volatility")
        if obj["method"] == "fixed":
            _weights(obj, path + ".weights")
        elif "weights" in obj:
            raise ConfigError(path + ".weights", "omit weights except for fixed allocations")
    elif kind == "select":
        _reference(obj["rank_by"], path + ".rank_by", rule.get("signals", {}))
        _choice(obj["order"], path + ".order", ("ascending", "descending"))
        _amount(obj["count"], path + ".count", rule, 500)
        _choice(obj["weighting"], path + ".weighting", ("equal", "inverse_volatility"))
        _lookback(obj, path, rule, obj["weighting"] == "inverse_volatility")
    for key, child in _children(kind, obj):
        if obj.get("method") == "inverse_volatility" and (not isinstance(child, dict) or "asset" not in child):
            raise ConfigError(f"{path}.{key}", "an asset node")
        _node(child, f"{path}.{key}", rule, seen, depth + 1)


def check_rebalance(obj, path):
    fields(obj, path, ("frequency", "execution"), ("on",))
    freq = obj["frequency"]
    _choice(freq, path + ".frequency", ("daily", "weekly", "monthly", "quarterly"))
    _choice(obj["execution"], path + ".execution", ("close", "next_open"))
    if freq == "daily":
        if "on" in obj:
            raise ConfigError(path + ".on", "omit on for a daily rebalance")
    else:
        choices = WEEKDAYS if freq == "weekly" else ("first_trading_day", "last_trading_day")
        _choice(obj.get("on"), path + ".on", choices)


def check(rule):
    fields(rule, "rule", ("format", "schema_version", "name", "universe", "allocation", "rebalance"),
           ("description", "parameters", "signals"))
    if rule["format"] != "strategy_rule":
        raise ConfigError("rule.format", "strategy_rule")
    if number(rule["schema_version"], "rule.schema_version", integer=True) != 1:
        raise ConfigError("rule.schema_version", "version 1")
    if not _matches(NAME, rule["name"]):
        raise ConfigError("rule.name", "a name of 1 to 120 characters without control characters")
    _description(rule, "rule", 2000)
    for spec, path in _definitions(rule, "parameters", 50):
        fields(spec, path, ("type", "minimum", "maximum", "default"), ("description",))
        _choice(spec["type"], path + ".type", ("number", "integer"))
        for key in ("minimum", "maximum"):
            number(spec[key], path + "." + key, spec["type"] == "integer")
        if spec["minimum"] >= spec["maximum"]:
            raise ConfigError(path + ".minimum", "a minimum below the maximum")
        _parameter(spec["default"], spec, path + ".default")
        _description(spec, path, 500)
    for spec, path in _definitions(rule, "signals", 100):
        fields(spec, path, ("indicator",), ("lookback",))
        _choice(spec["indicator"], path + ".indicator", INDICATORS)
        _lookback(spec, path, rule, spec["indicator"] != "close")
    _universe(rule)
    _node(rule["allocation"], "rule.allocation", rule, set())
    check_rebalance(rule["rebalance"], "rule.rebalance")


def _walk(node):
    kind, obj = next(iter(node.items()))
    yield kind, obj
    for _, child in _children(kind, obj):
        yield from _walk(child)


def nodes(rule):
    """Allocation nodes in preorder, including both branches of every if."""
    yield from _walk(rule["allocation"])


def _operands(condition):
    kind, obj = next(iter(condition.items()))
    if kind == "compare":
        yield obj["left"]
        yield obj["right"]
    elif kind == "not":
        yield from _operands(obj)
    else:
        for child in obj:
            yield from _operands(child)


def operands(rule):
    for cond in rule["universe"].get("filters", []):
        yield from _operands(cond)
    for kind, obj in nodes(rule):
        if kind == "if":
            yield from _operands(obj["condition"])


def named_symbols(rule):
    symbols = {obj["symbol"] for kind, obj in nodes(rule) if kind == "asset"}
    symbols.update(op["symbol"] for op in operands(rule) if "symbol" in op)
    return sorted(symbols)
