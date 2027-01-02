"""The installable package: what its wheel holds, that it runs on its own, and its changelog."""

import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from datetime import date
from email import message_from_bytes
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MODULE = "ceta_backtest_metrics"
DIST_INFO = "ceta_backtest_metrics-{}.dist-info"
NUMBER = "(?:0|[1-9][0-9]*)"
HEADING = re.compile(rf"## ({NUMBER}\.{NUMBER}\.{NUMBER}) \((unreleased|[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})\)")


def _project():
    with open(ROOT / "pyproject.toml", "rb") as f:
        return tomllib.load(f)["project"]


def _pip(*args):
    done = subprocess.run([sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check", *args],
                          capture_output=True, text=True)
    assert done.returncode == 0, f"the package needs setuptools and pip in the test venv\n{done.stderr}"


@pytest.fixture(scope="module")
def wheel(tmp_path_factory):
    """Built offline from a copy without git data, as an install from a source archive is."""
    source, out = tmp_path_factory.mktemp("source"), tmp_path_factory.mktemp("wheel")
    for name in ("pyproject.toml", "README.md", "LICENSE", "run.py", "run_remote.py"):
        shutil.copy(ROOT / name, source)
    for name in ("engine", "lib", "scripts"):
        shutil.copytree(ROOT / name, source / name, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    _pip("wheel", "--no-deps", "--no-build-isolation", "--check-build-dependencies", "--no-index",
         "-w", str(out), str(source))
    built, = out.iterdir()
    return built


def test_the_wheel_holds_one_module_and_needs_nothing(wheel):
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
        info = DIST_INFO.format(_project()["version"])
        assert {n.split("/")[0] for n in names} == {f"{MODULE}.py", info}
        metadata = message_from_bytes(z.read(f"{info}/METADATA"))
        assert z.read(f"{info}/licenses/LICENSE") == (ROOT / "LICENSE").read_bytes()
    assert metadata["Name"] == "ceta-backtest-metrics"
    assert metadata["Version"] == _project()["version"]
    assert metadata["Requires-Python"] == ">=3.12"
    assert metadata.get_all("Requires-Dist") is None


def test_the_installed_module_runs_without_the_repo(wheel, tmp_path):
    _pip("install", "--no-deps", "--no-index", "--target", str(tmp_path / "site"), str(wheel))
    check = (f"import sys; sys.path.insert(0, sys.argv[1]); import {MODULE} as m; print(m.__file__); "
             "print(m.compute_drawdown_series([1.0, 0.5]), m.compute_rolling_cagr([1.0], 1, 1), "
             "m.compute_annual_returns([0.5], [0.0], ['2020-01-01'], 1))")
    # -S leaves out site-packages, so the module has only the standard library.
    done = subprocess.run([sys.executable, "-I", "-S", "-c", check, str(tmp_path / "site")],
                          cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        str(tmp_path / "site" / f"{MODULE}.py"),
        "[0.0, -0.5] [(0, 1.0)] [{'year': 2020, 'portfolio': 0.5, 'benchmark': 0.0, 'excess': 0.5}]",
    ]


def _check_changelog(text, version):
    # Any second-level heading counts, however it is spaced, so a mistyped one fails below.
    sections = re.split(r"^(?=[ \t]*##(?!#))", text, flags=re.M)[1:]
    assert sections, "no version entry"
    seen = []
    for i, section in enumerate(sections):
        first, *lines = section.splitlines()
        heading = HEADING.fullmatch(first)
        assert heading, f"unreadable heading: {first!r}"
        seen.append(heading[1])
        if heading[2] == "unreleased":
            assert i == 0, f"{heading[1]} is below a newer entry and still unreleased"
        else:
            date.fromisoformat(heading[2])
            commits = [line for line in lines if "engine commit:" in line.lower()]
            assert len(commits) == 1 and re.fullmatch("Engine commit: `[0-9a-f]{40}`", commits[0]), (
                f"{heading[1]} needs one full engine commit")
    assert seen[0] == version, f"the newest entry is {seen[0]}, pyproject.toml has {version}"
    order = [tuple(map(int, v.split("."))) for v in seen]
    assert order == sorted(set(order), reverse=True), "versions repeat or are out of order"


def test_the_changelog_starts_with_the_packages_version():
    _check_changelog((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), _project()["version"])


RELEASED = f"## 0.1.0 (2027-02-01)\n\nEngine commit: `{'a' * 40}`\n"


@pytest.mark.parametrize("text", [RELEASED, "# Changelog\n\n## 0.2.0 (unreleased)\n\n- A change.\n\n" + RELEASED])
def test_a_good_changelog_passes(text):
    _check_changelog(text, "0.2.0" if "0.2.0" in text else "0.1.0")


@pytest.mark.parametrize("text, version", [
    ("# Changelog\n", "0.1.0"),
    (RELEASED, "0.2.0"),
    (RELEASED.replace("a" * 40, "a" * 7), "0.1.0"),
    ("## 0.1.0 (2027-02-01)\n\n- A change.\n", "0.1.0"),
    ("## 0.1.0\n", "0.1.0"),
    ("## v0.1.0 (unreleased)\n", "0.1.0"),
    (RELEASED.replace("0.1.0", "0.2.0") + "## 0.1.0 (unreleased)\n", "0.2.0"),
    (RELEASED + RELEASED, "0.1.0"),
    (RELEASED + RELEASED.replace("0.1.0", "0.2.0"), "0.1.0"),
    (RELEASED.replace("2027-02-01", "2027-02-29"), "0.1.0"),
    (RELEASED + "  ## 0.0.9 (unreleased)\n", "0.1.0"),
    (RELEASED + "##\t0.0.9 (unreleased)\n", "0.1.0"),
    (RELEASED.replace("0.1.0", "0.01.0"), "0.01.0"),
    (RELEASED + "Engine commit: `abc`\n", "0.1.0"),
])
def test_a_bad_changelog_is_refused(text, version):
    with pytest.raises((AssertionError, ValueError)):
        _check_changelog(text, version)
