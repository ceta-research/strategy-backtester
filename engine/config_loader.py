"""YAML config loader and config iterator helpers.

Replaces the hardcoded scanner_config.py, entry_config.py, exit_config.py,
simulation_config.py from ATO_Simulator with YAML-driven configuration.
Supports per-strategy config schemas via strategy_type in static section.
"""

import json
import math
import re

import yaml

from engine.calendar import try_get_calendar
from engine.config_sweep import create_config_iterator
from engine.constants import INR_RISK_FREE_RATE
from engine.execution import DEFAULT_SLIPPAGE_RATE, execution_profile

SWEEP_SECTIONS = ("scanner", "entry", "exit", "simulation")
DEFAULT_START_MARGIN = 1_000_000

# Static keys a config may carry that no engine code reads, each with the value it holds: older configs and
# the platform's form still send data_granularity. engine/hosted.py accepts them, and the champion test lets
# them drop on load.
UNREAD_STATIC = {"data_granularity": "day"}

# Days after a fiscal period ends before its figures count. NSE rows carry no usable filing date, and SEBI's
# LODR Reg 33 allows 60 days for audited annual results, so no config may count them sooner.
FUNDAMENTALS_LAG_DAYS = 120
MIN_FUNDAMENTALS_LAG_DAYS = 60

# exit.exit_fill: where an exit decided at a close fills. A generator offers the key when it can fill at the
# next open (signals/base.exit_fill_param).
NEXT_OPEN = "next_open"
EXIT_FILLS = (NEXT_OPEN, "close")

# A symbol and an exchange code as configs name them: no quote or semicolon, so either is safe inside SQL.
SYMBOL = r"[A-Z0-9][A-Z0-9&+.-]{0,19}"
EXCHANGE = r"[A-Z0-9]{1,10}"
_PARAM_NAME = re.compile(r"[a-z_][a-z0-9_]{0,63}")

# Keep the historical 2% for exchanges without a specific rate and for mixed sweeps.
DEFAULT_RISK_FREE_RATES = {"NSE": INR_RISK_FREE_RATE, "BSE": INR_RISK_FREE_RATE}
FALLBACK_RISK_FREE_RATE = 0.02

# Omit static.benchmark for the exchange's price index. An explicit "" turns off the comparison.
DEFAULT_BENCHMARKS = {
    "NSE": "INDEX:NSEI",
    "BSE": "INDEX:BSESN",
    "NYSE": "INDEX:GSPC",
    "NASDAQ": "INDEX:IXIC",
    "LSE": "INDEX:FTSE",
}
BENCHMARK_REF = re.compile(rf"(INDEX|{EXCHANGE}):({SYMBOL})")
BENCHMARK_WANT = "an empty string, or a reference such as INDEX:NSEI or NSE:NIFTYBEES"


class ConfigError(ValueError):
    """A config value the engine refuses: the field's path ("" for the whole config) and what it
    takes there. It never holds a value that was sent, except what names the fault in a Python package."""

    def __init__(self, field, want):
        super().__init__(f"{field}: {want}" if field else want)
        self.field, self.want = field, want


def param_name(key):
    """A plain param name or a stand-in, so a refusal never repeats input."""
    return key if isinstance(key, str) and _PARAM_NAME.fullmatch(key) else "<unknown key>"


def check_param(section, key, known):
    """Refuse a section's key that nothing reads, which would otherwise drop out without a word."""
    if key not in known:
        raise ConfigError(f"{section}.{param_name(key)}", "a param this strategy reads")


def is_number(value):
    """A finite int or float, not a bool."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def default_benchmark(exchange):
    """The catalog exchange's index, including calendar aliases such as US and AMEX for NYSE."""
    calendar = try_get_calendar(exchange)
    return DEFAULT_BENCHMARKS.get(calendar.code, "") if calendar else ""


def default_risk_free_rate(exchange):
    """Resolve calendar aliases the same way as the default index."""
    calendar = try_get_calendar(exchange)
    code = calendar.code if calendar else exchange
    return DEFAULT_RISK_FREE_RATES.get(code, FALLBACK_RISK_FREE_RATE)


