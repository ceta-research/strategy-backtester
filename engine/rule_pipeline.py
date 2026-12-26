"""Run one validated strategy rule as a single-config daily sweep."""

from functools import partial

import polars as pl

from engine import rebalance_run, rule_signals, strategy_rule
from engine.config_loader import read_config
from engine.rule_decision import decide
from lib import provenance


def check_request(raw):
    """Check all sections before building a provider and resolve defaults for the run."""
    strategy_rule.fields(raw, "", ("static", "rule"), ("parameters", "revision"))
    static, profile = rebalance_run.check_static(raw["static"], "strategy_rule")
    rule = raw["rule"]
    strategy_rule.check(rule)
    params = strategy_rule.parameter_values(rule, raw.get("parameters", {}))
    static["data_provider"] = rebalance_run.check_provider(static, rule["universe"]["exchange"])
    rebalance_run.check_revision(raw)
    return {**raw, "static": static, "parameters": params}, profile


def _decisions(rule, params, named, needed, bars, sessions, due, members):
    if not any(kind == "select" for kind, _ in strategy_rule.nodes(rule)):
        members = set()
        bars = bars.filter(pl.col("symbol").is_in(named))
    keep = pl.col("symbol").is_in(named) | (pl.col("date_epoch").is_in(due) & pl.col("symbol").is_in(members))
    columns = ["symbol", "instrument", "date_epoch", "close", "average_price", "volume"]
    signals = rule_signals.signal_rows(bars.select(columns), needed, keep)
    snapshots = rebalance_run.snapshots(signals, sessions, due, members, named)
    return [(at, decide(rule, params, current, recent)) for at, current, recent in snapshots]


@provenance.finishes_run
def run_rule_pipeline(config_path):
    config, profile = check_request(read_config(config_path))
    rule, params = config["rule"], config["parameters"]
    named = set(strategy_rule.named_symbols(rule))
    needed = rule_signals.needed(rule, params)
    revision = config.get("revision", {})
    spec = rebalance_run.Strategy(
        kind="strategy_rule", name=rule["name"], universe=rule["universe"], rebalance=rule["rebalance"],
        named=named, history_days=rule_signals.history_days(needed),
        decide=partial(_decisions, rule, params, named, needed),
        meta_key="rule", meta={
            "name": rule["name"], "schema_version": rule["schema_version"], "parameters": params,
            "revision_id": revision.get("id"), "source_hash": revision.get("source_hash"),
        },
        config=config,
    )
    return rebalance_run.run(spec, profile)
