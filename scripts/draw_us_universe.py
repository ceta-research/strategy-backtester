"""Pin the current US Low P/E universe in the rule config. Requires CR_API_KEY.

Run from the repo root. Check the printed symbols that share an issuer: a note, unit or preferred
under a plain symbol goes in NOT_STOCK_SYMBOLS, then run it again. Update universe.count and
universe.as_of in rule.json, then append a revision with the printed config_sha256, date and a note.
"""

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import polars as pl
import yaml

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.config_loader import SYMBOL
from lib.cr_client import CetaResearch

SQL = """
SELECT symbol, exchange, companyName, cik, marketCap FROM fmp.profile
WHERE exchange IN ('NASDAQ', 'NYSE', 'AMEX')
  AND isActivelyTrading AND NOT isEtf AND NOT isFund
ORDER BY symbol
"""

MIN_CAP = 1e9  # the profile market cap floor

# fmp.profile has no type column, and a preferred, note or warrant carries its issuer's market cap.
DASH_SUFFIX = re.compile(r"-(P[A-Z]?|WT|WS|U|RI?)$")  # preferreds, warrants, units, rights
# NASDAQ's fifth letter: G-I convertible notes, L mostly notes, M-P preferreds, R rights,
# T with warrants, U units, W warrants, Z other. A, B, K and Y (share classes, ADRs) stay.
NASDAQ_FIFTH = re.compile(r"^[A-Z]{4}[GHILMNOPRTUWZ]$")
COMMON_FIFTH = {"GOOGL"}
NOT_STOCK_NAME = re.compile(r"\d\s?%|\bnotes?\b|\bdebentures?\b|\bwarrants?\b|\bpfd\b|preferred stock", re.I)
# Notes, units and preferreds under a plain symbol, found by hand among issuers with several symbols.
NOT_STOCK_SYMBOLS = frozenset({
    "AEFC", "AFGB", "AFGC", "AFGD", "AFGE", "APOS", "AQNB", "ASBA", "BEPI", "BIPI", "BMNP", "BNH",
    "CCZ", "DCBG", "DTB", "DTG", "DTK", "DUKU", "FGN", "HCXY", "KKRS", "MGR", "MGRB", "MGRD",
    "MGRE", "PFLA", "PMTW", "PPLC", "PRH", "PRS", "RWTQ", "RZC", "SOJC", "SOJD", "SOJE", "SOMN",
    "SONN", "SREA", "STRC", "STRK", "TRNI",
})


def is_stock(symbol: str, exchange: str, name: str | None) -> bool:
    """False for a preferred, note, warrant, unit or right, by its symbol or its name."""
    if DASH_SUFFIX.search(symbol) or symbol in NOT_STOCK_SYMBOLS:
        return False
    if exchange == "NASDAQ" and NASDAQ_FIFTH.match(symbol) and symbol not in COMMON_FIFTH:
        return False
    return not NOT_STOCK_NAME.search(name or "")


US_GROUP = re.compile(
    r"^( *)- \[\{exchange: US, symbols: \[[^\]\r\n]*\]\}\](?=[ \t]*(?:#.*)?\r?$)",
    re.MULTILINE,
)


def pin_symbols(text: str, symbols: list[str]) -> str:
    """Replace the single US group and verify that YAML preserves every symbol."""
    if not isinstance(symbols, list) or not symbols:
        raise ValueError("Expected a non-empty list of symbols")
    if any(not isinstance(s, str) or not re.fullmatch(SYMBOL, s) for s in symbols):
        raise ValueError("Invalid US symbol")
    if symbols != sorted(set(symbols)):
        raise ValueError("Symbols must be sorted and unique")

    group = f"- [{{exchange: US, symbols: {json.dumps(symbols)}}}]"
    pinned, count = US_GROUP.subn(lambda match: match[1] + group, text)
    if count != 1:
        raise ValueError("Expected exactly one US symbols line")
    try:
        instruments = yaml.safe_load(pinned)["scanner"]["instruments"]
    except (yaml.YAMLError, KeyError, TypeError) as exc:
        raise ValueError("Cannot read scanner.instruments from the updated config") from exc
    if instruments != [[{"exchange": "US", "symbols": symbols}]]:
        raise ValueError("Updated scanner.instruments does not match the US universe")
    return pinned


def select(drawn: pl.DataFrame) -> tuple[list[str], list[str]]:
    """The kept symbols, and those of them whose issuer has another US symbol of any market cap.

    A note can carry an issuer-only name and a cap far above its issuer's, as RWTQ beside RWT does.
    """
    shared_cik = pl.col("cik").is_not_null() & (pl.len().over("cik") > 1)
    drawn = drawn.with_columns(shared=shared_cik, stock=pl.Series(
        [is_stock(s, ex, name) for s, ex, name in drawn.select("symbol", "exchange", "companyName").iter_rows()],
        dtype=pl.Boolean))
    kept = drawn.filter(pl.col("stock") & (pl.col("marketCap") >= MIN_CAP))
    return kept["symbol"].to_list(), kept.filter("shared")["symbol"].to_list()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default="strategies/low_pe/us_rule/config.yaml")
    config = parser.parse_args().config

    text = config.read_bytes().decode("utf-8")
    data = CetaResearch().query(SQL, format="parquet")
    symbols, shared = select(pl.read_parquet(io.BytesIO(data)))
    print(f"share an issuer, check by hand: {' '.join(shared)}", file=sys.stderr)
    updated = pin_symbols(text, symbols).encode("utf-8")
    digest = hashlib.sha256(updated).hexdigest()
    today = datetime.now(timezone.utc).date().isoformat()

    tmp = tempfile.NamedTemporaryFile(dir=config.parent, delete=False)
    try:
        with tmp:
            tmp.write(updated)
        shutil.copymode(config, tmp.name)
        os.replace(tmp.name, config)
    finally:
        Path(tmp.name).unlink(missing_ok=True)

    print(f"count={len(symbols)} as_of={today} config_sha256={digest}")


if __name__ == "__main__":
    main()