def benchmark_ref(value):
    """(source, symbol) for a static.benchmark reference, None for "", and a ConfigError for anything else."""
    if value == "":
        return None
    found = BENCHMARK_REF.fullmatch(value) if isinstance(value, str) else None
    if not found:
        raise ConfigError("static.benchmark", BENCHMARK_WANT)
    return found.group(1), found.group(2)


def static_profile(static):
    """The execution profile a static section names, or a ConfigError."""
    try:
        return execution_profile(static.get("execution_profile", ""),
                                 slippage_rate=static.get("slippage_rate", DEFAULT_SLIPPAGE_RATE))
    except ValueError as exc:
        raise ConfigError("static.execution_profile", str(exc)) from exc


def check_window(start, end):
    if start >= end:
        raise ConfigError("static.start_epoch", "an epoch before static.end_epoch")


def read_config(path: str):
    """A config file's contents: JSON when it parses as JSON, else YAML.

    JSON first because YAML 1.1 reads a float written as 5e-05 or 1e+21, as Python's json
    writes them, as a string.
    """
    with open(path, "r") as f:
        text = f.read()
    try:
        return json.loads(text)
    except ValueError:
        return yaml.safe_load(text)


def load_config(yaml_path: str) -> dict:
    """Load a config file and return build_config's structured dict."""
    return build_config(read_config(yaml_path))


def sections(config: dict) -> dict:
    """A build_config result keyed by the config file's own section names."""
    result = {"static": config["static_config"], **{s: config[f"{s}_config_input"] for s in SWEEP_SECTIONS}}
    if "walk_forward" in config:
        result["walk_forward"] = config["walk_forward"]
    return result


def row_values(scanner: dict, entry: dict, exit: dict, simulation: dict) -> dict:
    """One config's values by section, from its four sweep iterators' dicts (each without its id)."""
    picked = (scanner, entry, exit, simulation)
    return {s: {k: v for k, v in c.items() if k != "id"} for s, c in zip(SWEEP_SECTIONS, picked)}


def sweep_sizes(config: dict) -> dict:
    """How many configs each sweep section of a build_config result runs."""
    return {s: create_config_iterator(**config[f"{s}_config_input"])[0] for s in SWEEP_SECTIONS}


def combinations(config: dict) -> int:
    """How many configs the pipeline runs for a build_config result."""
    return math.prod(sweep_sizes(config).values())


def build_config(raw: dict) -> dict:
    """Build the structured config from a config's sections.

    Dispatches to strategy-specific config builders based on static.strategy_type.
    Each signal generator class defines its own build_entry_config() and
    build_exit_config() static methods. Falls back to default builders for
    strategies that don't define their own.

    Returns dict with keys:
        scanner_config_input, entry_config_input, exit_config_input,
        simulation_config_input, static_config and optionally walk_forward
    """
    # Lazy import to avoid circular dependency (base.py imports from config_loader).
    # Importing engine.signals triggers registration of all signal generators.
    import engine.signals  # noqa: F401
    from engine.signals.base import get_signal_generator

    static_cfg = raw.get("static", {})
    cls = type(get_signal_generator(static_cfg.get("strategy_type", "eod_technical")))
    scanner = _build_scanner_config(raw.get("scanner", {}))
    static = _build_static_config(static_cfg, scanner)
    build_entry = getattr(cls, "build_entry_config", _build_entry_config_default)
    build_exit = getattr(cls, "build_exit_config", _build_exit_config_default)
    entry_config = build_entry(raw.get("entry", {}))
    exit_config = build_exit(raw.get("exit", {}))

    sim = raw.get("simulation", {})
    exits_first = "exit_before_entry" not in sim and _exits_first(cls, exit_config)  # a set order is kept
    config = {
        "scanner_config_input": scanner,
        "entry_config_input": entry_config,
        "exit_config_input": exit_config,
        "simulation_config_input": _build_simulation_config(sim, exits_first),
        "static_config": static,
    }

    if "walk_forward" in raw:
        config["walk_forward"] = _build_walk_forward(raw["walk_forward"])

    known = sections(config)
    known["static"] = {**UNREAD_STATIC, **static}
    for section in sorted(raw, key=str):
        if section not in known:
            raise ConfigError(param_name(section), "one of " + ", ".join(known))
        for key in sorted(raw[section], key=str):
            check_param(section, key, known[section])

    validate_config(config)
    return config


