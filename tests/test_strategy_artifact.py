"""Offline contract tests for user-authored Python signals."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.strategy_artifact import TargetWeight, package_strategy, run_signal, validate_package


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "templates" / "python_signal"
INPUTS = json.loads((EXAMPLE / "inputs.json").read_text())
IMPORTS = "from scripts.strategy_artifact import AsOfInputs, Observation, TargetWeight\n"


def cli(*args):
    """-S hides installed packages: the tool needs the standard library alone."""
    return subprocess.run([sys.executable, "-S", "scripts/run_signal.py", *args], cwd=ROOT,
                          text=True, capture_output=True)


def test_documented_example_round_trip(tmp_path):
    artifact = tmp_path / "strategy.json"
    packed = cli("pack", EXAMPLE / "signal.py", artifact)
    assert packed.returncode == 0, packed.stderr
    checked = cli("validate", artifact)
    assert checked.returncode == 0, checked.stderr
    assert "signal" in checked.stdout
    result = cli("run", artifact, EXAMPLE / "inputs.json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "as_of_epoch": 1704204000,
        "target_weights": [
            {"instrument": "US:AAA", "weight": 0.5},
            {"instrument": "US:BBB", "weight": 0.5},
        ],
    }


def test_pack_embeds_the_selected_function_and_keeps_stdout_as_json(tmp_path):
    source = tmp_path / "mine.py"
    source.write_text(IMPORTS + """
def choose(inputs):
    print("author log")
    return [TargetWeight("US:BBB", 0.25)]
""")
    artifact = tmp_path / "mine.json"
    result = cli("pack", source, artifact, "--entry-point", "choose")
    assert result.returncode == 0, result.stderr
    source.write_text("raise RuntimeError('source changed')")
    result = cli("run", artifact, EXAMPLE / "inputs.json")
    assert result.returncode == 0, result.stderr
    assert "author log" in result.stderr
    assert json.loads(result.stdout)["target_weights"] == [{"instrument": "US:BBB", "weight": 0.25}]


def test_pack_wont_overwrite_an_existing_file(tmp_path):
    artifact = tmp_path / "existing.json"
    artifact.write_text("original")
    result = cli("pack", EXAMPLE / "signal.py", artifact)
    assert result.returncode == 2
    assert artifact.read_text() == "original"


def test_repeated_runs_start_with_fresh_module_state():
    artifact = package_strategy(IMPORTS + """
targets = []
def signal(inputs):
    targets.append(TargetWeight("US:AAA", 1.0))
    return targets
""")
    for _ in range(2):
        assert run_signal(artifact, INPUTS) == [TargetWeight("US:AAA", 1.0)]


def test_author_gets_typed_latest_observations_in_instrument_order():
    artifact = package_strategy(IMPORTS + """
def signal(inputs):
    assert isinstance(inputs, AsOfInputs)
    assert inputs.as_of_epoch == 10
    assert inputs.observations == (Observation("A", 10, 4), Observation("B", 8, 3))
    return [TargetWeight(row.instrument, row.value / 10) for row in inputs.observations]
""")
    rows = [
        {"instrument": "B", "available_epoch": 8, "value": 3},
        {"instrument": "A", "available_epoch": 11, "value": 9},
        {"instrument": "A", "available_epoch": 10, "value": 4},
        {"instrument": "A", "available_epoch": 7, "value": 1},
        {"instrument": "C", "available_epoch": 12, "value": 2},
    ]
    for observations in (rows, rows[::-1]):
        result = run_signal(artifact, {"as_of_epoch": 10, "observations": observations})
        assert result == [TargetWeight("A", 0.4), TargetWeight("B", 0.3)]


def test_offline_history_keeps_the_last_64_visible_values_per_instrument():
    artifact = package_strategy(IMPORTS + """
def signal(inputs):
    a, b = inputs.observations
    assert a == Observation("A", 70, 140)
    assert [point.available_epoch for point in a.history] == list(range(7, 71))
    assert [point.value for point in a.history] == list(range(14, 141, 2))
    assert [(point.available_epoch, point.value) for point in b.history] == [(12, -1)]
    return [TargetWeight(a.instrument, a.history[0].value / a.value)]
""")
    rows = [{"instrument": "A", "available_epoch": at, "value": 2 * at} for at in range(72, 0, -1)]
    rows.append({"instrument": "B", "available_epoch": 12, "value": -1})
    assert run_signal(artifact, {"as_of_epoch": 70, "observations": rows}) == [TargetWeight("A", 0.1)]


def test_example_changes_only_when_scores_become_available():
    artifact = package_strategy((EXAMPLE / "signal.py").read_text())
    assert run_signal(artifact, dict(INPUTS, as_of_epoch=1704202999)) == []
    assert run_signal(artifact, dict(INPUTS, as_of_epoch=1704203999)) == [TargetWeight("US:AAA", 1.0)]
    assert run_signal(artifact, dict(INPUTS, as_of_epoch=1704204001)) == [
        TargetWeight(f"US:{symbol}", 1 / 3) for symbol in ("AAA", "BBB", "CCC")
    ]


def test_nested_generator_and_local_names_dont_change_the_entry_point():
    artifact = package_strategy(IMPORTS + """
