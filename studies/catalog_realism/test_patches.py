"""The study-time patches of the engine before 2026-12, which this engine refuses.

What the patches did to each generator, the engine now does with exit.exit_fill and
static.fundamentals_lag_days; tests/test_tradeable_exits.py and tests/test_fundamentals_lag.py hold the
scenarios these tests ran against the patched engine.
"""
import pytest

import patches
from engine.signals import base


@pytest.mark.parametrize("strategy", sorted(patches.SNIPPETS))
def test_no_next_open_patch_applies_to_this_engine_and_the_registry_stays(strategy):
    before = dict(base._STRATEGY_REGISTRY)
    with pytest.raises(patches.PatchError, match="exit.exit_fill"):
        with patches.next_open(strategy):
            pass
    assert base._STRATEGY_REGISTRY == before


def test_the_lag_patch_finds_no_binding_and_refuses():
    with pytest.raises(patches.PatchError, match="fundamentals_lag_days"):
        with patches.lag(60):
            pass


def test_apply_refuses_a_missing_or_doubled_snippet():
    with pytest.raises(patches.PatchError):
        patches.apply("a b c", [("x", "zz", "yy")])
    with pytest.raises(patches.PatchError):
        patches.apply("a b a", [("x", "a", "y")])
    assert patches.apply("a b c", [("x", "b", "y")]) == "a y c"


def test_source_hashes_name_the_engine_files():
    hashes = patches.source_hashes()
    assert set(hashes) == set(patches.SNIPPETS) and all(len(h) == 64 for h in hashes.values())