def _build_walk_forward(spec):
    if not isinstance(spec, dict):
        raise ConfigError("walk_forward", "an object with train_bars and holdout_bars")
    lengths = {}
    for key in ("train_bars", "holdout_bars"):
        value = spec.get(key)
        if type(value) is not int or value < 1:
            raise ConfigError(f"walk_forward.{key}", "a positive integer")
        lengths[key] = value
    return lengths


def _exits_first(cls, exit_config):
    """exit_before_entry's default: exits settle first when every exit row fills at the next open, where
    the sale and the day's buys trade at the same open; entries first when exits fill at a close or during the
    session. A generator with exit_rows_at_open answers for its rows; for any other, exit.exit_fill does."""
    if any(f not in EXIT_FILLS for f in exit_config.get("exit_fill", [])):
        return False  # validate_config refuses the value on its own field
    if hasattr(cls, "exit_rows_at_open"):
        at_open = cls.exit_rows_at_open(exit_config)
    else:
        at_open = {f == NEXT_OPEN for f in exit_config.get("exit_fill", ["close"])}
    if len(at_open) > 1:
        raise ConfigError("simulation.exit_before_entry", "true or false, set in the config when its exit rows "
                                                          "fill at the open and at other times")
    return at_open == {True}


# ---------------------------------------------------------------------------
# Scanner config (shared across strategies)
# ---------------------------------------------------------------------------

def _build_scanner_config(scanner: dict) -> dict:
    return {
        "instruments": scanner.get("instruments", [[{"exchange": "NSE", "symbols": []}]]),
        "price_threshold": scanner.get("price_threshold", [50]),
        "avg_day_transaction_threshold": scanner.get("avg_day_transaction_threshold", [
            {"period": 125, "threshold": 70000000}
        ]),
        "n_day_gain_threshold": scanner.get("n_day_gain_threshold", [
            {"n": 360, "threshold": 0}
        ]),
        # IPO-age experiment (2026-07-05): rows are scanner-eligible only once
        # the instrument has >= this many CALENDAR days of real history in the
        # loaded frame (first real bar as listing proxy; left-edge exempt).
        # 0 = disabled (byte-identical to legacy). Applies in base.run_scanner
        # — the eod_breakout path — NOT in scanner.process (eod_technical).
        # NOTE: filters the universe itself, so internal-regime breadth changes
        # too; for an entry-only gate use entry.min_entry_age_days instead.
        "min_real_history_days": scanner.get("min_real_history_days", [0]),
        # 2026-10-09: apply the n_day_gain filter inside run_scanner, which the
        # pandas original did unconditionally. Default False because run_scanner
        # is shared by every breakout/momentum/dip generator. See base.py.
        "apply_n_day_gain": scanner.get("apply_n_day_gain", [False]),
    }


# ---------------------------------------------------------------------------
# Default entry/exit config builders (fallback for strategies without custom builders)
# ---------------------------------------------------------------------------

def _build_entry_config_default(entry: dict) -> dict:
    return {
        "n_day_ma": entry.get("n_day_ma", [3]),
        "n_day_high": entry.get("n_day_high", [2]),
        "direction_score": entry.get("direction_score", [
            {"n_day_ma": 3, "score": 0.54}
        ]),
    }


def _build_exit_config_default(exit_cfg: dict) -> dict:
    return {
        "min_hold_time_days": exit_cfg.get("min_hold_time_days", [0]),
        "trailing_stop_pct": exit_cfg.get("trailing_stop_pct", [15]),
        # Phase 5 adaptive TSL (2026-04-28): once MFE from entry exceeds
        # tsl_tighten_after_pct, the effective TSL tightens to tsl_tight_pct.
        # Default 999 = disabled (byte-identical to legacy behavior).
        "tsl_tighten_after_pct": exit_cfg.get("tsl_tighten_after_pct", [999]),
        "tsl_tight_pct": exit_cfg.get("tsl_tight_pct", [0]),
    }


