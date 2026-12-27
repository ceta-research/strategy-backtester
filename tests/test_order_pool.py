"""A hosted eod_technical run must stop if an instrument's worker disappears."""

import os
import signal
import sys
import time
from functools import partial

import pytest

from engine import data_provider, order_generator
from engine.order_generator import generate_exit_attributes_for_instrument
from scripts.benchmark import cases, child, measure
from tests import synth


def _lose_result(instrument, *args, death):
    if death == "signal" and instrument == "NSE:S0":
        time.sleep(30)  # The parent must stop even while waiting for an earlier instrument.
    result = generate_exit_attributes_for_instrument(instrument, *args)
    if instrument == "NSE:S5":
        print(f"Worker stopping at {time.time()}", flush=True)
        if death == "signal":
            os.kill(os.getpid(), signal.SIGTERM)
        else:
            os._exit(0)  # Even a clean exit loses the task if it never returns.
    return result


def _run(out_dir, death):
    data_provider.NseChartingRepairedProvider = lambda: synth.Provider(synth.bars())
    order_generator.cpu_count = lambda: 3 if death == "signal" else 1
    order_generator.generate_exit_attributes_for_instrument = partial(_lose_result, death=death)
    child.run_hosted(cases.load_base("eod_technical"), out_dir)


@pytest.mark.skipif(os.name != "posix", reason="the timeout guard kills the whole process group")
@pytest.mark.parametrize("death", ["signal", "exit"])
def test_worker_death_ends_the_run_without_a_partial_result(tmp_path, death):
    cmd = [sys.executable, "-m", "tests.test_order_pool", str(tmp_path), death]
    log = tmp_path / "run.log"
    with log.open("w") as out:
        run = measure.measure(cmd, stdout=out, timeout=15)
    lines = log.read_text().splitlines()
    stopped = [float(line.split()[-1]) for line in lines if line.startswith("Worker stopping at ")]
    assert len(stopped) == 1, lines
    assert not run["timed_out"] and run["end"] - stopped[0] < 5
    assert run["exit"] == 1
    assert lines[-2].startswith("RunWarnings:"), lines
    assert lines[-1].startswith("BrokenProcessPool:"), lines
    assert not (tmp_path / "result.json").exists()


if __name__ == "__main__":
    _run(*sys.argv[1:])
