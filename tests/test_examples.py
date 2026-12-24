"""Offline checks for public examples and generated report links."""

import re
import sys
from pathlib import Path

import polars as pl
import pytest

import run_remote
from engine.config_loader import load_config, read_config
from engine.intraday_pipeline import SQL_BUILDERS_V2
from engine.signals.base import get_signal_generator
from scripts import analyze_feature_pnl, rebuild_leaderboard
from scripts.run_ensemble import load_ensemble_config

ROOT = Path(__file__).resolve().parents[1]


def test_documented_commands_use_available_scripts_and_configs(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["run_remote.py", "--help"])
    with pytest.raises(SystemExit) as exc:
        run_remote.main()
    assert exc.value.code == 0
    docs = [ROOT / "README.md", ROOT / "docs/OPTIMIZATION_RUNBOOK.md", *ROOT.glob("docs/*GUIDE.md")]
    for folder in ("docs", "strategies", "studies", "tests"):
        docs.extend((ROOT / folder).rglob("README.md"))
    examples = [run_remote.__doc__, capsys.readouterr().out, *(doc.read_text() for doc in docs)]
    configs = set()
    for text in examples:
        for command in re.findall(r"\bpython3? ([^`#\n]+)", text.replace("\\\n", " ")):
            for arg in command.split():
                if arg.endswith(".py"):
                    assert (ROOT / arg).is_file(), command
                elif arg.endswith((".yaml", ".yml")):
                    configs.add(ROOT / arg)
            if command.startswith("run.py --strategy "):
                configs.add(ROOT / "strategies" / command.split()[2] / "config.yaml")

    assert configs
    for path in sorted(configs):
        assert path.is_file(), path
        raw = read_config(path)
        if "ensemble" in raw:
            load_ensemble_config(path)
        elif raw["static"].get("strategy_type") == "intraday":
            assert raw["static"]["strategy_name"] in SQL_BUILDERS_V2
        else:
            get_signal_generator(load_config(path)["static_config"]["strategy_type"])


@pytest.mark.parametrize("flag,code", [("--help", 0), ("--unknown", 2)])
def test_leaderboard_usage_leaves_the_report_untouched(tmp_path, monkeypatch, capsys, flag, code):
    report = tmp_path / "docs" / "LEADERBOARD.md"
    report.parent.mkdir()
    report.write_text("Hand-written banner\n")
    monkeypatch.setattr(rebuild_leaderboard, "REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["rebuild_leaderboard.py", flag])

    with pytest.raises(SystemExit) as exc:
        rebuild_leaderboard.main()
    assert exc.value.code == code
    captured = capsys.readouterr()
    assert "usage:" in (captured.err if code else captured.out)
    assert report.read_text() == "Hand-written banner\n"


@pytest.mark.parametrize("strategy", analyze_feature_pnl.DRILL_DIRS)
def test_feature_report_cites_repo_relative_input(tmp_path, monkeypatch, strategy):
    monkeypatch.setattr(analyze_feature_pnl, "REPO_ROOT", str(tmp_path))
    source = Path(analyze_feature_pnl.DRILL_DIRS[strategy]) / "trade_features.parquet"
    (tmp_path / source.parent).mkdir(parents=True)
    pl.DataFrame({"period": ["IS", "OOS"]}).write_parquet(tmp_path / source)

    expected = f"_Source: `{source.as_posix()}`_"
    report = analyze_feature_pnl.render_strategy(strategy)
    committed = ROOT / f"docs/inspection/FEATURE_PNL_{strategy}.md"
    assert expected in report.splitlines()
    assert expected in committed.read_text().splitlines()
