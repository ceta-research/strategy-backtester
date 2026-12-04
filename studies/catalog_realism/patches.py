"""Study-time variants of the engine before 2026-12, applied in this process only. No engine file changes.

Since 2026-12 the engine does both itself (exit.exit_fill, static.fundamentals_lag_days), so both refuse it
with PatchError: next_open finds the generator's exit_fill key, and lag finds no binding. The arms that used
them run from 8338623 (arms.PRE_DEFAULTS).

next_open(strategy): low_pe, factor_composite and trending_value fill a stop that triggers on a close at
that same close, and quality_dip_tiered's and enhanced_breakout's exit walks get no opens. The patch edits a
few lines of the module's source, which must each occur once and only once, execs it into a new module
object, and lets that module register its generator under the strategy's name until the context ends. A
stop then fills at the next bar's open, unless that bar is missing or the trigger day is already the
order's planned exit day (low_pe and factor_composite's next rebalance, trending_value's rebalance day),
whose close was the exit either way. quality_dip_tiered and enhanced_breakout take the engine's own
next-open path, which moves their max-hold exits too, as momentum_cascade's exit_fill does.

lag(days): sets FILING_LAG_DAYS in the three fundamentals modules (each reads its own binding when it
screens) and in the module of every registered generator that holds one, a patched copy included.
"""
import contextlib
import hashlib
import importlib
import inspect
import types

from engine.signals import base

LAG_READERS = {"low_pe": ["screen_at_date"], "trending_value": ["quality_screen", "growth_rank"],
               "factor_composite": ["compute_fundamental_scores"]}  # the FY strategies and the screens that lag


class PatchError(RuntimeError):
    pass


def _fill(indent, target, epochs, opens, keep_day=None, trigger="epochs[j]"):
    """Lines that set target to (trigger day, close), or to the next bar's (epoch, open) when it exists."""
    keep = f"{trigger} != {keep_day} and " if keep_day else ""
    return (f"{indent}{target} = {trigger}, c\n"
            f"{indent}if {keep}j + 1 < len({epochs}) and ({opens}[j + 1] or 0) > 0:\n"
            f"{indent}    {target} = {epochs}[j + 1], {opens}[j + 1]\n")


_I32, _I36 = " " * 32, " " * 36
_REBALANCE_STOP = _fill(_I32, "actual_exit_epoch, actual_exit_price", "epochs", 'daily["opens"]', "exit_date")
_EXIT_BARS_OPENS = ("exit_bars_opens", '"closes": g["close"].to_list(),\n',
                    '"closes": g["close"].to_list(),\n                    "opens": g["open"].to_list(),\n')


def _walk_with_opens(recovery):
    flag = f"require_peak_recovery={recovery},"
    return "walk_with_opens", flag, f'{flag} opens=ed["opens"],'


SNIPPETS = {
    "low_pe": [("stop", f"{_I32}actual_exit_epoch = epochs[j]\n{_I32}actual_exit_price = c\n{_I32}break\n",
                f"{_REBALANCE_STOP}{_I32}break\n")],
    "factor_composite": [("stop", f"{_I32}# Stop loss hit\n{_I32}actual_exit_epoch = epochs[j]\n"
                                  f"{_I32}actual_exit_price = c\n{_I32}break\n",
                          f"{_REBALANCE_STOP}{_I32}break\n")],
    "trending_value": [
        ("rebalance_stop", f"{_I36}stopped_out.append((inst, ep, c))\n",
         _fill(_I36, "fill", 'daily["epochs"]', 'daily["opens"]', "reb_epoch", trigger="ep")
         + f"{_I36}stopped_out.append((inst, *fill))\n"),
        ("final_walk_stop", f"{_I32}exit_ep = ep\n{_I32}exit_px = c\n{_I32}break\n",
         _fill(_I32, "exit_ep, exit_px", 'daily["epochs"]', 'daily["opens"]', trigger="ep") + f"{_I32}break\n"),
    ],
    "quality_dip_tiered": [_EXIT_BARS_OPENS, _walk_with_opens(True)],
    "enhanced_breakout": [_EXIT_BARS_OPENS, _walk_with_opens(False)],
}


def apply(src, snippets):
    for name, old, new in snippets:
        n = src.count(old)
        if n != 1:
            raise PatchError(f"patch {name}: its snippet occurs {n} times, not once")
        src = src.replace(old, new)
    return src


def _module(strategy):
    return importlib.import_module(f"engine.signals.{strategy}")


def source_hashes():
    """sha256 of each patched module's source as the engine has it."""
    return {s: hashlib.sha256(inspect.getsource(_module(s)).encode()).hexdigest() for s in SNIPPETS}


@contextlib.contextmanager
def next_open(strategy):
    """Yield the patched module; its generator is the registered one until the context ends."""
    if "exit_fill" in base._STRATEGY_REGISTRY[strategy].build_exit_config({}):
        raise PatchError(f"{strategy} fills at the next open itself (exit.exit_fill)")
    mod = _module(strategy)
    src = apply(inspect.getsource(mod), SNIPPETS[strategy])
    copy = types.ModuleType(f"{mod.__name__}_next_open")
    copy.__file__ = mod.__file__
    saved = dict(base._STRATEGY_REGISTRY)
    try:
        exec(compile(src, f"<{strategy} with next-open stop fills>", "exec"), copy.__dict__)
        yield copy
    finally:
        base._STRATEGY_REGISTRY.clear()
        base._STRATEGY_REGISTRY.update(saved)


@contextlib.contextmanager
def lag(days):
    spaces = {id(g): g for g in [vars(_module(m)) for m in LAG_READERS]
              + [cls.generate_orders.__globals__ for cls in base._STRATEGY_REGISTRY.values()]
              if "FILING_LAG_DAYS" in g}
    if not spaces:
        raise PatchError("no FILING_LAG_DAYS binding: this engine reads static.fundamentals_lag_days")
    saved = [(g, g["FILING_LAG_DAYS"]) for g in spaces.values()]
    for g in spaces.values():
        g["FILING_LAG_DAYS"] = days
    try:
        yield
    finally:
        for g, value in reversed(saved):
            g["FILING_LAG_DAYS"] = value
