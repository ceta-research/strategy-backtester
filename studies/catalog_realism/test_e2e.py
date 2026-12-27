"""End to end, offline: cold runs fill the snapshot, every other arm replays it, the summary renders."""
import json
import re

import polars as pl
import pytest

import arms
import cache
import run_arm
import summarize
from engine.errors import DataFetchError
from tests import synth
from lib.cr_client import CetaResearch

real_base = arms.base

D = synth.day
CRASHES = {("S0", 600): 0.8, ("S3", 640): 0.8, ("S5", 660): 0.8, ("S1", 500): 0.85, ("S2", 470): 0.6}


def synthetic_base(case):
    # As in the real defaults, low_pe's fetch starts after the clean-data date.
    cfg = real_base(case)
    return synth.tune(cfg, cfg["static"]["strategy_type"], 400, 729, 100 if case == "low_pe" else 400)


def synthetic_now(case):
    # As the form's defaults now do, every fetch starts on the clean-data date (D(250) here).
    cfg = synthetic_base(case)
    return cfg if case == "low_pe" else synth.tune(cfg, cfg["static"]["strategy_type"], 450, 729, 200)


@pytest.fixture
def offline(monkeypatch, tmp_path):
    """The real provider and cache path, with the API answered from synthetic bars and fundamentals."""
    bars = synth.bars(CRASHES).drop(["instrument", "exchange"])
    fund = synth.parquet_bytes(synth.fundamentals())
    sent = []

    def query(self, sql, timeout=300, limit=100000, format="json", **kw):
        sent.append(sql)
        if "nse_charting_day" in sql:
            lo, hi = map(int, re.search(r"date_epoch >= (\d+)\s+AND date_epoch <= (\d+)", sql).groups())
            return synth.parquet_bytes(bars.filter((pl.col("date_epoch") >= lo) & (pl.col("date_epoch") <= hi)))
        return fund

    monkeypatch.setenv("CR_API_KEY", "offline")
    monkeypatch.setattr(CetaResearch, "query", query)
    monkeypatch.setattr(arms, "base", synthetic_base)
    monkeypatch.setattr(arms, "load_base", synthetic_now)
    monkeypatch.setattr(arms, "Y2011", D(250))
    # Look-backs on the synthetic scale: the tuned enhanced_breakout screens one year, which the 400-day prefetch
    # just misses, so its W extends the prefetch as the real one does.
    monkeypatch.setattr(arms, "WARMUP", {"enhanced_breakout": (252, 0)})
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


TRADEABLE = {"fundamentals_lag_days": 120, "exit_fill": ["next_open"], "exit_before_entry": [True]}


def test_cold_then_replay_then_summary(offline, tmp_path):
    env = offline
    assert run(env, "mc_B", "momentum_cascade", "B", cold=True) == 0
    assert run(env, "mc_W", "momentum_cascade", "W", cold=True) == 0
    assert run(env, "mc_NOW", "momentum_cascade", "NOW", cold=True) == 0
    fetched = len(env["sent"])
    assert run(env, "mc_G1A", "momentum_cascade", "G1A", expect="mc_B/result.json") == 0
    for arm in ("P", "PL7", "PLM", "AE"):
        assert run(env, f"mc_{arm}", "momentum_cascade", arm) == 0
    assert run(env, "lp_B", "low_pe", "B", cold=True) == 0
    for arm in ("AE", "NOW"):
        assert run(env, f"lp_{arm}", "low_pe", arm, expect="lp_B/result.json") == 0
    assert len(env["sent"]) == fetched + 2  # low_pe's B fetched its bars and fundamentals; nothing else did

    g = meta(env, "mc_G1A")["gate"]
    assert g["equal_json"] and g["trades_equal"] and not g["summary_diff"]
    assert meta(env, "mc_P")["cache"]["keys"][0] == meta(env, "mc_B")["cache"]["keys"][0]
    assert meta(env, "mc_AE")["cache"]["keys"][0] == meta(env, "mc_W")["cache"]["keys"][0]
    assert arms.fetch_start(meta(env, "mc_NOW")["window"]) == D(250)
    for name in ("lp_AE", "lp_NOW"):  # low_pe's window doesn't move: both are its B
        assert meta(env, name)["gate"]["trades_equal"] and meta(env, name)["keys_ok"]
    assert meta(env, "mc_AE")["engine_defaults"] == meta(env, "mc_NOW")["engine_defaults"] == TRADEABLE
    assert meta(env, "lp_B")["engine_defaults"] == TRADEABLE
    assert meta(env, "lp_B")["curve_settled"] is True
    assert all(meta(env, n)["keys_ok"] for n in ("mc_W", "mc_P", "mc_AE", "mc_NOW", "mc_PLM"))

    md, js = tmp_path / "R.md", tmp_path / "R.json"
    assert summarize.main([str(env["runs"]), "--cache", env["cache"], "--md", str(md), "--json", str(js)]) == 0
    out = {s["strategy"]: s for s in json.loads(js.read_text())}
    mc = out["momentum_cascade"]
    assert [r["arm"] for r in mc["table"]] == ["B", "B-slice", "PL7", "PLM", "W", "P", "AE", "NOW"]
    assert all(c["identity"]["ok"] for c in mc["checks"].values() if "identity" in c)
    assert {r["arm"]: r["vs"] for r in mc["table"]}["AE"] is None  # its reference is the old engine's A
    assert "### momentum_cascade" in md.read_text()


