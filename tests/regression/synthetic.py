"""Run the offline Momentum Cascade fixture for the PR snapshot comparison."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from engine.pipeline import run_pipeline
from tests import synth


def main():
    config = synth.default_config("momentum_cascade")
    config["static"]["benchmark"] = ""
    # Include losing trades so profit factor has a finite value.
    bars = synth.bars({("S6", 520): 0.7, ("S5", 630): 0.8})
    with TemporaryDirectory() as folder:
        path = Path(folder) / "config.json"
        path.write_text(json.dumps(config))
        sweep = run_pipeline(str(path), data_provider=synth.Provider(bars))

    if len(sweep.configs) != 1:
        raise ValueError(f"Expected one synthetic result, got {len(sweep.configs)}")
    sweep.save("results/regression/synthetic_momentum_cascade.json", catalog=False)


if __name__ == "__main__":
    main()
