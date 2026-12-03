#!/usr/bin/env python3
"""Read the NSE split calendar into the snapshot cache, with the query the repaired provider sends.

Usage: fetch_splits.py --out DIR --cache DIR [--replay-only]
The summary uses it to list the trades that span a split nse_charting_day still prints raw.
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]

import cache  # noqa: E402
from engine import charting_repairs  # noqa: E402
from lib.cr_client import CetaResearch  # noqa: E402

SPLITS_QUERY = dict(timeout=600, limit=200000, verbose=False, format="parquet")


def splits_key():
    return cache.key(charting_repairs.SPLITS_SQL, SPLITS_QUERY["format"], SPLITS_QUERY["limit"])


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    p.add_argument("--cache", required=True)
    p.add_argument("--replay-only", action="store_true")
    a = p.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    meta = {"strategy": "splits"}
    try:
        with cache.installed(a.cache, replay_only=a.replay_only) as stats:
            meta["cache"] = stats
            CetaResearch().query(charting_repairs.SPLITS_SQL, **SPLITS_QUERY)
        meta.update(cache.entry_meta(a.cache, splits_key()))
    except Exception as e:
        meta["error"] = f"{type(e).__name__}: {str(e)[:300]}"
        raise
    finally:
        with open(os.path.join(a.out, "meta.json"), "w") as f:
            json.dump(meta, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
