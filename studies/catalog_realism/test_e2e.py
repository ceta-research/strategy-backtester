"""End to end, offline: cold runs fill the snapshot, every other arm replays it, the summary renders."""
import io
import json
import re

import polars as pl
import pytest

import arms
import run_arm
import summarize
import synth
from lib.cr_client import CetaResearch
from scripts.benchmark.cases import load_base as real_load_base

D = synth.day
CRASHES = {("S0", 600): 0.8, ("S3", 640): 0.8, ("S5", 660): 0.8, ("S1", 500): 0.85, ("S2", 470): 0.6}


def synthetic_base(strategy):
    cfg = real_load_base(strategy)
    cfg["static"].update(start_epoch=D(400), end_epoch=D(729), prefetch_days=400)
    if strategy == "momentum_cascade":
        cfg["entry"].update(regime_sma_period=[0], breakout_window=[60], min_momentum_pct=[2], accel_threshold_pct=[0.5])
        cfg["exit"]["max_hold_days"] = [60]
    if strategy == "low_pe":  # as in the real defaults, its fetch starts after the clean-data date
        cfg["static"]["prefetch_days"] = 100
        cfg["entry"].update(min_stocks=[1], max_stocks=[7])
    return cfg


@pytest.fixture
def offline(monkeypatch, tmp_path):
    """The real provider and cache path, with the API answered from synthetic bars and fundamentals."""
    bars = synth.bars(CRASHES).drop(["instrument", "exchange"])
    fund = io.BytesIO()
    synth.fundamentals().write_parquet(fund)
    sent = []

    def query(self, sql, timeout=300, limit=100000, format="json", **kw):
        sent.append(sql)
        if "nse_charting_day" in sql:
            lo, hi = map(int, re.search(r"date_epoch >= (\d+)\s+AND date_epoch <= (\d+)", sql).groups())
            buf = io.BytesIO()
            bars.filter((pl.col("date_epoch") >= lo) & (pl.col("date_epoch") <= hi)).write_parquet(buf)
            return buf.getvalue()
        return fund.getvalue()

    monkeypatch.setenv("CR_API_KEY", "offline")
    monkeypatch.setattr(CetaResearch, "query", query)
    monkeypatch.setattr(arms, "load_base", synthetic_base)
    monkeypatch.setattr(arms, "Y2011", D(250))
    runs, cache_dir = tmp_path / "runs", tmp_path / "cache"
    return {"runs": runs, "cache": str(cache_dir), "sent": sent}


def run(env, name, strategy, arm, cold=False, **flags):
    argv = [strategy, arm, "--out", str(env["runs"] / name), "--cache", env["cache"]]
    argv += [] if cold else ["--replay-only"]
    for k, v in flags.items():
        argv += [f"--{k.replace('_', '-')}", str(env["runs"] / v)]
    return run_arm.main(argv)


def meta(env, name):
    return json.loads((env["runs"] / name / "meta.json").read_text())


def test_cold_then_replay_then_summary(offline, tmp_path):
    env = offline
    assert run(env, "mc_B", "momentum_cascade", "B", cold=True) == 0
    assert run(env, "mc_W", "momentum_cascade", "W", cold=True) == 0
    fetched = len(env["sent"])
    assert run(env, "mc_G1A", "momentum_cascade", "G1A", expect="mc_B/result.json") == 0
    for arm in ("P", "X", "PL7", "PLM"):
        assert run(env, f"mc_{arm}", "momentum_cascade", arm) == 0
    for arm in ("N", "NX"):
        assert run(env, f"mc_{arm}", "momentum_cascade", arm, compare_orders="mc_B/orders.parquet") == 0
    assert run(env, "mc_A", "momentum_cascade", "A") == 0
    assert run(env, "lp_B", "low_pe", "B", cold=True) == 0
    assert run(env, "lp_L60", "low_pe", "L60", compare_orders="lp_B/orders.parquet") == 0
    assert run(env, "lp_N", "low_pe", "N", compare_orders="lp_B/orders.parquet") == 0
    assert run(env, "lp_A", "low_pe", "A") == 0
    assert len(env["sent"]) == fetched + 2  # low_pe's B fetched its bars and fundamentals; nothing else did

    g = meta(env, "mc_G1A")["gate"]
    assert g["equal_json"] and g["trades_equal"] and not g["summary_diff"]
    assert meta(env, "mc_P")["cache"]["keys"][0] == meta(env, "mc_B")["cache"]["keys"][0]
    assert meta(env, "mc_A")["cache"]["keys"][0] == meta(env, "mc_W")["cache"]["keys"][0]
    assert meta(env, "lp_A")["cache"]["keys"][0] == meta(env, "lp_B")["cache"]["keys"][0]
    n = meta(env, "mc_N")["orders_vs"]
    assert n["moved"] > 0 and n["other"] == n["only_base"] == n["only_new"] == 0
    assert meta(env, "lp_N")["generator_module"].endswith("_next_open")
    assert set(meta(env, "lp_A")["lag_in_effect"].values()) == {120}
    assert set(meta(env, "lp_L60")["lag_in_effect"].values()) == {60}
    assert all(meta(env, n)["keys_ok"] for n in ("mc_W", "mc_P", "mc_NX", "mc_A", "lp_A", "mc_PLM"))

    md, js = tmp_path / "R.md", tmp_path / "R.json"
    assert summarize.main([str(env["runs"]), "--cache", env["cache"], "--md", str(md), "--json", str(js)]) == 0
    out = {s["strategy"]: s for s in json.loads(js.read_text())}
    mc = out["momentum_cascade"]
    assert [r["arm"] for r in mc["table"]] == ["B", "B-slice", "PL7", "PLM", "W", "P", "X", "N", "NX", "A"]
    assert all(c["identity"]["ok"] for c in mc["checks"].values() if "identity" in c)
    assert {r["arm"]: r["vs"] for r in mc["table"]}["A"] == "W"
    assert {r["arm"]: r["vs"] for r in out["low_pe"]["table"]}["A"] == "B"
    text = md.read_text()
    assert "### momentum_cascade" in text and "| N | next-open fills | B |" in text


def test_a_replay_that_misses_fails_before_any_fetch(offline):
    env = offline
    with pytest.raises(Exception, match="snapshot miss"):
        run(env, "mc_X", "momentum_cascade", "X")
    m = meta(env, "mc_X")
    assert m["error"].startswith("CacheMiss") and len(m["cache"]["keys"]) == 1 and env["sent"] == []
