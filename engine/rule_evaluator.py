"""Evaluate a declarative allocation rule at one exchange session's close.

Each decision has an `if` comparison and two children, `then` and `else`.
A child can be another decision or a list of targets. See templates/rules/.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass

from engine.calendar import get_calendar
from engine.signal_contract import (
    Observation, TargetWeight, build_snapshot, check_availability, is_finite_number, validate_weights,
)


_COMPARISONS = {
    "<": operator.lt, "<=": operator.le, "==": operator.eq,
    "!=": operator.ne, ">=": operator.ge, ">": operator.gt,
}


@dataclass(frozen=True)
class Branch:
    path: str
    observation: Observation
    op: str
    threshold: float
    taken: str


@dataclass(frozen=True)
class RuleEvaluation:
    as_of_epoch: int
    target_weights: tuple[TargetWeight, ...]
    trace: tuple[Branch, ...]


@dataclass(frozen=True)
class _Decision:
    instrument: str
    op: str
    threshold: float
    then: _Decision | list[TargetWeight]
    otherwise: _Decision | list[TargetWeight]


def _parse_rule(node, path: str, depth: int = 0) -> _Decision | list[TargetWeight]:
    """Check both branches without requiring observations for unused instruments."""
    if isinstance(node, list):
        targets = []
        for index, row in enumerate(node):
            if not isinstance(row, dict) or row.keys() != {"instrument", "weight"}:
                raise ValueError(f"{path}[{index}] must contain instrument and weight")
            targets.append(TargetWeight(row["instrument"], row["weight"]))
        try:
            validate_weights(targets)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc
        return targets

    if not isinstance(node, dict) or node.keys() != {"if", "then", "else"}:
        raise ValueError(f"{path} must contain if, then and else or be a target list")
    if depth >= 64:
        raise ValueError("A rule may nest at most 64 decisions")
    condition = node["if"]
    if not isinstance(condition, dict) or condition.keys() != {"instrument", "op", "threshold"}:
        raise ValueError(f"{path}.if must contain instrument, op and threshold")
    instrument, op, threshold = condition["instrument"], condition["op"], condition["threshold"]
    if not isinstance(instrument, str) or not instrument.strip():
        raise ValueError(f"{path}.if.instrument must be a nonempty string")
    if not isinstance(op, str) or op not in _COMPARISONS:
        raise ValueError(f"{path}.if.op must be one of {', '.join(_COMPARISONS)}")
    if not is_finite_number(threshold):
        raise ValueError(f"{path}.if.threshold must be a finite number")
    return _Decision(
        instrument, op, threshold,
        _parse_rule(node["then"], f"{path}.then", depth + 1),
        _parse_rule(node["else"], f"{path}.else", depth + 1),
    )


def evaluate_rule(
    rule: dict | list, *, exchange: str, session_date: str, observations: list[dict],
) -> RuleEvaluation:
    """Resolve the close in exchange-local time and trace only the decisions taken."""
    close = get_calendar(exchange).session_close_epoch(session_date)
    if close is None:
        raise ValueError(f"{exchange} has no market close on {session_date}")
    inputs = build_snapshot({"as_of_epoch": close, "observations": observations})
    visible = {row.instrument: row for row in inputs.observations}
    path = "root"
    node = _parse_rule(rule, path)
    trace = []
    while isinstance(node, _Decision):
        observation = visible.get(node.instrument)
        if observation is None:
            raise ValueError(f"{path}.if: no observation for {node.instrument} at or before the close")
        matched = _COMPARISONS[node.op](observation.value, node.threshold)
        taken = "then" if matched else "else"
        trace.append(Branch(path, observation, node.op, node.threshold, taken))
        path += f".{taken}"
        node = node.then if matched else node.otherwise

    check_availability(node, visible, path=path)
    return RuleEvaluation(close, tuple(sorted(node, key=lambda t: t.instrument)), tuple(trace))
