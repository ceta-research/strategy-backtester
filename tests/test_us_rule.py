"""The registered US Low P/E rule: its record, its pinned universe and its replay on a fixture.

strategies/low_pe/us_rule/rule.json registers the rule. Its revision log pins the config by sha256, its
universe is the symbol list drawn on a stated date, and its replay inputs (made-up tickers on real NYSE
session dates) give the expected orders. The replay runs the cr provider and the low_pe generator with
only the API calls stubbed.
"""

import csv
import hashlib
import json
import re
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import polars as pl
import pytest
import yaml

from engine import hosted
from engine.config_loader import SYMBOL, build_config, combinations, load_config, read_config
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.data_provider import CRDataProvider
from engine.pipeline import build_context
from engine.signals.base import get_signal_generator
from scripts import draw_us_universe
from scripts.draw_us_universe import is_stock
from tests.api_stub import parquet_bytes, stub_queries
from tests.test_hosted import as_wrapper_writes

ROOT = Path(__file__).resolve().parent.parent
RULE = ROOT / "strategies" / "low_pe" / "us_rule"
RECORD = RULE / "rule.json"
FIXTURE_TICKER = re.compile(r"T\d{2}")

# The hand answer: which made-up tickers each quarter buys, by entry date (see the fixture table in
# strategies/low_pe/us_rule/README.md).
EXPECTED_SETS = {
    "2024-01-03": {f"T{i:02d}" for i in range(1, 12)} | {"T27"},
    "2024-04-02": {f"T{i:02d}" for i in range(1, 12)} | {"T19", "T24", "T27"},
}
EXIT_FOR_ENTRY = {"2024-01-03": "2024-04-01", "2024-04-02": "2024-07-01"}
SIGNAL_FOR_ENTRY = {"2024-01-03": "2024-01-02", "2024-04-02": "2024-04-01"}


def record():
    return json.loads(RECORD.read_text())


def repo_path(rel):
    return ROOT / rel


def epoch(iso):
    return int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp())


def iso(epoch_s):
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).date().isoformat()