labels = [signal.upper() for signal in ("aaa", "bbb")]
def signal(inputs: "AsOfInputs") -> "list[TargetWeight]":
    def choose():
        for signal in inputs.observations:
            yield TargetWeight(signal.instrument, 0.25)
    return list(choose())
""")
    assert run_signal(artifact, INPUTS) == [TargetWeight("US:AAA", 0.25), TargetWeight("US:BBB", 0.25)]


def test_package_checks_dont_execute_module_or_function():
    artifact = package_strategy("raise RuntimeError('module loaded')\ndef signal(inputs): return []")
    validate_package(artifact)
    with pytest.raises(ValueError, match="signal.*RuntimeError.*module loaded"):
        run_signal(artifact, INPUTS)


def test_incompatible_entry_point_fails_before_writing_or_executing(tmp_path):
    source = tmp_path / "wrong.py"
    source.write_text("raise RuntimeError('executed')\ndef choose(inputs, extra): return []")
    artifact = tmp_path / "wrong.json"
    packed = cli("pack", source, artifact, "--entry-point", "choose")
    assert not artifact.exists()
    artifact.write_text(json.dumps({"version": 1, "entry_point": "choose", "source": source.read_text()}))
    for result in (packed, cli("validate", artifact), cli("run", artifact, EXAMPLE / "inputs.json")):
        assert result.returncode == 2
        assert "def choose(inputs: AsOfInputs) -> list[TargetWeight]" in result.stderr
        assert "executed" not in result.stderr
        assert "Traceback" not in result.stderr


@pytest.mark.parametrize("source", [
    "def other(inputs): return []",
    "signal = 123",
    "def signal(inputs): return []\nsignal = 123",
    "def signal(inputs): return []\nasync def signal(inputs): return []",
    "def signal(inputs): return []\nfrom math import sqrt as signal",
    "def signal(inputs): return []\ntry: raise ValueError\nexcept ValueError as signal: pass",
    "def signal(inputs): return []\nmatch 1:\n    case signal: pass",
    "def signal(inputs): return []\nmatch []:\n    case [*signal]: pass",
    "def signal(inputs): return []\nmatch {}:\n    case {**signal}: pass",
    "async def signal(inputs): return []",
    "def signal(): return []",
    "def signal(*, inputs): return []",
    "def signal(inputs, *, other): return []",
    "def signal(*args): return []",
    "def signal(inputs, **kwargs): return []",
    "def signal(inputs): yield 0",
    "@staticmethod\ndef signal(inputs): return []",
    "def signal(inputs: str): return []",
    "def signal(inputs) -> dict: return {}",
])
def test_bad_entry_point_explains_the_contract(source):
    with pytest.raises(ValueError, match=r"def signal\(inputs: AsOfInputs\) -> list\[TargetWeight\]"):
        package_strategy(source)


@pytest.mark.parametrize("field, value, reason", [
    ("version", True, "version 1"),
    ("version", 2, "version 1"),
    ("entry_point", "module.signal", "function name"),
    ("entry_point", "class", "function name"),
    ("source", None, "source"),
    ("source", "def signal(:", "line 1"),
])
def test_malformed_artifact(field, value, reason):
    artifact = package_strategy("def signal(inputs): return []")
    artifact[field] = value
    with pytest.raises(ValueError, match=reason):
        validate_package(artifact)


@pytest.mark.parametrize("data, reason", [
    ({"as_of_epoch": False, "observations": []}, "as_of_epoch"),
    ({"as_of_epoch": 1}, "observations"),
    ({"as_of_epoch": 1, "observations": [{}]}, "available_epoch"),
    ({"as_of_epoch": 1, "observations": [{"available_epoch": 1, "instrument": " "}]}, "instrument"),
    ({"as_of_epoch": 1, "observations": [
        {"available_epoch": 1, "instrument": "A", "value": float("nan")}
    ]}, "value"),
    (dict(INPUTS, observations=INPUTS["observations"] * 2), "duplicates US:AAA"),
])
def test_invalid_snapshot_stops_before_execution(data, reason):
    artifact = package_strategy("def signal(inputs): raise AssertionError('called')")
    with pytest.raises(ValueError, match=reason):
        run_signal(artifact, data)


@pytest.mark.parametrize("expression, reason", [
    ("None", r"list\[TargetWeight\]"),
    ("[{'instrument': 'US:AAA', 'weight': 1}]", "must be a TargetWeight"),
    ("[TargetWeight('US:CCC', 1)]", "US:CCC.*as-of"),
    ("[TargetWeight('US:AAA', 0.3)] * 2", "Duplicate target.*US:AAA"),
    ("[TargetWeight('US:AAA', 0.7), TargetWeight('US:BBB', 0.4)]", "Total target weight"),
    *[(f"[TargetWeight('US:AAA', {weight})]", "weight must be a finite number")
      for weight in ("True", "'0.5'", "float('nan')", "float('inf')", "-0.1", "1.1")],
])
def test_invalid_signal_output_is_rejected(expression, reason):
    artifact = package_strategy(IMPORTS + f"def signal(inputs): return {expression}")
    with pytest.raises(ValueError, match=reason):
        run_signal(artifact, INPUTS)