# ---------------------------------------------------------------------------
# Simulation config (shared across strategies)
# ---------------------------------------------------------------------------

def _build_simulation_config(sim: dict, exits_first: bool = False) -> dict:
    return {
        "default_sorting_type": sim.get("default_sorting_type", ["top_gainer"]),
        "order_sorting_type": sim.get("order_sorting_type", ["top_gainer"]),
        "order_ranking_window_days": sim.get("order_ranking_window_days", [180]),
        "max_positions": sim.get("max_positions", [20]),
        "max_positions_per_instrument": sim.get("max_positions_per_instrument", [1]),
        "order_value_multiplier": sim.get("order_value_multiplier", [1]),
        "max_order_value": sim.get("max_order_value", [
            {"type": "percentage_of_instrument_avg_txn", "value": 4.5}
        ]),
        # 2026-12: the default follows the strategy's exit fill (build_config's _exits_first). Before, it was
        # [False] for every strategy; set [false] explicitly to reproduce an older figure.
        "exit_before_entry": sim.get("exit_before_entry", [exits_first]),
        # When True, orders whose ranking score is NULL (instrument has fewer
        # bars than the ranking window, e.g. young IPOs under top_gainer) sort
        # LAST for position slots instead of FIRST.
        # 🚨 2026-10-09: True is the CORRECT behaviour, not an experiment. The
        # pandas engine this was ported from sorts NaN ranks LAST (sort_values
        # defaults to na_position="last"); polars .sort() puts nulls FIRST, so
        # e1abb9a (2026-03-18, "Migrate EOD pipeline from pandas to Polars")
        # silently inverted it. The previous wording here — "the legacy polars
        # nulls-first accident", kept for byte-identity — was wrong on both
        # counts: it is not legacy, and byte-identity was preserving a defect.
        # 🚨 DEFAULT FLIPPED False -> True on 2026-10-09. 487 of 490 configs in
        # strategies/ route through top_gainer, so EVERY result in this repo
        # produced before this date gave instruments with fewer bars than the
        # ranking window top slot priority every day. LEADERBOARD.md rankings and
        # champion selections predate the fix and must be re-run before being
        # cited. To reproduce a pre-10-09 number, set ranking_nulls_last: [false]
        # explicitly in the config and say so next to the number.
        # Measured on eod_breakout IR-hyst (same window, same data, 2026-10-09):
        #   false (buggy) CAGR 21.59% / MDD -16.59% / Calmar 1.301
        #   true  (fixed) CAGR 17.37% / MDD -27.70% / Calmar 0.627
        # Full analysis: engine/ranking.py docstring, DECISIONS #031.
        "ranking_nulls_last": sim.get("ranking_nulls_last", [True]),
    }


def scanner_exchanges(scanner):
    """Every exchange represented across the scanner sweep."""
    return {inst["exchange"] for group in scanner["instruments"] for inst in group}


def _build_static_config(static: dict, scanner: dict) -> dict:
    exchanges = scanner_exchanges(scanner)
    exchange = next(iter(exchanges)) if len(exchanges) == 1 else None
    name = static.get("execution_profile", "")
    profile = static_profile(static)
    if name and "slippage_rate" in static and static["slippage_rate"] != profile.slippage_rate:
        raise ConfigError("static.slippage_rate", "omit this override when using a named execution profile")
    return {
        "start_margin": static.get("start_margin", DEFAULT_START_MARGIN),
        "start_epoch": static.get("start_epoch", 1577836800),
        "end_epoch": static.get("end_epoch", 1735689600),
        "prefetch_days": static.get("prefetch_days", 400),
        "strategy_type": static.get("strategy_type", "eod_technical"),
        "data_provider": static.get("data_provider", "cr"),
        "benchmark": static.get("benchmark", default_benchmark(exchange)),
        "risk_free_rate": static.get("risk_free_rate", default_risk_free_rate(exchange)),
        # Simulator
        "execution_profile": name,
        "slippage_rate": profile.slippage_rate,
        # Order generator
        "multiprocessing_workers": static.get("multiprocessing_workers", 4),
        "anomalous_drop_threshold_pct": static.get("anomalous_drop_threshold_pct", 20),
        "fundamentals_lag_days": static.get("fundamentals_lag_days", FUNDAMENTALS_LAG_DAYS),
        # CR API resources (for CRDataProvider)
        "cr_api_timeout": static.get("cr_api_timeout", 600),
        "cr_api_memory_mb": static.get("cr_api_memory_mb", 16384),
        "cr_api_threads": static.get("cr_api_threads", 6),
        "cr_api_disk_mb": static.get("cr_api_disk_mb", 40960),
        # Price oscillation filter
        "price_oscillation_spike": static.get("price_oscillation_spike", 2.0),
        "price_oscillation_mild": static.get("price_oscillation_mild", 1.3),
        "price_oscillation_min_count": static.get("price_oscillation_min_count", 5),
    }