def rows(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def fixture_bars():
    """bars.csv as fmp.stock_eod's query returns it."""
    out = []
    for r in rows(repo_path(record()["replay"]["bars"])):
        h, lo, c = float(r["high"]), float(r["low"]), float(r["close"])
        out.append({"date_epoch": epoch(r["date"]), "open": float(r["open"]), "high": h, "low": lo,
                    "close": c, "average_price": (h + lo + c) / 3.0, "volume": float(r["volume"]),
                    "symbol": r["symbol"]})
    return pl.DataFrame(out)


def number(text):
    return float(text) if text.strip() else None


def fixture_fundamentals():
    """fundamentals.csv as fetch_pe_fundamentals' query returns it (an empty field is a null)."""
    out = [{"symbol": r["symbol"], "period_epoch": epoch(r["period_end"]), "roe": number(r["roe"]),
            "market_cap": number(r["market_cap"]), "pe_ratio": number(r["pe_ratio"]),
            "de_ratio": number(r["de_ratio"])}
           for r in rows(repo_path(record()["replay"]["fundamentals"]))]
    return pl.DataFrame(out, schema={"symbol": pl.Utf8, "period_epoch": pl.Int64, "roe": pl.Float64,
                                     "market_cap": pl.Float64, "pe_ratio": pl.Float64, "de_ratio": pl.Float64})


def replay_config():
    """The rule's config with only the window and the symbols replaced by the replay's."""
    raw = read_config(str(repo_path(record()["config"])))
    replay = record()["replay"]
    raw["static"].update(start_epoch=epoch(replay["start"]), end_epoch=epoch(replay["end"]),
                         prefetch_days=replay["prefetch_days"])
    symbols = sorted({r["symbol"] for r in rows(repo_path(replay["bars"]))})
    raw["scanner"]["instruments"] = [[{"exchange": "US", "symbols": symbols}]]
    return raw


def replay(monkeypatch):
    """(orders, SQL sent) for the rule's config on the fixture, through the cr provider and low_pe."""
    bars, fund = parquet_bytes(fixture_bars()), parquet_bytes(fixture_fundamentals())

    def answer(sql, fmt):
        if "fmp.stock_eod" in sql:
            return bars
        if "fmp.key_metrics" in sql:
            return fund
        raise AssertionError("an unexpected query")
    sent = stub_queries(monkeypatch, answer)
    raw = replay_config()
    config = build_config(raw)
    s = config["static_config"]
    group = raw["scanner"]["instruments"][0][0]
    df = CRDataProvider(format="parquet").fetch_ohlcv([group["exchange"]], group["symbols"], s["start_epoch"],
                                                      s["end_epoch"], s["prefetch_days"])
    orders = get_signal_generator(s["strategy_type"]).generate_orders(build_context(config), df)
    return orders, sent


def test_the_config_is_the_last_revision():
    rec = record()
    revisions = rec["revisions"]
    assert [r["revision"] for r in revisions] == list(range(1, len(revisions) + 1))
    dates = [date.fromisoformat(r["date"]) for r in revisions]
    assert dates == sorted(dates)
    assert all(r["note"].strip() for r in revisions)
    config_sha = hashlib.sha256(repo_path(rec["config"]).read_bytes()).hexdigest()
    assert revisions[-1]["config_sha256"] == config_sha, \
        "the config changed: add a revision to rule.json with its new sha256"
    assert re.fullmatch(r"[0-9a-f]{40}", rec["engine_commit"])


def test_the_config_is_checked_out_with_lf():
    attrs = subprocess.run(["git", "-C", str(ROOT), "check-attr", "eol", "--", record()["config"]],
                           capture_output=True, text=True)
    if attrs.returncode:
        pytest.skip("not a git checkout")
    assert attrs.stdout.strip().endswith("eol: lf"), "a CRLF checkout changes the pinned sha256"


def test_published_revisions_are_never_rewritten():
    published = subprocess.run(["git", "-C", str(ROOT), "show", f"origin/main:{RECORD.relative_to(ROOT)}"],
                               capture_output=True, text=True)
    if published.returncode:
        pytest.skip("origin/main has no rule.json to compare with")
    before = json.loads(published.stdout)["revisions"]
    assert record()["revisions"][:len(before)] == before, "add a revision; never edit a published one"


def test_the_config_is_one_hosted_low_pe_run():
    raw = read_config(str(repo_path(record()["config"])))
    hosted.check(as_wrapper_writes(raw))
    assert raw["static"]["strategy_type"] == record()["strategy_type"] == "low_pe"
    assert raw["static"]["data_provider"] == "cr"
    assert combinations(build_config(raw)) == 1
    loaded = load_config(str(repo_path(record()["config"])))
    assert loaded["static_config"]["start_epoch"] < loaded["static_config"]["end_epoch"]


def test_the_universe_is_dated_and_pinned():
    rec = record()
    raw = read_config(str(repo_path(rec["config"])))
    assert len(raw["scanner"]["instruments"]) == 1
    (group,) = raw["scanner"]["instruments"][0]
    assert group["exchange"] == rec["universe"]["exchange"] == "US"
    symbols = group["symbols"]
    assert symbols, "an empty list reads today's whole US listing, which no replay can repeat"
    assert symbols == sorted(set(symbols))
    assert all(isinstance(s, str) and re.fullmatch(SYMBOL, s) for s in symbols)
    # The list has no exchange or name: a plain five-letter symbol is NASDAQ's, and the name was checked at the draw.
    assert not [s for s in symbols if not is_stock(s, "NASDAQ", None)], "a preferred, note, warrant, unit or right"
    assert len(symbols) == rec["universe"]["count"]
    assert date.fromisoformat(rec["universe"]["as_of"]) <= date.fromisoformat(rec["revisions"][-1]["date"])
    assert repo_path(rec["universe"]["drawn_by"]).is_file()


def test_the_replay_gives_the_expected_orders(monkeypatch):
    orders, _ = replay(monkeypatch)
    expected = rows(repo_path(record()["replay"]["expected_orders"]))
    got = [{"instrument": r["instrument"], "entry_date": iso(r["entry_epoch"]), "exit_date": iso(r["exit_epoch"]),
            "entry_price": r["entry_price"], "exit_price": r["exit_price"]} for r in orders.iter_rows(named=True)]
    assert [(g["instrument"], g["entry_date"], g["exit_date"]) for g in got] == \
        [(e["instrument"], e["entry_date"], e["exit_date"]) for e in expected]
    for g, e in zip(got, expected):
        assert g["entry_price"] == pytest.approx(float(e["entry_price"]), abs=1e-9)
        assert g["exit_price"] == pytest.approx(float(e["exit_price"]), abs=1e-9)


def test_the_expected_orders_are_the_hand_answer():
    expected = rows(repo_path(record()["replay"]["expected_orders"]))
    bars = {(r["symbol"], r["date"]): r for r in rows(repo_path(record()["replay"]["bars"]))}
    by_entry = {}
    for e in expected:
        sym = e["instrument"].removeprefix("US:")
        assert e["instrument"] == f"US:{sym}"
        by_entry.setdefault(e["entry_date"], set()).add(sym)
        assert e["exit_date"] == EXIT_FOR_ENTRY[e["entry_date"]]
        assert float(e["entry_price"]) == pytest.approx(float(bars[(sym, e["entry_date"])]["open"]), abs=1e-9)
        signal_close = float(bars[(sym, SIGNAL_FOR_ENTRY[e["entry_date"]])]["close"])
        assert float(e["entry_price"]) != pytest.approx(signal_close, abs=1e-6), "the open must gap"
        assert float(e["exit_price"]) == pytest.approx(float(bars[(sym, e["exit_date"])]["close"]), abs=1e-9)
    assert by_entry == EXPECTED_SETS


def test_the_replay_runs_the_us_path(monkeypatch):
    _, sent = replay(monkeypatch)
    (prices,) = [q for q in sent if "fmp.stock_eod" in q]
    (fundamentals,) = [q for q in sent if "fmp.key_metrics" in q]
    replay_cfg = record()["replay"]
    assert f">= {epoch(replay_cfg['start']) - replay_cfg['prefetch_days'] * DAY}" in prices
    assert f"<= {epoch(replay_cfg['end'])}" in prices
    assert "symbol IN ('T01'" in prices
    assert "p.exchange IN ('AMEX', 'NASDAQ', 'NYSE')" in fundamentals


def test_the_fixture_holds_only_made_up_tickers():
    replay_cfg = record()["replay"]
    for key in ("bars", "fundamentals"):
        assert {r["symbol"] for r in rows(repo_path(replay_cfg[key]))} <= {f"T{i:02d}" for i in range(1, 100)}
    assert all(FIXTURE_TICKER.fullmatch(r["instrument"].removeprefix("US:"))
               for r in rows(repo_path(replay_cfg["expected_orders"])))
    dates = [r["date"] for r in rows(repo_path(replay_cfg["bars"]))]
    assert epoch(min(dates)) >= epoch(replay_cfg["start"]) - replay_cfg["prefetch_days"] * DAY
    assert epoch(max(dates)) <= epoch(replay_cfg["end"]), "the stub serves every bar, so none may pass the end"


def test_pin_symbols_replaces_only_the_symbols_list():
    from scripts.draw_us_universe import pin_symbols

    text = ("static:\n  strategy_type: low_pe   # keep me\n"
            "scanner:\n  instruments:\n    - [{exchange: US, symbols: [\"OLD\", \"LIST\"]}]\n  price_threshold: [5]\n")
    symbols = ["AAPL", "BRK.B", "NO", "ON", "YES"]
    pinned = pin_symbols(text, symbols)
    before, after = text.splitlines(), pinned.splitlines()
    assert len(before) == len(after)
    changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    assert changed == [4]
    assert yaml.safe_load(pinned)["scanner"]["instruments"] == [[{"exchange": "US", "symbols": symbols}]]
    with pytest.raises(ValueError):
        pin_symbols("static:\n  strategy_type: low_pe\n", ["AAPL"])
    with pytest.raises(ValueError):
        pin_symbols(text, [])


def test_is_stock_drops_preferreds_notes_warrants_units_and_rights_only():
    dropped = [("JPM-PC", "NYSE", "JPMorgan Chase & Co."), ("ETI-P", "NYSE", None), ("OXY-WT", "NYSE", None),
               ("XYZ-WS", "NYSE", None), ("ABC-U", "NYSE", None), ("CELG-RI", "NYSE", None), ("ABC-R", "NYSE", None),
               ("WTFCN", "NASDAQ", "Wintrust Financial Corporation"), ("VSECU", "NASDAQ", "VSE Corporation"),
               ("VFSWW", "NASDAQ", None), ("GENVR", "NASDAQ", "Gen Digital Inc. Contingent Value Rights"),
               ("TMUSL", "NASDAQ", "T-Mobile US, Inc."), ("SFB", "NYSE", "Stifel Financial Corp. 5.20% Senior Notes"),
               ("DTW", "NYSE", "DTE Energy Company Debentures"), ("UNMA", "NYSE", "Unum Group JR NOTE"),
               ("STRF", "NASDAQ", "Strategy Series A Perpetual Preferred Stock"), ("ABCD", "NYSE", "Example Capital Trust PFD"),
               ("HBANZ", "NASDAQ", "Huntington Bancshares Incorporated"), ("XYZ", "NYSE", "Example Inc. Warrants"),
               ("MGRB", "NYSE", "Affiliated Managers"), ("RWTQ", "NYSE", "Redwood Trust, Inc."),
               ("PMTW", "NYSE", "PennyMac Mortgage Investment Trust"),
               ("PFLA", "NYSE", "PennantPark Floating Rate Capital Ltd.")]
    kept = [("BRK-B", "NYSE", "Berkshire Hathaway Inc."), ("BF-A", "NYSE", None), ("MKC-V", "NYSE", None),
            ("MOG-A", "NYSE", None), ("PBR-A", "NYSE", None), ("UHAL-B", "NYSE", None), ("JPM", "NYSE", None),
            ("PCG", "NYSE", None), ("WTW", "NASDAQ", None), ("U", "NYSE", "Unity Software Inc."),
            ("GOOGL", "NASDAQ", "Alphabet Inc."), ("LBTYK", "NASDAQ", "Liberty Global plc"),
            ("RYAAY", "NASDAQ", "Ryanair Holdings plc"), ("WLYB", "NYSE", "John Wiley & Sons, Inc."),
            ("PFBC", "NASDAQ", "Preferred Bank"), ("ARM", "NASDAQ", "Arm Holdings plc American Depositary Shares"),
            ("WRB", "NYSE", "W. R. Berkley Corporation"), ("AMG", "NYSE", "Affiliated Managers Group, Inc.")]
    assert [s for s, ex, name in dropped if is_stock(s, ex, name)] == []
    assert [s for s, ex, name in kept if not is_stock(s, ex, name)] == []


def test_the_draw_reads_every_us_row_floors_the_cap_and_flags_every_issuer_with_another_symbol(
        monkeypatch, tmp_path, capsys):
    # NOTE is a note under an issuer-only name; its issuer's common SMOL sits below the floor.
    rows = [("ACME", "NYSE", "Acme Corp.", "1", 5e9),
            ("ACMN", "NYSE", "Acme Corp. 6.50% Senior Notes due 2030", "1", 5e9),
            ("BETA", "NASDAQ", "Beta Inc.", "3", 1e9), ("GAMA", "NYSE", "Gamma Corp 5.875% due 2079", None, 4e9),
            ("NOTE", "NYSE", "Small Trust", "2", 2.5e9), ("SMOL", "NYSE", "Small Trust", "2", 3e8),
            ("TINY", "NASDAQ", "Tiny Inc.", "4", None)]
    drawn = pl.DataFrame(rows, schema=["symbol", "exchange", "companyName", "cik", "marketCap"], orient="row")

    def profile(sql, fmt):  # serves only the columns the query names, and only as parquet
        assert fmt == "parquet"
        return parquet_bytes(drawn.select(re.search(r"SELECT (.+?) FROM", sql)[1].split(", ")))
    sent = stub_queries(monkeypatch, profile)
    config = tmp_path / "config.yaml"
    config.write_text("scanner:\n  instruments:\n    - [{exchange: US, symbols: [\"OLD\"]}]\n")
    monkeypatch.setattr("sys.argv", ["draw_us_universe.py", "--config", str(config)])
    draw_us_universe.main()
    (sql,) = sent
    assert "marketCap" not in sql.split("WHERE", 1)[1], "a cap filter in SQL hides a below-floor sibling"
    assert read_config(str(config))["scanner"]["instruments"] == [[{"exchange": "US", "symbols": ["ACME", "BETA", "NOTE"]}]]
    assert capsys.readouterr().err.splitlines()[-1] == "share an issuer, check by hand: ACME NOTE"
