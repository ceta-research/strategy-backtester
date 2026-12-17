"""Pin the current US Low P/E universe in the rule config. Requires CR_API_KEY.

Run from the repo root. Update universe.count and universe.as_of in rule.json,
then append a revision with the printed config_sha256, date and a note.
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

# Preferreds, warrants, units and rights by suffix: fmp.profile has no type column, and a preferred
# carries its parent's market cap. Share classes such as BRK-B don't match.
NOT_A_STOCK = r"-(P[A-Z]?|WT|WS|U|RI?)$"

SQL = f"""
SELECT symbol FROM fmp.profile
WHERE exchange IN ('NASDAQ', 'NYSE', 'AMEX')
  AND isActivelyTrading AND NOT isEtf AND NOT isFund
  AND marketCap >= 1e9
  AND NOT regexp_matches(symbol, '{NOT_A_STOCK}')
ORDER BY symbol
"""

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default="strategies/low_pe/us_rule/config.yaml")
    config = parser.parse_args().config

    text = config.read_bytes().decode("utf-8")
    data = CetaResearch().query(SQL, format="parquet")
    symbols = pl.read_parquet(io.BytesIO(data))["symbol"].to_list()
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
