"""Snapshot cache for every query the engine sends, so all arms of a run read one data vintage.

`installed(dir)` wraps `lib.cr_client.CetaResearch.query` in this process. A miss runs the real query
and stores its raw return under dir (parquet bytes, or JSON rows) with a metadata file; a hit returns the
stored copy and makes no network call. The key is the SQL, format and row limit: timeout, memory and
threads don't change what comes back. With replay_only a miss raises, so a replay run can't fetch.

A fetch that may have been cut short raises RowCapHit and stores nothing: the server says it applied a
row limit, reports more rows than it returned, or returned as many rows as the limit allowed.
"""
import contextlib
import hashlib
import json
import os
import time

import polars as pl

from lib.cr_client import CetaResearch
from scripts.benchmark.child import row_count


class CacheMiss(RuntimeError):
    pass


class RowCapHit(RuntimeError):
    pass


def key(sql, fmt, limit):
    return hashlib.sha256(json.dumps([sql, fmt, limit]).encode()).hexdigest()[:24]


def entry_meta(cache_dir, k):
    with open(os.path.join(cache_dir, f"{k}.meta.json")) as f:
        return json.load(f)


def read_frame(cache_dir, k, columns=None):
    """A stored parquet result as a frame, or None when the snapshot doesn't hold it."""
    path = os.path.join(cache_dir, f"{k}.parquet")
    return pl.read_parquet(path, columns=columns) if os.path.exists(path) else None


def _store(cache_dir, k, result, fmt, meta):
    data = os.path.join(cache_dir, f"{k}.{fmt}")
    with open(data + ".tmp", "wb" if fmt == "parquet" else "w") as f:
        f.write(result) if fmt == "parquet" else json.dump(result, f)
    os.replace(data + ".tmp", data)
    with open(os.path.join(cache_dir, f"{k}.meta.json"), "w") as f:
        json.dump(meta, f, indent=1)


def _load(cache_dir, k, fmt):
    path = os.path.join(cache_dir, f"{k}.{fmt}")
    if not os.path.exists(path):
        return None
    with open(path, "rb" if fmt == "parquet" else "r") as f:
        return f.read() if fmt == "parquet" else json.load(f)


@contextlib.contextmanager
def installed(cache_dir, replay_only=False):
    """Yield the run's cache stats: hits, misses and the keys it read, in order."""
    os.makedirs(cache_dir, exist_ok=True)
    stats = {"hits": 0, "misses": 0, "keys": []}
    orig_query, orig_poll = CetaResearch.query, CetaResearch._poll

    def poll(self, task_id, *a, **kw):
        task = orig_poll(self, task_id, *a, **kw)
        self._last_task = task
        return task

    def query(self, sql, timeout=300, limit=100000, format="json", verbose=False,
              memory_mb=None, threads=None, disk_mb=None):
        k = key(sql, format, limit)
        stats["keys"].append(k)
        hit = _load(cache_dir, k, format)
        if hit is not None:
            stats["hits"] += 1
            return hit
        if replay_only:
            raise CacheMiss(f"snapshot miss for query {k} in a replay-only run")
        result = orig_query(self, sql, timeout=timeout, limit=limit, format=format, verbose=verbose,
                            memory_mb=memory_mb, threads=threads, disk_mb=disk_mb)
        task = getattr(self, "_last_task", {}) or {}
        rows, server_rows = row_count(result), task.get("rowCount")
        if task.get("rowLimitApplied") or rows >= limit or (server_rows is not None and server_rows > rows):
            raise RowCapHit(f"query {k}: {rows} rows returned, server count {server_rows}, limit {limit}")
        _store(cache_dir, k, result, format, {
            "sql": sql, "format": format, "limit": limit, "rows": rows, "server_row_count": server_rows,
            "fetched_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        stats["misses"] += 1
        return result

    CetaResearch.query, CetaResearch._poll = query, poll
    try:
        yield stats
    finally:
        CetaResearch.query, CetaResearch._poll = orig_query, orig_poll
