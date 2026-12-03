"""Run one config through the engine's own pipeline and keep the orders and bars its generator saw."""
import contextlib
import json
import os

import engine.pipeline as pipeline


@contextlib.contextmanager
def capture_orders():
    """Yield a dict that gains the generator, the bars it was given and the orders it returned."""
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
        box["generator"] = gen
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
