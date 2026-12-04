"""The study's arms: what each one changes in a case's config, and for which cases.

A case is one config: a catalog default as the platform's form sent it on 3 Dec 2026 (configs/, frozen) or an
engine champion (`CHAMPIONS`, a YAML under strategies/). `build(case, arm)` returns the arm's config (a copy
of the case's), the fundamentals lag to set and whether the next-open fill patch applies.
`expected_keys(case, arm)` names the dotted config keys the arm may change, written out apart from build().
Epochs and prefetch stay ints, so an arm meant to replay a snapshot sends the same SQL as the run that fetched it.

The realism arms (`PRE_DEFAULTS`) measured the engine before 2026-12, which has their fills, order and lag as
its defaults; run_arm refuses them here (run them from 8338623). AE and NOW measure the engine that has them,
and BC its way back to the old fills and order.
"""
import copy
import functools
import json
import math
import os
from dataclasses import dataclass

import patches
from engine.config_loader import read_config
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from scripts.benchmark.cases import load_base

Y2011 = 1293840000  # 2011-01-01 UTC: the first year nse_charting_day is mostly split-adjusted
TRADING_TO_CALENDAR = 365 / 248  # NSE trades about 248 days a year
WARMUP_MARGIN_DAYS = 30

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
CHAMPIONS = {"enhanced_breakout": "strategies/enhanced_breakout/config_champion.yaml",
             "eod_technical_atsl": "strategies/eod_technical/config_adaptive_tsl_30_3.yaml"}
CASES = ["eod_breakout", "eod_technical", "factor_composite", "low_pe", "momentum_cascade",
         "quality_dip_tiered", "trending_value", *CHAMPIONS]


@functools.cache
def _champion(case):
    return read_config(os.path.join(ROOT, CHAMPIONS[case]))


@functools.cache
def _measured(case):
    with open(os.path.join(HERE, "configs", f"{case}.json")) as f:
        return json.load(f)


def base(case):
    """The case's config as the study measured it: a champion's YAML, else the 3 Dec catalog form default."""
    return copy.deepcopy(_champion(case) if case in CHAMPIONS else _measured(case))


CATALOG_END = base(CASES[0])["static"]["end_epoch"]  # the end date the form sends for every catalog default


def strategy_type(case):
    return base(case)["static"]["strategy_type"]


FY = {c for c in CASES if strategy_type(c) in patches.LAG_READERS}
PATCHED_NEXT_OPEN = {c for c in CASES if strategy_type(c) in patches.SNIPPETS}
EXIT_FILL = {c for c in CASES if strategy_type(c) == "momentum_cascade"}  # the engine's own exit.exit_fill key
NEXT_OPEN = PATCHED_NEXT_OPEN | EXIT_FILL  # eod_breakout and eod_technical already fill at the next open
LAG = {"L60": 60, "L120": 120, "L180": 180, "A": 120, "A60": 60}

# The longest look-back each case's signals, scanner and ranking read, as (trading rows, calendar days).
# W-min fetches from 2011 with only that much warm-up; W fetches from 2011 with at least that much.
# eod_technical is absent: its scanner's 360-row n-day gain (engine/scanner.py) needs more than the form's
# 500-day prefetch already gives.
WARMUP = {
    "eod_breakout": (180, 0),        # simulation.order_ranking_window_days: a row shift (engine/ranking.py)
    "factor_composite": (126, 350),  # momentum_lookback_days in calendar days; vol_lookback_days in rows
    "momentum_cascade": (360, 0),    # order_ranking_window_days
    "quality_dip_tiered": (504, 0),  # two positive years of 252 rows each (signals/quality_dip_tiered.py)
    "trending_value": (125, 0),      # the scanner's turnover window; its signal reads fundamentals only
    # Three positive years of 252 rows each on unfilled bars (signals/enhanced_breakout.py). Its scanner adds no
    # warm-up: run_scanner skips the n-day gain and its turnover mean takes min_samples=1.
    "enhanced_breakout": (756, 0),
}