@pytest.mark.parametrize("arm", sorted(arms.PRE_DEFAULTS))
def test_an_arm_that_sets_what_the_engine_now_defaults_to_is_refused(offline, arm):
    with pytest.raises(arms.NotApplicable, match="8338623"):
        run(offline, f"lp_{arm}", "low_pe", arm, cold=True)
    assert offline["sent"] == []


def test_an_orders_reference_missing_its_meta_or_its_orders_fails_before_any_fetch(offline):
    env = offline
    with pytest.raises(FileNotFoundError):
        run(env, "mc_AE", "momentum_cascade", "AE", cold=True, compare_orders="nowhere/orders.parquet")
    (env["runs"] / "failed_B").mkdir(parents=True)
    (env["runs"] / "failed_B" / "meta.json").write_text(json.dumps({"strategy": "momentum_cascade", "arm": "B"}))
    with pytest.raises(FileNotFoundError):
        run(env, "mc_AE2", "momentum_cascade", "AE", cold=True, compare_orders="failed_B/orders.parquet")
    (env["runs"] / "copied_B").mkdir()
    (env["runs"] / "copied_B" / "orders.parquet").write_bytes(b"")
    with pytest.raises(FileNotFoundError):
        run(env, "mc_AE3", "momentum_cascade", "AE", cold=True, compare_orders="copied_B/orders.parquet")
    assert env["sent"] == []


def test_a_replay_that_misses_fails_before_any_fetch(offline):
    env = offline
    with pytest.raises(DataFetchError, match="CacheMiss: snapshot miss") as exc:
        run(env, "mc_PL7", "momentum_cascade", "PL7")
    assert isinstance(exc.value.__cause__, cache.CacheMiss)
    m = meta(env, "mc_PL7")
    assert m["error"] == f"DataFetchError: {exc.value}"
    assert len(m["cache"]["keys"]) == 1
    assert env["sent"] == []


def test_champions_beside_the_catalog_default_they_share_a_type_with(offline, tmp_path):
    env = offline
    assert run(env, "en_B", "enhanced_breakout", "B", cold=True) == 0
    assert run(env, "en_W", "enhanced_breakout", "W", cold=True) == 0
    assert run(env, "et_B", "eod_technical", "B", cold=True) == 0
    fetched = len(env["sent"])
    assert run(env, "en_G1A", "enhanced_breakout", "G1A", expect="en_B/result.json") == 0
    assert run(env, "en_P", "enhanced_breakout", "P") == 0
    assert run(env, "en_AE", "enhanced_breakout", "AE") == 0
    with pytest.raises(arms.NotApplicable):
        run(env, "en_NOW", "enhanced_breakout", "NOW")  # a champion's figure is its B and its W
    assert run(env, "ea_B", "eod_technical_atsl", "B", compare_orders="et_B/orders.parquet") == 0
    assert len(env["sent"]) == fetched  # the adaptive config sends eod_technical's queries; P and AE replay en's

    g = meta(env, "en_G1A")["gate"]
    assert g["equal_json"] and g["trades_equal"] and not g["summary_diff"]
    assert meta(env, "en_W")["window"]["prefetch_days"] == 401 and meta(env, "en_W")["keys_ok"]
    assert meta(env, "en_AE")["cache"]["keys"][0] == meta(env, "en_W")["cache"]["keys"][0]
    assert meta(env, "en_AE")["keys_ok"] and meta(env, "en_AE")["engine_defaults"] == TRADEABLE
    assert meta(env, "en_P")["cache"]["keys"][0] == meta(env, "en_B")["cache"]["keys"][0]
    assert meta(env, "ea_B")["cache"]["keys"][0] == meta(env, "et_B")["cache"]["keys"][0]
    assert meta(env, "ea_B")["strategy_type"] == "eod_technical"
    assert meta(env, "ea_B")["engine_defaults"]["exit_before_entry"] == [True]
    vs = meta(env, "ea_B")["orders_vs"]
    assert vs["only_base"] == vs["only_new"] == vs["later"] == 0
    assert meta(env, "ea_B")["orders_vs_ref"] == "eod_technical's B"

    md, js = tmp_path / "R.md", tmp_path / "R.json"
    assert summarize.main([str(env["runs"]), "--cache", env["cache"], "--md", str(md), "--json", str(js)]) == 0
    out = {s["strategy"]: s for s in json.loads(js.read_text())}
    assert list(out) == ["eod_technical", "enhanced_breakout", "eod_technical_atsl"]
    assert [r["arm"] for r in out["eod_technical"]["table"]] == ["B"]
    assert [r["arm"] for r in out["eod_technical_atsl"]["table"]] == ["B"]
    en = {r["arm"]: r for r in out["enhanced_breakout"]["table"]}
    assert en["W"]["what"].startswith("fetch from 2011, prefetch 401 days") and en["AE"]["vs"] is None
    text = md.read_text()
    assert "Config strategies/eod_technical/config_adaptive_tsl_30_3.yaml." in text
    assert "B orders against eod_technical's B: " in text
    assert text.count("every symbol the default's scanner passes") == 1
