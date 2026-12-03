"""What produced a result: the engine and image, the resolved config, each data fetch, run time and memory.

A pipeline starts a Run once its data provider is built, and the Run is then the current one: every
CetaResearch.query that returns data while it is current adds a fetch to it, through the hook this module
puts in cr_client.QUERY_HOOKS. The current run is module state, not a client's, because signal modules
build their own clients. A pipeline decorated with finishes_run ends its run however it returns, and
SweepResult writes to_dict() as the result's "provenance" block.

The block holds no SQL, URL, key or error text, since a hosted run's result reaches its user as is.
"""

import functools
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timezone

from lib import cr_client

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATE_COLUMNS = ("date_epoch", "dateEpoch", "period_epoch", "trade_date", "date")  # period_epoch: fundamentals

_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"@(sha256:[0-9a-f]{64})$")
_COMMENT = re.compile(r"--[^\n]*")
_TABLE = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z_]\w*\.[A-Za-z_]\w*)\b(?!\s*\()", re.I)
_IN_CALL = re.compile(r"\b(?:EXTRACT|SUBSTRING|TRIM|OVERLAY)\s*\([^()]*$", re.I)
_NO_ENGINE = {"commit": None, "source": None, "dirty": None}
RUN_COST = ("started_at", "seconds", "peak_rss_mb", "peak_child_rss_mb")  # differ between any two runs

_current = None


def engine(root=ROOT):
    """The engine commit: HEAD when root is the top of a git checkout, else the image's ENGINE_SHA stamp."""
    try:
        if os.path.realpath(_git(root, "rev-parse", "--show-toplevel")) == os.path.realpath(root):
            head = _git(root, "rev-parse", "HEAD")
            dirty = bool(_git(root, "status", "--porcelain", "--untracked-files=no"))
            return {"commit": head, "source": "git", "dirty": dirty} if _SHA.fullmatch(head) else dict(_NO_ENGINE)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        with open(os.path.join(root, "ENGINE_SHA")) as f:
            stamp = f.read().strip()
    except OSError:
        stamp = ""
    return {"commit": stamp, "source": "ENGINE_SHA", "dirty": None} if _SHA.fullmatch(stamp) else dict(_NO_ENGINE)


def _git(root, *args):
    return subprocess.run(["git", "-C", root, *args], check=True, capture_output=True, text=True,
                          timeout=10).stdout.strip()


def image_digest(environ=os.environ):
    """The digest of the image the platform ran, from the ref its run wrapper sets; the ref isn't kept."""
    found = _DIGEST.search(environ.get("BACKTESTER_IMAGE", ""))
    return found.group(1) if found else None


def json_copy(value):
    """value as JSON reads it back: a deep copy that json.dump can write, a date as its string."""
    return json.loads(json.dumps(value, default=str))


def tables(sql):
    """The schema-qualified tables a query names after FROM or JOIN, lower-cased, each once, in order."""
    sql = _COMMENT.sub("", sql)
    names = []
    for m in _TABLE.finditer(sql):
        name = m.group(1).lower()
        if not _IN_CALL.search(sql, 0, m.start()) and name not in names:
            names.append(name)
    return names


def counts(data):
    """Rows in a query's data, and the first and last date of its first date column (None when it has none).
    Parquet is read from its footer and that one column only, before the caller parses the whole result."""
    if not data:
        return 0, None, None
    if isinstance(data, str):
        return max(len(data.splitlines()) - 1, 0), None, None
    if isinstance(data, (bytes, bytearray)):
        return _parquet_counts(data)
    col = next((c for c in DATE_COLUMNS if c in data[0]), None)
    values = [r.get(col) for r in data if r.get(col) is not None] if col else []
    return len(data), *((_as_date(min(values)), _as_date(max(values))) if values else (None, None))


def _parquet_counts(data):
    import io
    import polars as pl

    frame = pl.scan_parquet(io.BytesIO(data))
    col = next((c for c in DATE_COLUMNS if c in frame.collect_schema().names()), None)
    span = [pl.col(col).min().alias("first"), pl.col(col).max().alias("last")] if col else []
    rows, *dates = frame.select(pl.len(), *span).collect().row(0)
    first, last = dates or (None, None)
    return rows, _as_date(first), _as_date(last)


def _as_date(value):
    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10]
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(int(value), tz=timezone.utc).strftime("%Y-%m-%d")
    return str(value)[:10]