ARMS = ["B", "G1A", "W", "WMIN", "P", "L60", "L120", "L180", "X", "N", "NX", "A", "A60", "PL7", "PLM", "R", "RX",
        "END", "AE", "NOW", "BC"]
# Arms that set what the engine has done by default since 2026-12: the exit fill, the exit order or the lag.
PRE_DEFAULTS = {"L60", "L120", "L180", "X", "N", "NX", "A", "A60", "RX"}
EXITS_FIRST = "simulation.exit_before_entry"
# The config keys each arm may change, written out apart from build() so a key build() writes to the wrong
# place fails the run's check (meta keys_ok). expected_keys() adds the per-case ones.
KEYS = {"B": set(), "G1A": set(), "L60": set(), "L120": set(), "L180": set(), "N": set(),
        "W": {"static.start_epoch"}, "WMIN": {"static.start_epoch", "static.prefetch_days"},
        "P": {"static.start_epoch", "static.prefetch_days"}, "PL7": {"static.start_epoch", "static.prefetch_days"},
        "PLM": {"static.start_margin"}, "R": {"static.data_provider"}, "RX": {"static.data_provider", EXITS_FIRST},
        "X": {EXITS_FIRST}, "NX": {EXITS_FIRST}, "A": {EXITS_FIRST}, "A60": {EXITS_FIRST}, "END": {"static.end_epoch"},
        "AE": set(), "NOW": set(), "BC": {EXITS_FIRST}}


class NotApplicable(ValueError):
    pass


@dataclass
class Spec:
    cfg: dict
    lag: int | None = None
    next_open_patch: bool = False
    plain: bool = False


def fetch_start(static):
    """The first epoch a run fetches: start minus prefetch, from a config's static section or a run's window."""
    return static["start_epoch"] - static["prefetch_days"] * DAY


def _prefetch(case):
    return base(case)["static"]["prefetch_days"]


def _fetches_before_2011(case):
    return fetch_start(base(case)["static"]) < Y2011


def wmin_prefetch(case):
    rows, days = WARMUP[case]
    return max(math.ceil(rows * TRADING_TO_CALENDAR), days) + WARMUP_MARGIN_DAYS


def w_extends_prefetch(case):
    """True where the case's signals need more warm-up than its config prefetches."""
    return case in WARMUP and wmin_prefetch(case) > _prefetch(case)


def w_prefetch(case):
    """W's prefetch: the config's, or the warm-up the case's signals need where that is longer."""
    return wmin_prefetch(case) if w_extends_prefetch(case) else _prefetch(case)


def applicable(arm):
    window = [s for s in CASES if _fetches_before_2011(s)]
    return {
        "W": window, "P": window,
        "WMIN": [s for s in window if s in WARMUP and wmin_prefetch(s) < _prefetch(s)],
        "L60": sorted(FY), "L120": sorted(FY), "L180": sorted(FY), "A60": sorted(FY),
        "N": sorted(NEXT_OPEN), "NX": sorted(NEXT_OPEN),
        "END": [c for c in CASES if base(c)["static"]["end_epoch"] != CATALOG_END],
        "NOW": [c for c in CASES if c not in CHAMPIONS],
    }.get(arm, list(CASES))


def _carries_window(case):
    """A, A60 and AE take the 2011 window wherever W applies."""
    return _fetches_before_2011(case)


def comparator(case, arm):
    """The arm's comparator by its own run: A and A60 against the window they share (W, or B where W doesn't
    apply), RX against R, AE against A (the old engine's run), every other arm against B. Rows a summary derives
    (B's slice, W against it) set their own."""
    if arm in ("RX", "AE"):
        return {"RX": "R", "AE": "A"}[arm]
    return "W" if arm in ("A", "A60") and _carries_window(case) else "B"


