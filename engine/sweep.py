"""Run independent EOD simulations with bounded inputs and a fresh portfolio per config."""

import mmap
import multiprocessing
import os
import pickle
import sys
import tempfile
import time
from collections import deque
from concurrent.futures import Future, ProcessPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import polars as pl

from engine import hosted, simulator


class Outcome(NamedTuple):
    days: list
    trades: list
    missing_liquidity: int
    orders: int
    start: float
    end: float


class _Pending(NamedTuple):
    config_id: str
    combo: tuple
    future: Future
    stats: Path
    orders: Path


def _simulate(context, orders, stats, sim, config_id):
    start = time.time()
    days, _, snapshot, _, trades = simulator.process(context, orders, stats, {}, sim, config_id)
    return Outcome(days, trades, len(snapshot.get("missing_avg_txn_events", ())), len(orders), start, time.time())


def _write_stats(stats, path):
    """Store the numeric columns once. Pickle keeps the shared lookup and any nullable Series intact."""
    with path.open("wb") as data, path.with_suffix(".index").open("wb") as index:
        def column(obj):
            if isinstance(obj, memoryview):
                offset = data.tell()
                data.write(obj)
                return offset, data.tell(), obj.format

        writer = pickle.Pickler(index, protocol=pickle.HIGHEST_PROTOCOL)
        writer.persistent_id = column
        writer.dump(stats)


@lru_cache(maxsize=1)
def _read_stats(path):
    """Workers map the parent's private, read-only columns once per scanner universe."""
    with path.open("rb") as data, path.with_suffix(".index").open("rb") as index:
        reader = pickle.Unpickler(index)
        if path.stat().st_size:
            columns = memoryview(mmap.mmap(data.fileno(), 0, access=mmap.ACCESS_READ))

            def column(ref):
                start, end, fmt = ref
                return columns[start:end].cast(fmt)

            reader.persistent_load = column
        return reader.load()


def _worker(context, orders_path, stats_path, sim, config_id):
    return _simulate(context, pl.read_ipc(orders_path, memory_map=True), _read_stats(stats_path), sim, config_id)


def _workers(limit, count):
    # A daemon can't start children, and spawn can't re-import a script read from stdin.
    script = getattr(sys.modules["__main__"], "__file__", None)
    if count == 1 or multiprocessing.current_process().daemon or script == "<stdin>":
        return 1
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    if hosted.is_hosted():
        # The hosted wrapper sets the Polars thread count to the run's allocation.
        limit = min(limit, pl.thread_pool_size())
    return max(1, min(limit, count, cpus or 1))


def simulate(context, groups, count):
    """Each group shares one ranked frame. Consume at most two jobs per worker ahead of the caller."""
    workers = _workers(context["multiprocessing_workers"], count)
    context = {**context, "record_positions": False}
    if workers == 1:
        for stats, orders, configs in groups:
            for config_id, combo in configs:
                yield config_id, combo, _simulate(context, orders, stats, combo[-1], config_id)
        return

    pending = deque()

    def receive():
        job = pending.popleft()
        outcome = job.future.result()
        # Jobs sharing an input are consecutive. Release it once the last reader has returned.
        if not pending or pending[0].orders != job.orders:
            job.orders.unlink()
        if os.name == "posix" and pending and pending[0].stats != job.stats:
            # On Windows the worker may still have the file mapped until pool shutdown.
            job.stats.unlink()
            job.stats.with_suffix(".index").unlink()
        return job.config_id, job.combo, outcome

    # Polars has already started threads in the parent, so workers must start fresh.
    with tempfile.TemporaryDirectory() as folder, ProcessPoolExecutor(
        max_workers=workers, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        previous = None
        for i, (stats, orders, configs) in enumerate(groups):
            if stats is not previous:
                stats_path = Path(folder, f"stats-{i}")
                _write_stats(stats, stats_path)
                previous = stats
            orders_path = Path(folder, f"orders-{i}.arrow")
            orders.write_ipc(orders_path)
            for config_id, combo in configs:
                future = pool.submit(_worker, context, orders_path, stats_path, combo[-1], config_id)
                pending.append(_Pending(config_id, combo, future, stats_path, orders_path))
                if len(pending) >= 2 * workers:
                    yield receive()
        while pending:
            yield receive()
