"""Package a Python signal and run it locally on an as-of snapshot.

Packaging and validation don't execute the source. Running an artifact executes
ordinary Python with the caller's permissions. Only run code you trust.
"""

import ast
import keyword
import math
from dataclasses import dataclass
from types import CodeType


@dataclass(frozen=True)
class Observation:
    instrument: str
    available_epoch: int
    value: float


@dataclass(frozen=True)
class AsOfInputs:
    as_of_epoch: int
    observations: tuple[Observation, ...]


@dataclass(frozen=True)
class TargetWeight:
    instrument: str
    weight: float


def package_strategy(source: str, entry_point: str = "signal") -> dict:
    artifact = {"version": 1, "entry_point": entry_point, "source": source}
    validate_package(artifact)
    return artifact


def validate_package(artifact: dict) -> CodeType:
    """Check the format and entry point without importing the user's module."""
    version = artifact.get("version") if isinstance(artifact, dict) else None
    if type(version) is not int or version != 1:
        raise ValueError("Expected a strategy artifact with integer version 1")
    name = artifact.get("entry_point")
    if not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name):
        raise ValueError("entry_point must be a Python function name, e.g. 'signal'")
    source = artifact.get("source")
    if not isinstance(source, str):
        raise ValueError("source must contain the Python file as a string")
    try:
        tree = ast.parse(source, filename="<strategy>")
        code = compile(tree, "<strategy>", "exec")
    except SyntaxError as exc:
        raise ValueError(f"Invalid Python on line {exc.lineno}: {exc.msg}") from exc

    _check_entry_point(tree, name)
    return code


def _scope_nodes(node: ast.AST):
    """Walk one scope so a helper's local assignments and yields stay local."""
    for child in ast.iter_child_nodes(node):
        yield child
        if not isinstance(child, (
            ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
            ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
        )):
            yield from _scope_nodes(child)


def _binds_name(node: ast.AST, name: str) -> bool:
    if isinstance(node, ast.Name):
        return node.id == name and isinstance(node.ctx, (ast.Store, ast.Del))
    if isinstance(node, ast.alias):
        return (node.asname or node.name.split(".")[0]) == name
    # Exception aliases and pattern captures store identifiers as strings.
    if isinstance(node, ast.MatchMapping):
        return node.rest == name
    if isinstance(node, (
        ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
        ast.ExceptHandler, ast.MatchAs, ast.MatchStar,
    )):
        return node.name == name
    return False


def _check_entry_point(tree: ast.Module, name: str) -> None:
    expected = f"def {name}(inputs: AsOfInputs) -> list[TargetWeight]:"
    bindings = [node for node in _scope_nodes(tree) if _binds_name(node, name)]
    if (len(bindings) != 1 or not isinstance(bindings[0], ast.FunctionDef)
            or bindings[0] not in tree.body):
        raise ValueError(f"Define {name!r} once as a synchronous top-level function: {expected}")
    func = bindings[0]
    if func.decorator_list:
        raise ValueError(f"Remove decorators from the entry point: {expected}")
    if any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in _scope_nodes(func)):
        raise ValueError(f"Return a list instead of yielding targets: {expected}")
    args = func.args
    positional = args.posonlyargs + args.args
    if len(positional) != 1 or args.vararg or args.kwarg or args.kwonlyargs:
        raise ValueError(f"Entry point {name!r} must take one positional argument: {expected}")
    for hint, required in ((positional[0].annotation, "AsOfInputs"), (func.returns, "list[TargetWeight]")):
        if hint is None:
            continue
        annotation = hint.value if isinstance(hint, ast.Constant) else ast.unparse(hint)
        if annotation != required:
            raise ValueError(f"Incompatible type annotation {annotation!r}. Use {expected}")


def _finite_number(value) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _snapshot(data: dict) -> AsOfInputs:
    if not isinstance(data, dict) or type(data.get("as_of_epoch")) is not int:
        raise ValueError("as_of_epoch must be an integer Unix timestamp in seconds")
    cutoff = data["as_of_epoch"]
    if not isinstance(data.get("observations"), list):
        raise ValueError("observations must be a list")
    latest = {}
    seen = set()
    for index, row in enumerate(data["observations"]):
        field = f"observations[{index}]"
        if not isinstance(row, dict) or type(row.get("available_epoch")) is not int:
            raise ValueError(f"{field}.available_epoch must be an integer Unix timestamp in seconds")
        available = row["available_epoch"]
        if available > cutoff:
            continue
        instrument = row.get("instrument")
        if not isinstance(instrument, str) or not instrument.strip():
            raise ValueError(f"{field}.instrument must be a nonempty string")
        if not _finite_number(row.get("value")):
            raise ValueError(f"{field}.value must be a finite number")
        key = (instrument, available)
        if key in seen:
            raise ValueError(f"{field} duplicates {instrument} at available_epoch {available}")
        seen.add(key)
        if instrument not in latest or available > latest[instrument].available_epoch:
            latest[instrument] = Observation(instrument, available, row["value"])
    return AsOfInputs(cutoff, tuple(latest[key] for key in sorted(latest)))


def _check_targets(targets, inputs: AsOfInputs) -> None:
    if not isinstance(targets, list):
        raise ValueError("Expected a list[TargetWeight], e.g. return [] for cash")
    available = {row.instrument for row in inputs.observations}
    seen = set()
    for index, target in enumerate(targets):
        if not isinstance(target, TargetWeight):
            raise ValueError(f"targets[{index}] must be a TargetWeight(instrument, weight)")
        if not isinstance(target.instrument, str) or target.instrument not in available:
            raise ValueError(f"targets[{index}].instrument {target.instrument!r} isn't in the as-of inputs")
        if target.instrument in seen:
            raise ValueError(f"Duplicate target for {target.instrument}")
        seen.add(target.instrument)
        if not _finite_number(target.weight) or not 0 <= target.weight <= 1:
            raise ValueError(f"targets[{index}].weight must be a finite number between 0 and 1")
    if math.fsum(target.weight for target in targets) > 1 + 1e-12:
        raise ValueError("Total target weight must be at most 1")


def run_signal(artifact: dict, data: dict) -> list[TargetWeight]:
    """Run trusted source in a fresh namespace and check its actual return value."""
    code = validate_package(artifact)
    inputs = _snapshot(data)
    name = artifact["entry_point"]
    namespace = {"__name__": "strategy"}
    try:
        exec(code, namespace)
        targets = namespace[name](inputs)
    except Exception as exc:
        raise ValueError(f"Failed to run {name}: {type(exc).__name__}: {exc}") from exc
    _check_targets(targets, inputs)
    return targets