def validate_config(config: dict) -> None:
    """Validate config structure. Raises ConfigError on a value it refuses."""
    required_sections = [
        "scanner_config_input", "entry_config_input", "exit_config_input",
        "simulation_config_input", "static_config",
    ]
    for section in required_sections:
        if section not in config:
            raise ValueError(f"Missing config section: {section}")

    static = config["static_config"]
    check_window(static["start_epoch"], static["end_epoch"])
    if "walk_forward" in config:
        if not is_number(static["start_margin"]) or static["start_margin"] <= 0:
            raise ConfigError("static.start_margin", "a number above 0")
        if not is_number(static["prefetch_days"]) or static["prefetch_days"] < 0:
            raise ConfigError("static.prefetch_days", "a non-negative number of days")
    rate = static.get("slippage_rate", DEFAULT_SLIPPAGE_RATE)
    if not is_number(rate) or abs(rate) >= 1:
        raise ConfigError("static.slippage_rate", "a fraction of the price below 1, such as 0.0005 for 5 bps")
    lag = static.get("fundamentals_lag_days", FUNDAMENTALS_LAG_DAYS)
    if not is_number(lag) or lag < MIN_FUNDAMENTALS_LAG_DAYS:
        raise ConfigError("static.fundamentals_lag_days", f"a number of days, at least {MIN_FUNDAMENTALS_LAG_DAYS}")
    benchmark_ref(static.get("benchmark", ""))
    risk_free_rate = static.get("risk_free_rate", FALLBACK_RISK_FREE_RATE)
    if not is_number(risk_free_rate) or abs(risk_free_rate) >= 1:
        raise ConfigError("static.risk_free_rate", "an annual fraction between -1 and 1, exclusive, such as 0.065")

    sim = config["simulation_config_input"]
    for i, mp in enumerate(sim["max_positions"]):
        if mp <= 0:
            raise ConfigError(f"simulation.max_positions[{i}]", "a number above 0")
    for i, fill in enumerate(config["exit_config_input"].get("exit_fill", [])):
        if fill not in EXIT_FILLS:
            raise ConfigError(f"exit.exit_fill[{i}]", " or ".join(EXIT_FILLS))

    # Strategy-specific validation
    strategy_type = static.get("strategy_type", "eod_technical")
    if strategy_type == "eod_technical":
        for i, off in enumerate(config["entry_config_input"].get("disable_close_gt_ma", [])):
            if not isinstance(off, bool):  # "false" would switch the clause off
                raise ConfigError(f"entry.disable_close_gt_ma[{i}]", "true or false")
        for i, tsl in enumerate(config["exit_config_input"]["trailing_stop_pct"]):
            if tsl <= 0:
                raise ConfigError(f"exit.trailing_stop_pct[{i}]", "a number above 0")


def get_scanner_config_iterator(context):
    _, config_iterator = create_config_iterator(**context["scanner_config_input"])
    return config_iterator


def get_entry_config_iterator(context):
    _, config_iterator = create_config_iterator(**context["entry_config_input"])
    return config_iterator


def get_exit_config_iterator(context):
    _, config_iterator = create_config_iterator(**context["exit_config_input"])
    return config_iterator


def get_simulation_config_iterator(context):
    _, config_iterator = create_config_iterator(**context["simulation_config_input"])
    return config_iterator