def truncated(rows, limit, task):
    """True when a fetch was cut: it returned exactly its own row limit, the API says a row limit applied, or
    the API counted more rows than came back. False when none of that holds and the API says no limit
    applied; None when the API says nothing. The data API doesn't apply a query's own limit today (3 Dec
    2026: a limit of 1,000 returned 129,952 rows), so more rows than the limit means it wasn't applied, and a
    tier limit not applied says nothing of the query's own limit."""
    task = task or {}
    flag, server_rows = task.get("rowLimitApplied"), task.get("rowCount")
    if flag is True:
        return True
    if rows is None:
        return None
    if rows == limit or (isinstance(server_rows, int) and server_rows > rows):
        return True
    return False if flag is False else None


def fetch_record(sql, data, limit, task_id, task):
    """One fetch: its tables, rows, first and last date, whether it was cut, and its data API task."""
    try:
        rows, first, last = counts(data)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:  # unreadable data; polars panics are BaseException
        rows = first = last = None
    return {"tables": tables(sql), "rows": rows, "first_date": first, "last_date": last,
            "truncated": truncated(rows, limit, task), "task_id": task_id}


def record_fetch(sql, data, limit, task_id, task):
    """The query hook: add a fetch to the current run, if there is one."""
    if _current is not None:
        _current.fetches.append(fetch_record(sql, data, limit, task_id, task))


def peak_memory():
    """Peak resident memory in MiB of this process since it started, and of its largest finished child
    (pool workers, pages shared with this process included; locally also the git lookups), or None each."""
    try:
        import resource
    except ImportError:
        return None, None
    per_mib = 1024 * 1024 if sys.platform == "darwin" else 1024  # ru_maxrss: bytes on macOS, KiB on Linux
    return tuple(round(resource.getrusage(who).ru_maxrss / per_mib, 1)
                 for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))


class Run:
    """One pipeline run's provenance; the current run from its start until finish()."""

    def __init__(self, config, provider, root=ROOT, environ=os.environ):
        global _current
        self.config = json_copy(config)
        self.provider = provider
        self.engine, self.image_digest = engine(root), image_digest(environ)
        self.fetches = []
        self._started_at, self._start = time.time(), time.monotonic()
        self._seconds, self._peak = None, (None, None)
        _current = self

    def finish(self):
        """Freeze run time and peak memory, and stop recording fetches. Later calls change nothing."""
        global _current
        if self._seconds is None:
            self._seconds = round(time.monotonic() - self._start, 3)
            self._peak = peak_memory()
        if _current is self:
            _current = None

    def to_dict(self):
        self.finish()
        return {
            "engine": self.engine,
            "image_digest": self.image_digest,
            "provider": self.provider,
            "config": self.config,
            "fetches": self.fetches,
            "started_at": datetime.fromtimestamp(self._started_at, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "seconds": self._seconds,
            "peak_rss_mb": self._peak[0],
            "peak_child_rss_mb": self._peak[1],
        }


def without_run_cost(result):
    """A result dict with its provenance's run time and memory left out, to compare two runs' results."""
    if not result.get("provenance"):
        return result
    return {**result, "provenance": {k: v for k, v in result["provenance"].items() if k not in RUN_COST}}


def finishes_run(pipeline):
    """Decorate a pipeline function: the run it started ends when it returns, stops early or raises."""
    @functools.wraps(pipeline)
    def run(*args, **kwargs):
        try:
            return pipeline(*args, **kwargs)
        finally:
            if _current is not None:
                _current.finish()
    return run


cr_client.QUERY_HOOKS.append(record_fetch)
