"""Each value a data provider puts into its SQL stays one string literal, whatever it holds."""

import os
import re
import sys
import types

import polars as pl
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.data_provider import BhavcopyDataProvider, CRDataProvider, NseChartingDataProvider  # noqa: E402
from scripts.parquet_providers import DuckDBParquetDataProvider  # noqa: E402
from scripts.verify_data_sources import KiteDataProvider, NativeNSEDataProvider  # noqa: E402
from tests.api_stub import stub_queries  # noqa: E402

PROVIDERS = {"cr": (CRDataProvider, ".NS"), "bhavcopy": (BhavcopyDataProvider, ""),
             "nse_charting": (NseChartingDataProvider, ""), "duckdb": (DuckDBParquetDataProvider, ".NS"),
             "native_nse": (NativeNSEDataProvider, ""), "kite": (KiteDataProvider, "")}


@pytest.fixture
def sent(monkeypatch):
    """The SQL each provider sends, in order. Every query gets no rows."""
    queries = stub_queries(monkeypatch, lambda sql, fmt: b"" if fmt == "parquet" else [])

    def execute(sql):
        queries.append(sql)
        return types.SimpleNamespace(fetch_arrow_table=lambda: pl.DataFrame().to_arrow())
    con = types.SimpleNamespace(execute=execute, close=lambda: None)
    monkeypatch.setitem(sys.modules, "duckdb", types.SimpleNamespace(connect=lambda: con))
    return queries


def fetch(name, symbols, folder="/bars"):
    cls, suffix = PROVIDERS[name]
    provider = cls(folder) if name == "duckdb" else cls()
    provider.fetch_ohlcv(["NSE"], symbols=symbols, start_epoch=1577836800, end_epoch=1577923200, prefetch_days=0)
    return suffix


@pytest.mark.parametrize("name", PROVIDERS)
@pytest.mark.parametrize("symbols,literals", [
    (["O'X"], "'O''X{0}'"),
    (["X') OR ('a'='a"], "'X'') OR (''a''=''a{0}'"),
    (["RELIANCE", "M&M", "BAJAJ-AUTO"], "'RELIANCE{0}', 'M&M{0}', 'BAJAJ-AUTO{0}'"),
    (["aBc"], "'aBc{0}'"),
    ([532540], "'532540{0}'"),
])
def test_each_symbol_is_one_literal(name, symbols, literals, sent):
    suffix = fetch(name, symbols)
    assert len(sent) == 1
    clause = re.search(r"(?:symbol|SYMBOL) IN \((.*)\)\n", sent[0])
    assert clause.group(1) == literals.format(suffix)


def test_a_folder_with_a_quote_is_one_literal(sent):
    fetch("duckdb", ["RELIANCE"], folder="/it's/bars")
    files = os.path.join("/it''s/bars", "*.parquet")
    assert f"read_parquet('{files}', union_by_name=true)" in sent[0]
