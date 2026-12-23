"""Package a Python signal and run it locally on an as-of snapshot.

Packaging and validation don't execute the source. Running an artifact executes
ordinary Python with the caller's permissions. Only run code you trust.
"""

import ast
import keyword
from types import CodeType

from engine.signal_contract import (
    AsOfInputs, Observation, TargetWeight, build_snapshot, check_availability, validate_weights,
)

__all__ = ["AsOfInputs", "Observation", "TargetWeight", "package_strategy", "run_signal", "validate_package"]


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


def run_signal(artifact: dict, data: dict) -> list[TargetWeight]:
    """Run trusted source in a fresh namespace and check its actual return value."""
    code = validate_package(artifact)
    inputs = build_snapshot(data)
    name = artifact["entry_point"]
    namespace = {"__name__": "strategy"}
    try:
        exec(code, namespace)
        targets = namespace[name](inputs)
    except Exception as exc:
        raise ValueError(f"Failed to run {name}: {type(exc).__name__}: {exc}") from exc
    validate_weights(targets)
    check_availability(targets, {row.instrument for row in inputs.observations})
    return targets
