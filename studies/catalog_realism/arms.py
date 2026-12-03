"""The study's arms: what each one changes in a catalog default, and for which strategies.

`build(strategy, arm)` returns the arm's config (a copy of the form default from
scripts/benchmark/cases.load_base), the fundamentals lag to set, whether the next-open fill patch
applies, and the dotted config keys it is allowed to change. Epochs and prefetch stay ints, so an
arm meant to replay a snapshot sends the same SQL as the run that fetched it.
"""
import copy
import math
from dataclasses import dataclass, field

import patches
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from scripts.benchmark.cases import load_base

Y2011 = 1293840000  # 2011-01-01 UTC: the first year nse_charting_day is mostly split-adjusted
TRADING_TO_CALENDAR = 365 / 248  # NSE trades about 248 days a year
WARMUP_MARGIN_DAYS = 30

STRATEGIES = ["eod_breakout", "eod_technical", "factor_composite", "low_pe", "momentum_cascade",
              "quality_dip_tiered", "trending_value"]
FY = set(patches.LAG_READERS)
PATCHED_NEXT_OPEN = set(patches.SNIPPETS)
NEXT_OPEN = PATCHED_NEXT_OPEN | {"momentum_cascade"}  # eod_breakout and eod_technical already fill at the next open
LAG = {"L60": 60, "L120": 120, "L180": 180, "A": 120, "A60": 60}

# The longest look-back each default's signals, scanner and ranking read, as (trading rows, calendar days).
# W-min fetches from 2011 with only that much warm-up. eod_technical is absent: its scanner's 360-row
# n-day gain (engine/scanner.py) needs more than the form's 500-day prefetch already gives.
WARMUP = {
    "eod_breakout": (180, 0),        # simulation.order_ranking_window_days: a row shift (engine/ranking.py)
    "factor_composite": (126, 350),  # momentum_lookback_days in calendar days; vol_lookback_days in rows
    "momentum_cascade": (360, 0),    # order_ranking_window_days
    "quality_dip_tiered": (504, 0),  # two positive years of 252 rows each (signals/quality_dip_tiered.py)
    "trending_value": (125, 0),      # the scanner's turnover window; its signal reads fundamentals only
}

ARMS = ["B", "G1A", "W", "WMIN", "P", "L60", "L120", "L180", "X", "N", "NX", "A", "A60", "PL7", "PLM", "R"]


class NotApplicable(ValueError):
    pass


@dataclass
class Spec:
    cfg: dict
    lag: int | None = None
    next_open_patch: bool = False
    plain: bool = False
    expected_keys: set = field(default_factory=set)


def fetch_start(static):
    """The first epoch a run fetches: start minus prefetch, from a config's static section or a run's window."""
    return static["start_epoch"] - static["prefetch_days"] * DAY


def _fetches_before_2011(strategy):
    return fetch_start(load_base(strategy)["static"]) < Y2011


def wmin_prefetch(strategy):
    rows, days = WARMUP[strategy]
    return max(math.ceil(rows * TRADING_TO_CALENDAR), days) + WARMUP_MARGIN_DAYS


def applicable(arm):
    window = [s for s in STRATEGIES if _fetches_before_2011(s)]
    return {
        "W": window, "P": window,
        "WMIN": [s for s in window if s in WARMUP and wmin_prefetch(s) < load_base(s)["static"]["prefetch_days"]],
        "L60": sorted(FY), "L120": sorted(FY), "L180": sorted(FY), "A60": sorted(FY),
        "N": sorted(NEXT_OPEN), "NX": sorted(NEXT_OPEN),
    }.get(arm, list(STRATEGIES))


def _carries_window(strategy):
    """A and A60 take the 2011 window wherever W applies."""
    return strategy in applicable("W")


def comparator(strategy, arm):
    """The arm's comparator by its own run: A and A60 against the window they share (W, or B where W doesn't
    apply), every other arm against B. Rows a summary derives (B's slice, W against it) set their own."""
    return "W" if arm in ("A", "A60") and _carries_window(strategy) else "B"


def _set(cfg, dotted, value, keys):
    section, key = dotted.split(".")
    cfg[section][key] = value
    keys.add(dotted)


def _window(cfg, prefetch, keys):
    _set(cfg, "static.start_epoch", Y2011 + prefetch * DAY, keys)
    if prefetch != cfg["static"]["prefetch_days"]:
        _set(cfg, "static.prefetch_days", prefetch, keys)


def _next_open(strategy, spec):
    if strategy in PATCHED_NEXT_OPEN:
        spec.next_open_patch = True
    else:  # momentum_cascade has the engine's own key
        _set(spec.cfg, "exit.exit_fill", ["next_open"], spec.expected_keys)


def build(strategy, arm):
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm}")
    if strategy not in applicable(arm):
        raise NotApplicable(f"{arm} doesn't apply to {strategy}")
    base = load_base(strategy)
    spec = Spec(cfg=copy.deepcopy(base))
    keys, cfg, static = spec.expected_keys, spec.cfg, base["static"]
    if arm == "G1A":
        spec.plain = True
    elif arm == "W":
        _window(cfg, static["prefetch_days"], keys)
    elif arm == "WMIN":
        _window(cfg, wmin_prefetch(strategy), keys)
    elif arm == "P":
        start = Y2011 + static["prefetch_days"] * DAY
        _set(cfg, "static.start_epoch", start, keys)
        _set(cfg, "static.prefetch_days", (start - fetch_start(static)) // DAY, keys)
    elif arm in ("L60", "L120", "L180"):
        spec.lag = LAG[arm]
    elif arm == "X":
        _set(cfg, "simulation.exit_before_entry", [True], keys)
    elif arm in ("N", "NX"):
        _next_open(strategy, spec)
        if arm == "NX":
            _set(cfg, "simulation.exit_before_entry", [True], keys)
    elif arm in ("A", "A60"):
        if _carries_window(strategy):
            _window(cfg, static["prefetch_days"], keys)
        if strategy in FY:
            spec.lag = LAG[arm]
        if strategy in NEXT_OPEN:
            _next_open(strategy, spec)
        _set(cfg, "simulation.exit_before_entry", [True], keys)
    elif arm == "PL7":
        _set(cfg, "static.start_epoch", static["start_epoch"] + 7 * DAY, keys)
        _set(cfg, "static.prefetch_days", static["prefetch_days"] + 7, keys)
    elif arm == "PLM":
        _set(cfg, "static.start_margin", int(static["start_margin"] * 1.01), keys)
    elif arm == "R":
        _set(cfg, "static.data_provider", "nse_charting_repaired", keys)
    return spec


def changed_keys(base, cfg):
    """The dotted section.key paths whose values differ between two configs."""
    out = set()
    for section in set(base) | set(cfg):
        a, b = base.get(section, {}), cfg.get(section, {})
        out |= {f"{section}.{k}" for k in set(a) | set(b) if a.get(k) != b.get(k)}
    return out
