"""A user's Python file loaded and called once: what it gets, and which line a failure names."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from engine import python_signal
from engine.python_signal import SignalError
from engine.signal_contract import AsOfInputs, Observation, TargetWeight

INPUTS = AsOfInputs(100, (Observation("US:AAA", 90, 10.0), Observation("US:BBB", 100, 20.0)))
IMPORTS = "from engine.signal_contract import AsOfInputs, TargetWeight\n"


def call(source, inputs=INPUTS, name="signal"):
    return python_signal.call(python_signal.compile_source(source, name), name, inputs)


def failure(source):
    with pytest.raises(SignalError) as e:
        call(source)
    return str(e.value)


def refusal(source, name="signal"):
    with pytest.raises(python_signal.PackageError) as e:
        python_signal.compile_source(source, name)
    return e.value


def test_the_function_gets_the_inputs_and_its_weights_come_back():
    source = IMPORTS + "def pick(inputs):\n    return [TargetWeight(o.instrument, o.value / 40) for o in inputs.observations]\n"
    assert call(source, name="pick") == [TargetWeight("US:AAA", 0.25), TargetWeight("US:BBB", 0.5)]


# --- what can't be compiled ----------------------------------------------------------------------

@pytest.mark.parametrize("source,line,kind", [
    ("import math\n\ndef signal(inputs):\n    return [\n", 4, "SyntaxError"),
    ("def signal(inputs):\nreturn []\n", 2, "IndentationError"),
    ("def signal(inputs):\n    if inputs:\n\treturn []\n", 3, "TabError"),
    ("x = 1\nreturn x\ndef signal(inputs): return []\n", 2, "SyntaxError"),  # found by compile, not by the parser
])
def test_a_syntax_error_names_its_line_and_type(source, line, kind):
    error = refusal(source)
    assert error.field == "source"
    assert str(error).startswith(f"line {line}: {kind}: ")


@pytest.mark.parametrize("source", [
    "def signal(inputs): return []\0",
    "x = " + "-" * 200_000 + "1\ndef signal(inputs): return []\n",
    "x = 1" + " + 1" * 20_000 + "\ndef signal(inputs): return []\n",
    "x = '\ud800'\ndef signal(inputs): return []\n",
], ids=["nul", "nested", "long", "surrogate"])
def test_a_source_python_cant_read_is_refused(source):
    assert refusal(source).field == "source"


def test_a_missing_function_and_a_bad_name_name_their_field():
    assert refusal("def other(inputs): return []").field == "source"
    assert refusal("def signal(inputs): return []", "not a name").field == "entry_point"


# --- what fails while it runs --------------------------------------------------------------------

def test_a_failed_import_names_its_line_and_type():
    source = "import math\n\nimport no_such_module\n\ndef signal(inputs): return []\n"
    assert failure(source) == "line 3: ModuleNotFoundError: No module named 'no_such_module'"
    with pytest.raises(SignalError, match="^line 3: ModuleNotFoundError"):
        python_signal.load(python_signal.compile_source(source, "signal"), "signal")


def test_an_error_in_the_function_names_its_line():
    assert failure("def signal(inputs):\n    x = 0\n    return 1 / x\n") == "line 3: ZeroDivisionError: division by zero"


def test_an_error_in_a_helper_names_the_helpers_line():
    assert failure("def ratio(x):\n    return 1 / x\n\ndef signal(inputs):\n    return ratio(0)\n").startswith("line 2: ")


def test_an_error_inside_a_library_names_the_line_that_called_it():
    source = "import json\n\ndef signal(inputs):\n    text = '{'\n    return json.loads(text)\n"
    assert failure(source).startswith("line 5: JSONDecodeError: ")


def test_a_syntax_error_in_text_the_file_evaluates_names_the_files_line():
    assert failure("def signal(inputs):\n    pass\n    return eval('\\n\\n\\n1 +')\n").startswith("line 3: SyntaxError: ")


@pytest.mark.parametrize("code", ["0", "", "'bye'"])
def test_leaving_the_process_is_a_failure(code):
    assert failure(f"import sys\ndef signal(inputs):\n    sys.exit({code})\n").startswith("line 3: SystemExit")
    with pytest.raises(SignalError, match="^line 2: SystemExit"):
        call("import sys\nsys.exit(0)\ndef signal(inputs): return []\n")


def test_an_error_outside_exception_is_a_failure():
    source = "class Stop(BaseException): pass\n\ndef signal(inputs):\n    raise Stop('enough')\n"
    assert failure(source) == "line 4: Stop: enough"


def test_a_users_own_interrupt_still_stops_the_run():
    with pytest.raises(KeyboardInterrupt):
        call("def signal(inputs):\n    raise KeyboardInterrupt\n")


def test_an_error_that_cant_be_printed_still_names_its_line():
    source = "class Odd(Exception):\n    def __str__(self): raise ValueError\n\ndef signal(inputs):\n    raise Odd\n"
    assert failure(source).startswith("line 5: Odd")


def test_the_text_is_one_short_line():
    text = failure("def signal(inputs):\n    raise ValueError('first\\nsecond' + 'x' * 10_000)\n")
    assert text == "line 2: ValueError: first"
    assert len(failure("def signal(inputs):\n    raise ValueError('y' * 10_000)\n")) <= 200
    assert failure("def signal(inputs):\n    raise ValueError('a\\x1b[31m\\rb')\n").isprintable()


@pytest.mark.parametrize("returned,words", [
    ("None", "list[TargetWeight]"),
    ("[TargetWeight('US:AAA', 2)]", "between 0 and 1"),
    ("[TargetWeight('US:CCC', 1)]", "US:CCC"),
    ("[TargetWeight('US:AAA', 0.7), TargetWeight('US:BBB', 0.4)]", "at most 1"),
])
def test_a_bad_return_value_names_the_functions_line(returned, words):
    text = failure(IMPORTS + f"\ndef signal(inputs):\n    x = 1\n    return {returned}\n")
    assert text.startswith("line 3: ") and words in text


def test_a_function_replaced_while_the_file_loads_is_refused():
    """The standard library has a module named signal, whose star import brings a function named signal."""
    source = "def signal(inputs):\n    return []\n\nfrom signal import *\n"
    assert failure(source).startswith("line 1: ") and "signal" in failure(source)
    with pytest.raises(SignalError):
        python_signal.load(python_signal.compile_source(source, "signal"), "signal")


# --- the module the code runs in -----------------------------------------------------------------

def test_a_dataclass_with_postponed_annotations_works():
    source = ("from __future__ import annotations\nfrom dataclasses import dataclass\n" + IMPORTS
              + "@dataclass\nclass Pick:\n    name: str\n\ndef signal(inputs):\n"
                "    @dataclass\n    class Late:\n        weight: float\n"
                "    return [TargetWeight(Pick('US:AAA').name, Late(0.5).weight)]\n")
    assert call(source) == [TargetWeight("US:AAA", 0.5)]


def test_no_state_is_left_behind():
    code = python_signal.compile_source(IMPORTS + "seen = []\ndef signal(inputs):\n    seen.append(1)\n"
                                        "    return [TargetWeight('US:AAA', 1 / len(seen))]\n", "signal")
    before = sys.modules.get("strategy")
    assert [python_signal.call(code, "signal", INPUTS) for _ in range(2)] == [[TargetWeight("US:AAA", 1.0)]] * 2
    assert sys.modules.get("strategy") is before
    with pytest.raises(SignalError):
        call("raise ValueError\ndef signal(inputs): return []\n")
    assert sys.modules.get("strategy") is before


def test_the_local_tool_names_the_line_too():
    artifact = python_signal.package_strategy("def signal(inputs):\n    return 1 / 0\n")
    with pytest.raises(ValueError, match="signal.*line 2: ZeroDivisionError"):
        python_signal.run_signal(artifact, {"as_of_epoch": 1, "observations": []})


def test_the_local_tool_needs_the_standard_library_alone():
    root = Path(__file__).resolve().parents[1]
    example = root / "templates" / "python_signal"
    packed = python_signal.package_strategy((example / "signal.py").read_text())
    got = subprocess.run([sys.executable, "-S", "scripts/run_signal.py", "run", "/dev/stdin", str(example / "inputs.json")],
                         input=json.dumps(packed), cwd=root, capture_output=True, text=True)
    assert got.returncode == 0, got.stderr
    assert len(json.loads(got.stdout)["target_weights"]) == 2
