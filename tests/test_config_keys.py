"""A config key or section no builder reads is refused at load, and eod_technical honours disable_close_gt_ma."""

import re

import polars as pl
import pytest
import yaml

from engine.config_loader import ConfigError, build_config, read_config
from engine.params_export import ROOT
from engine.signals.eod_technical import EodTechnicalSignalGenerator
from scripts.measure_bias_impact import FLAG_BY_STRATEGY
from tests import synth

FLAG = "disable_close_gt_ma"


def refusal(raw):
    with pytest.raises(ConfigError) as caught:
        build_config(raw)
    return caught.value


@pytest.mark.parametrize("section", ["static", "scanner", "entry", "exit", "simulation"])
def test_a_key_no_builder_reads_is_refused_in_each_section(section):
    raw = {"static": {"strategy_type": "low_pe", "data_granularity": "day"}, "entry": {"pe_max": [8]}}
    build_config(raw)
    raw[section] = {**raw.get(section, {}), "typo_key": [1]}
    error = refusal(raw)
    assert (error.field, error.want) == (f"{section}.typo_key", "a param this strategy reads")


def test_a_key_another_strategy_reads_is_refused():
    assert refusal({"static": {"strategy_type": "low_pe"}, "entry": {"n_day_ma": [3]}}).field == "entry.n_day_ma"


def test_an_unknown_section_is_refused():
    error = refusal({"static": {}, "exits": {"trailing_stop_pct": [10]}})
    assert error.field == "exits"
    assert error.want == "one of static, scanner, entry, exit, simulation"


@pytest.mark.parametrize("raw,field", [
    ({"entry": {"look back; now": [1]}}, "entry.<unknown key>"),
    ({"entry": {"n_day_ma": [3], 7: [1], "zzz": [1]}}, "entry.<unknown key>"),
    ({"look back; now": {}, 7: {}}, "<unknown key>"),
])
def test_a_refused_name_that_isnt_a_plain_one_is_never_repeated(raw, field):
    error = refusal(raw)
    assert error.field == field
    assert "look back" not in str(error) and "7" not in str(error)


def test_an_unknown_strategy_is_refused_by_name_before_its_keys():
    with pytest.raises(ValueError, match="Unknown strategy_type 'no_such_strategy'"):
        build_config({"static": {"strategy_type": "no_such_strategy"}, "entry": {"its_own_key": [1]}})


def test_eod_technical_builds_the_flag():
    build = EodTechnicalSignalGenerator.build_entry_config
    assert build({})[FLAG] == [False]
    assert build({FLAG: [True, False]})[FLAG] == [True, False]


@pytest.mark.parametrize("value", [["false"], [True, 0], "false"])
def test_the_flag_takes_only_true_or_false(value):
    error = refusal({"entry": {FLAG: value}})
    assert error.field.startswith(f"entry.{FLAG}[") and error.want == "true or false"


def flat_s0():
    """Bars that close above their open every day in S0, flat at 100, and S1, a little lower each day.

    S0 closes at its high and never above its average; S1 closes below both.
    """
    fall = (pl.col("date_epoch") - synth.EPOCH0) / synth.DAY * 0.01
    close = pl.when(pl.col("symbol") == "S0").then(100.0).when(pl.col("symbol") == "S1").then(200.0 - fall)
    return synth.bars().with_columns(
        pl.coalesce(close + shift, pl.col(column)).alias(column)
        for column, shift in (("open", -1.0), ("high", 1.0), ("low", -2.0), ("close", 0.0)))


def entries(bars, **entry):
    """(instrument, entry_epoch) of each order the form's default eod_technical makes with these entry values."""
    cfg = synth.default_config("eod_technical")
    cfg["entry"].update(entry)
    return set(synth.generate(cfg, bars).select("instrument", "entry_epoch").rows())


REGIME = {"internal_regime_sma_period": [50]}  # a pass per entry config; it closes some days to entries


@pytest.mark.parametrize("regime", [{}, REGIME], ids=["one pass", "a pass per entry config"])
def test_the_flag_lets_in_a_close_at_its_average(regime):
    bars = flat_s0()
    default, off = entries(bars, **regime), entries(bars, **regime, **{FLAG: [True]})
    assert default and default <= off
    assert {instrument for instrument, _ in off - default} == {"NSE:S0"}
    assert "NSE:S0" not in {instrument for instrument, _ in default}


def test_the_regime_case_gates_some_days():
    bars = flat_s0()
    assert entries(bars, **REGIME, **{FLAG: [True]}) < entries(bars, **{FLAG: [True]})


def test_the_runbooks_templates_load():
    text = (ROOT / "docs" / "OPTIMIZATION_RUNBOOK.md").read_text()
    templates = [yaml.safe_load(block) for block in re.findall(r"```yaml\n(.*?)```", text, re.S)]
    assert len(templates) == 3
    for template in templates:
        build_config({"static": {"strategy_type": "eod_breakout"}, **template})


def test_the_no_ma_experiment_is_the_champion_plus_the_flag():
    folder = ROOT / "strategies" / "eod_technical"
    champion = read_config(folder / "config_champion.yaml")
    experiment = read_config(folder / "experiments" / "config_no_ma_filter.yaml")
    assert experiment["entry"].pop(FLAG) == [True]
    assert experiment == champion


@pytest.mark.parametrize("strategy", sorted(FLAG_BY_STRATEGY))
def test_each_bias_flag_is_a_param_its_strategy_reads(strategy):
    spec = FLAG_BY_STRATEGY[strategy]
    section, key = spec["path"]
    for value in (spec["legacy"], spec["honest"]):
        loaded = build_config({"static": {"strategy_type": strategy}, section: {key: value}})
        assert loaded[f"{section}_config_input"][key] == value