def expected_keys(case, arm):
    keys = set(KEYS[arm])
    if case in EXIT_FILL and arm in ("N", "NX", "A", "A60", "RX") or case in NEXT_OPEN and arm == "BC":
        keys.add("exit.exit_fill")
    if arm in ("W", "A", "A60", "AE") and _carries_window(case):
        keys.add("static.start_epoch")
        if w_extends_prefetch(case):
            keys.add("static.prefetch_days")
    if arm == "NOW" and _fetches_before_2011(case):  # the form's default moved to a 2011 fetch
        keys |= {"static.start_epoch", "static.prefetch_days"}
    return keys


def _set(cfg, dotted, value):
    section, key = dotted.split(".")
    cfg[section][key] = value


def _window(cfg, prefetch):
    _set(cfg, "static.start_epoch", Y2011 + prefetch * DAY)
    if prefetch != cfg["static"]["prefetch_days"]:
        _set(cfg, "static.prefetch_days", prefetch)


def _next_open(case, spec):
    if case in PATCHED_NEXT_OPEN:
        spec.next_open_patch = True
    else:  # EXIT_FILL: the engine's own key
        _set(spec.cfg, "exit.exit_fill", ["next_open"])


def _tradeable_exits(case, spec):
    """Next-open fills where the case fills at a close, and exits before entries."""
    if case in NEXT_OPEN:
        _next_open(case, spec)
    _set(spec.cfg, EXITS_FIRST, [True])


def build(case, arm):
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm}")
    if case not in applicable(arm):
        raise NotApplicable(f"{arm} doesn't apply to {case}")
    original = base(case)
    spec = Spec(cfg=copy.deepcopy(original))
    cfg, static = spec.cfg, original["static"]
    if arm == "G1A":
        spec.plain = True
    elif arm == "W":
        _window(cfg, w_prefetch(case))
    elif arm == "WMIN":
        _window(cfg, wmin_prefetch(case))
    elif arm == "P":
        start = Y2011 + w_prefetch(case) * DAY
        _set(cfg, "static.start_epoch", start)
        _set(cfg, "static.prefetch_days", (start - fetch_start(static)) // DAY)
    elif arm in ("L60", "L120", "L180"):
        spec.lag = LAG[arm]
    elif arm == "X":
        _set(cfg, EXITS_FIRST, [True])
    elif arm == "N":
        _next_open(case, spec)
    elif arm == "NX":
        _tradeable_exits(case, spec)
    elif arm in ("A", "A60"):
        if _carries_window(case):
            _window(cfg, w_prefetch(case))
        if case in FY:
            spec.lag = LAG[arm]
        _tradeable_exits(case, spec)
    elif arm == "PL7":
        _set(cfg, "static.start_epoch", static["start_epoch"] + 7 * DAY)
        _set(cfg, "static.prefetch_days", static["prefetch_days"] + 7)
    elif arm == "PLM":
        _set(cfg, "static.start_margin", int(static["start_margin"] * 1.01))
    elif arm in ("R", "RX"):
        _set(cfg, "static.data_provider", "nse_charting_repaired")
        if arm == "RX":
            _tradeable_exits(case, spec)
    elif arm == "END":
        _set(cfg, "static.end_epoch", CATALOG_END)
    elif arm == "AE":  # A's window alone: the engine's own defaults supply A's lag, fills and order
        if _carries_window(case):
            _window(cfg, w_prefetch(case))
    elif arm == "NOW":
        spec.cfg = load_base(case)
    elif arm == "BC":  # B with the old fills and order set: the engine's documented way back, lag aside
        if case in NEXT_OPEN:
            _set(cfg, "exit.exit_fill", ["close"])
        _set(cfg, EXITS_FIRST, [False])
    return spec


def changed_keys(base, cfg):
    """The dotted section.key paths whose values differ between two configs."""
    out = set()
    for section in set(base) | set(cfg):
        a, b = base.get(section, {}), cfg.get(section, {})
        out |= {f"{section}.{k}" for k in set(a) | set(b) if a.get(k) != b.get(k)}
    return out
