"""The before and after table, on hand-made runs folders."""
import json

import before_after

Y2010, Y2011, Y2012 = 1262304000, 1293840000, 1325376000
DAY = 86400


def write_run(root, name, case, arm, start, prefetch, cagr, gate=None, orders_vs=None):
    d = root / name
    d.mkdir(parents=True)
    meta = {"strategy": case, "arm": arm, "started_utc": "2026-12-04T00:00:00Z", "gate": gate, "orders_vs": orders_vs,
            "window": {"start_epoch": start, "end_epoch": 1773878400, "prefetch_days": prefetch,
                       "data_provider": "nse_charting"}}
    summary = {"cagr": cagr, "max_drawdown": -0.2, "calmar_ratio": cagr / 0.2, "total_trades": 100}
    (d / "meta.json").write_text(json.dumps(meta))
    (d / "result.json").write_text(json.dumps({"detailed": [{"summary": summary, "costs": {"total_cost": 0}}]}))


def folders(tmp_path):
    before, after = tmp_path / "before", tmp_path / "after"
    write_run(before, "eb_B", "eod_breakout", "B", Y2010, 500, 0.17)
    write_run(before, "eb_W", "eod_breakout", "W", Y2011 + 500 * DAY, 500, 0.16)
    write_run(before, "eb_WMIN", "eod_breakout", "WMIN", Y2011 + 295 * DAY, 295, 0.15)
    write_run(before, "lp_B", "low_pe", "B", 1514764800, 300, 0.12)
    write_run(before, "en_B", "enhanced_breakout", "B", Y2010, 800, 0.15)
    write_run(after, "eb_NOW", "eod_breakout", "NOW", Y2011 + 304 * DAY, 304, 0.11)
    write_run(after, "eb_AE", "eod_breakout", "AE", Y2011 + 500 * DAY, 500, 0.13,
              gate={"trades_equal": True, "equity_equal": True, "summary_diff": {}, "equal_json": False},
              orders_vs={"identical": 9, "moved": 0, "other": 0, "only_base": 0, "only_new": 0, "examples": []})
    write_run(after, "lp_NOW", "low_pe", "NOW", 1514764800, 300, 0.13)
    write_run(after, "en_B", "enhanced_breakout", "B", Y2010, 800, 0.16)
    write_run(after, "en_W", "enhanced_breakout", "W", Y2011 + 1143 * DAY, 1143, 0.14)
    return before, after


def test_rows_per_case(tmp_path):
    out = {c["case"]: c for c in before_after.table(*folders(tmp_path))}
    assert [(r["row"], r["arm"], r["cagr"]) for r in out["eod_breakout"]["rows"]] == [
        ("before: the default", "B", 0.17), ("before: fetch from 2011", "WMIN", 0.15),
        ("after: the default now", "NOW", 0.11)]
    assert [r["arm"] for r in out["low_pe"]["rows"]] == ["B", "NOW"]  # its fetch was after 2011 already
    assert [(r["row"], r["arm"]) for r in out["enhanced_breakout"]["rows"]] == [
        ("before: the default", "B"), ("after: its own dates", "B"), ("after: fetch from 2011", "W")]
    assert out["eod_breakout"]["rows"][2]["fetch_from"] == Y2011


def test_the_oracle_line_reads_aes_gate_and_orders(tmp_path):
    out = {c["case"]: c for c in before_after.table(*folders(tmp_path))}
    ae = out["eod_breakout"]["oracles"]["AE"]
    assert ae["gate"] == {"trades_equal": True, "equity_equal": True, "summary_diff": {}}
    assert ae["orders"]["identical"] == 9 and "examples" not in ae["orders"]
    assert out["eod_breakout"]["oracles"]["BC"] == out["low_pe"]["oracles"]["AE"] == {"gate": None, "orders": None}


def test_the_markdown_has_a_row_per_run_and_the_oracle(tmp_path):
    md, js = tmp_path / "t.md", tmp_path / "t.json"
    before, after = folders(tmp_path)
    assert before_after.main([str(before), str(after), "--md", str(md), "--json", str(js)]) == 0
    text = md.read_text()
    assert "| eod_breakout | after: the default now (NOW) | 2011-11-01 (2011-01-01) | 11.00% |" in text
    assert "- eod_breakout, AE against the old A: trades equal, equity equal, 0 summary fields differ; orders 9 identical" in text
    assert len(json.loads(js.read_text())) == 3
