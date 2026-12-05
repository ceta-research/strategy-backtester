"""Simulate a sweep's combinations on forked worker processes.

Polars' thread pool doesn't survive fork: a forked child that calls polars waits for threads that no longer
exist. So the parent does every polars step (ranking included), and a worker gets one combination's orders as
plain dicts and runs simulator.process on Rows, which answers the calls process makes on its orders frame. The
workers are forked after gc.freeze(), so the stats dict and the tick data are shared copy-on-write: the
collector never walks them in a worker, and a worker copies only the pages it writes.
"""

import gc
import multiprocessing
import pickle
import warnings
from collections import deque
from concurrent.futures import ProcessPoolExecutor

from engine import simulator

_shared = {}  # what the workers inherit at fork: the run's context and stats dict


class Rows:
    """A combination's orders as dicts, read the way simulator.process reads its polars frame."""

    def __init__(self, rows):
        self.rows = rows

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, column):
        return _Values([r[column] for r in self.rows])

    def to_dicts(self):
        return self.rows


class _Values:
    def __init__(self, values):
        self.values = values

    def unique(self):
        return _Values(list(dict.fromkeys(self.values)))

    def to_list(self):
        return self.values


def _simulate(rows_pickle, sim_config, config_id):
    rows = pickle.loads(rows_pickle)
    out = simulator.process(_shared["context"], Rows(rows), _shared["stats"], {}, sim_config, config_id)
    return out[0], out[4]  # day_wise_log, trade_log: all a sweep row is built from


def _submit(pool, frame, sim_config, config_id):
    # Pickled here, so the parent holds each in-flight job as bytes, not as a list of dicts.
    rows_pickle = pickle.dumps(frame.to_dicts(), protocol=pickle.HIGHEST_PROTOCOL)
    with warnings.catch_warnings():
        # The first submit forks the workers. Python warns that fork() in a process with threads may deadlock
        # the child: true of polars' threads, which is why the workers never call polars.
        warnings.filterwarnings("ignore", message=r".*use of fork\(\) may lead to deadlocks.*")
        return pool.submit(_simulate, rows_pickle, sim_config, config_id)


def simulate(context, stats, jobs, workers):
    """Yield (day_wise_log, trade_log) for each (ranked orders frame, sim config, config id) in jobs, in order.

    jobs is read lazily: at most 2 x workers combinations are in flight, so a worker that finishes finds its next
    job queued while the parent ranks, and the parent holds a few combinations' rows, not the whole sweep's. A worker's exception is raised here; a worker the kernel kills raises
    BrokenProcessPool. The workers are gone and the collector is as it was when this returns or raises.
    """
    _shared.update(context=context, stats=stats)
    gc.collect()
    gc.freeze()
    pool = ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("fork"))
    pending = deque()
    try:
        for frame, sim_config, config_id in jobs:
            if len(pending) == 2 * workers:
                yield pending.popleft().result()
            pending.append(_submit(pool, frame, sim_config, config_id))
        while pending:
            yield pending.popleft().result()
    except BaseException:
        # A failed or abandoned sweep: stop the workers rather than wait for them (one may never return).
        for process in list((pool._processes or {}).values()):
            process.kill()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        gc.unfreeze()
        _shared.clear()
