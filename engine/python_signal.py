"""Package a Python signal and run it on an as-of snapshot.

Packaging and validation don't execute the source. Running an artifact executes
ordinary Python with the caller's permissions. Only run code you trust.
"""

import ast
import keyword
import sys
import traceback
from contextlib import contextmanager
from types import CodeType, FunctionType, ModuleType

from engine.signal_contract import (
    AsOfInputs, Observation, TargetWeight, build_snapshot, check_availability, validate_weights,
)

MAX_ERROR_LENGTH = 200
_MISSING = object()


def _one_line(text):
    first = (text[:MAX_ERROR_LENGTH].splitlines() or [""])[0]
    return "".join(c for c in first if c.isprintable())


class PackageError(ValueError):
    """Identify the field to fix without executing the package."""

    def __init__(self, field, message):
        self.field = field
        super().__init__(_one_line(message))


class SignalError(Exception):
    """The signal failed while loading, running or checking its targets."""


def package_strategy(source: str, entry_point: str = "signal") -> dict:
    artifact = {"version": 1, "entry_point": entry_point, "source": source}
    validate_package(artifact)
    return artifact


def validate_package(artifact: dict) -> CodeType:
    """Check the format and entry point without importing the user's module."""
    version = artifact.get("version") if isinstance(artifact, dict) else None
    if type(version) is not int or version != 1:
        raise PackageError("version", "Expected a strategy artifact with integer version 1")
    return compile_source(artifact.get("source"), artifact.get("entry_point"))


def compile_source(source: str, entry_point: str) -> CodeType:
    """Compile as well as parse to catch errors such as a top-level return."""
    if not isinstance(entry_point, str) or not entry_point.isidentifier() or keyword.iskeyword(entry_point):
        raise PackageError("entry_point", "entry_point must be a Python function name, e.g. 'signal'")
    if not isinstance(source, str):
        raise PackageError("source", "source must contain the Python file as a string")
    try:
        tree = ast.parse(source, filename="<strategy>")
        code = compile(tree, "<strategy>", "exec")
        _check_entry_point(tree, entry_point)
    except SyntaxError as exc:
        # The parser reports no location for a NUL byte.
        line = exc.lineno or source.partition("\0")[0].count("\n") + 1
        raise PackageError("source", f"line {line}: {type(exc).__name__}: {exc.msg}") from exc
    except UnicodeEncodeError as exc:
        line = source.count("\n", 0, exc.start) + 1
        raise PackageError("source", f"line {line}: UnicodeEncodeError: {exc}") from exc
    except (ValueError, RecursionError, MemoryError, OverflowError) as exc:
        raise PackageError("source", str(exc) or type(exc).__name__) from exc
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


def _code_objects(code):
    # Generic functions can sit inside a compiler-generated scope for their type parameters.
    for item in code.co_consts:
        if isinstance(item, CodeType):
            yield item
            yield from _code_objects(item)


def _failure(exc, line):
    for frame, at in traceback.walk_tb(exc.__traceback__):
        if frame.f_code.co_filename == "<strategy>":
            line = at
    reason = f"line {line}: {type(exc).__name__}"
    try:
        message = str(exc)
    except KeyboardInterrupt:
        raise
    except BaseException:
        message = ""
    return SignalError(_one_line(f"{reason}: {message}" if message else reason))


@contextmanager
def _loaded(code, entry_point):
    """Keep the module registered for dataclasses and other annotation lookups."""
    module = ModuleType("strategy")
    previous = sys.modules.get("strategy", _MISSING)
    sys.modules["strategy"] = module
    line = 1
    try:
        exec(code, vars(module))
        expected = next(c for c in _code_objects(code) if c.co_qualname == entry_point)
        line = expected.co_firstlineno
        function = vars(module).get(entry_point)
        if not isinstance(function, FunctionType) or function.__code__ is not expected:
            raise ValueError(f"Entry point {entry_point!r} was replaced while loading the module")
        yield function
    except KeyboardInterrupt:
        raise
    except BaseException as exc:
        raise _failure(exc, line) from exc
    finally:
        if previous is _MISSING:
            sys.modules.pop("strategy", None)
        else:
            sys.modules["strategy"] = previous


def load(code: CodeType, entry_point: str) -> FunctionType:
    """Surface import and binding errors before fetching data."""
    with _loaded(code, entry_point) as function:
        return function


def call(code: CodeType, entry_point: str, inputs: AsOfInputs) -> list[TargetWeight]:
    """Start each decision with fresh module globals."""
    with _loaded(code, entry_point) as function:
        targets = function(inputs)
        validate_weights(targets)
        check_availability(targets, {row.instrument for row in inputs.observations})
        return targets


def run_signal(artifact: dict, data: dict) -> list[TargetWeight]:
    """Run trusted source on one snapshot and check its actual return value."""
    code = validate_package(artifact)
    inputs = build_snapshot(data)
    name = artifact["entry_point"]
    try:
        return call(code, name, inputs)
    except SignalError as exc:
        raise ValueError(f"Failed to run {name}: {exc}") from exc
