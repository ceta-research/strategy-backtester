"""Run one config through the engine's own pipeline and keep the orders and bars its generator saw."""
import contextlib
import json
import os
import subprocess

import engine.pipeline as pipeline

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ENGINE_PATHS = ("engine", "lib", "run.py")  # what a run of the engine depends on


def git(*args):
    return subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True).stdout.strip()


def engine_trees(ref="HEAD"):
    """The git object of each engine path at ref: equal trees mean the same engine."""
    return {p: git("rev-parse", f"{ref}:{p}") for p in ENGINE_PATHS}


@contextlib.contextmanager
def capture_orders():
    """Yield a dict that gains the bars the generator was given and the orders it returned."""
    box = {}
    orig = pipeline.get_signal_generator

    def get(strategy_type):
        gen = orig(strategy_type)
        inner = gen.generate_orders

        def generate_orders(context, df_tick_data):
            box["bars"] = df_tick_data
            box["orders"] = inner(context, df_tick_data)
            return box["orders"]

        gen.generate_orders = generate_orders
        return gen

    pipeline.get_signal_generator = get
    try:
        yield box
    finally:
        pipeline.get_signal_generator = orig


def write_config(cfg, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "pipeline_config.json")
    with open(path, "w") as f:
        json.dump(cfg, f)
    return path


def run_config(cfg, provider, out_dir, capture=True):
    """(sweep, box): run_pipeline on cfg written as JSON under out_dir, as the platform's wrapper writes it."""
    path = write_config(cfg, out_dir)
    if not capture:
        return pipeline.run_pipeline(path, data_provider=provider), {}
    with capture_orders() as box:
        sweep = pipeline.run_pipeline(path, data_provider=provider)
    return sweep, box
