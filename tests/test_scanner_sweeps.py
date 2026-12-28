"""A scanner must pick the same portfolio alone and in a sweep."""

import json
import sqlite3

import polars as pl
import pytest

from engine import pipeline
from engine.data_provider import CRDataProvider
from tests import synth
from tests.api_stub import parquet_bytes, stub_queries


class ListedProvider(synth.Provider):
    def fetch_ohlcv(self, *, symbols, **kwargs):
        self.symbols = symbols
        bars = super().fetch_ohlcv(symbols=symbols, **kwargs)
        return bars.filter(pl.col("symbol").is_in(symbols)) if symbols else bars


def run(tmp_path, cfg, provider):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    return pipeline.run_pipeline(str(path), provider)


@pytest.mark.parametrize("strategy", ["factor_composite", "low_pe", "trending_value"])
def test_scanners_rank_and_hold_independently(tmp_path, monkeypatch, strategy):
    calls = stub_queries(monkeypatch, lambda *args: parquet_bytes(synth.fundamentals()))
    cfg = synth.default_config(strategy)
    cfg["entry"]["max_stocks" if strategy == "low_pe" else "top_n_stocks"] = [1]
    if strategy == "factor_composite":
        cfg["entry"]["regime_filter_sma"] = [20]
    groups = [[{"exchange": "NSE", "symbols": symbols}]
              for symbols in (synth.SYMBOLS[1:6], [], synth.SYMBOLS[2:])]
    cfg["scanner"]["instruments"] = groups
    provider = ListedProvider(synth.bars({("S6", 410): 0.6}))
    sweep = run(tmp_path, cfg, provider)
    assert provider.symbols is None and len(calls) == 1
    assert len(sweep.configs) == len(groups)
    for i, group in enumerate(groups, 1):
        params, result = sweep.configs[i - 1]
        assert sweep.param_values[params["config_id"]]["scanner"]["instruments"] == group
        cfg["scanner"]["instruments"] = [group]
        (_, alone), = run(tmp_path, cfg, provider).configs
        assert alone.trades and result.trades == alone.trades
        assert result.equity_curve == alone.equity_curve


def test_a_listed_sweep_doesnt_use_another_scanners_market_breadth(tmp_path):
    cfg = synth.default_config("eod_breakout")
    cfg["entry"].update(internal_regime_sma_period=[0], direction_score=[{"n_day_ma": 3, "score": 0.8}])
    groups = [[{"exchange": "NSE", "symbols": symbols}] for symbols in (["S0"], ["S1", "S2", "S3"])]
    cfg["scanner"]["instruments"] = groups
    # S0 stops trading early. The other scanner mustn't extend its valuation dates.
    bars = synth.bars().filter((pl.col("symbol") != "S0") | (pl.col("date_epoch") < synth.day(724)))
    provider = ListedProvider(bars)
    sweep = run(tmp_path, cfg, provider)
    assert set(provider.symbols) == {"S0", "S1", "S2", "S3"}
    assert len(sweep.configs) == 2
    for group, (_, result) in zip(groups, sweep.configs):
        cfg["scanner"]["instruments"] = [group]
        (_, alone), = run(tmp_path, cfg, provider).configs
        assert alone.trades and result.trades == alone.trades
        assert result.equity_curve == alone.equity_curve


@pytest.mark.parametrize("exchange", ["NASDAQ", "NYSE", "AMEX"])
@pytest.mark.parametrize("listed", [True, False])
def test_us_venue_filters_prices_and_matches_fundamentals(tmp_path, monkeypatch, exchange, listed):
    db = sqlite3.connect(":memory:")
    db.execute("ATTACH ':memory:' AS fmp")
    db.execute("CREATE TABLE fmp.stock_eod(symbol, dateEpoch, open, high, low, close, volume)")
    db.execute("CREATE TABLE fmp.profile(symbol, exchange)")
    db.executemany("INSERT INTO fmp.profile VALUES (?, ?)", [("S0", "OTC"), ("S1", exchange), ("S2", exchange)])
    bars = synth.bars().filter(pl.col("symbol").is_in(["S0", "S1", "S2"]))
    db.executemany("INSERT INTO fmp.stock_eod VALUES (?, ?, ?, ?, ?, ?, ?)",
                   bars.select("symbol", "date_epoch", "open", "high", "low", "close", "volume").iter_rows())

    def answer(sql, fmt):
        if "fmp.key_metrics" in sql:
            return parquet_bytes(synth.fundamentals().with_columns(pl.col("symbol").str.strip_suffix(".NS")))
        return parquet_bytes(pl.read_database(sql, db))

    sent = stub_queries(monkeypatch, answer)
    cfg = synth.default_config("low_pe")
    cfg["static"]["data_provider"] = "cr"
    cfg["scanner"]["instruments"] = [[{"exchange": exchange, "symbols": ["S0", "S1"] if listed else []}]]
    sweep = run(tmp_path, cfg, CRDataProvider(format="parquet"))
    (_, result), = sweep.configs
    assert {t["symbol"] for t in result.trades} == ({"US:S1"} if listed else {"US:S1", "US:S2"})
    assert all(f"p.exchange IN ('{exchange}')" in sql for sql in sent if "fmp.stock_eod" in sql)
