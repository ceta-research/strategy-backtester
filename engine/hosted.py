"""What a hosted run's config must be before the engine runs it.

A run is hosted when PIPELINE_CONFIG is set: the platform's run wrapper passes the config there, writes
it to a file and calls run.main() on it. The platform checks a submit from its catalog first; this
check stops a config that skipped or slipped past that check before it reaches a provider's SQL or a
strategy the platform doesn't offer. The engine checks its own dispatch options even when the
platform's catalog offers more choices. Each param's type is its default's
type in the engine's own builders, or, for a static key no engine code reads, its value's type in
config_loader.UNREAD_STATIC. Of the static settings, a hosted run takes only those the platform
sends; the engine's execution settings (compute, workers, slippage, filters) keep their defaults.
"""

import os
import re

from engine.config_loader import (EXCHANGE, SWEEP_SECTIONS, SYMBOL, UNREAD_STATIC, ConfigError, build_config,
                                  check_param, combinations, is_number, param_name, sections)
from engine.data_provider import CRDataProvider

STRATEGIES = ("eod_breakout", "eod_technical", "factor_composite", "low_pe", "momentum_cascade",
              "quality_dip_tiered", "trending_value")
PROVIDERS = ("bhavcopy", "cr", "nse_charting", "nse_charting_repaired")
OPTIONS = {
    "static.data_provider": PROVIDERS,
    "static.data_granularity": (UNREAD_STATIC["data_granularity"],),
    "entry.rebalance_frequency": ("monthly", "quarterly", "yearly", "2yearly"),
    "exit.stop_mode": ("close", "gtt"),
    "simulation.default_sorting_type": ("top_average_txn", "top_gainer"),
    "simulation.order_sorting_type": ("top_average_txn", "top_dipper", "top_gainer", "top_performer"),
    "simulation.max_order_value.type": ("fixed", "percentage_of_account_value", "percentage_of_available_margin",
                                        "percentage_of_instrument_avg_txn"),
}
EXCHANGES = CRDataProvider.EXCHANGE_SUFFIX.keys() | CRDataProvider.US_EXCHANGES
STATIC = ("benchmark", "data_granularity", "data_provider", "end_epoch", "prefetch_days", "risk_free_rate",
          "start_epoch", "start_margin", "strategy_type")
MAX_COMBINATIONS = 100  # the platform catalog's default cap
SECTIONS = ("static", *SWEEP_SECTIONS, "walk_forward")

_PLAIN = re.compile(r"[A-Za-z0-9_.:&+-]{0,64}")
_SYMBOL = re.compile(SYMBOL)
_EXCHANGE = re.compile(EXCHANGE)

_PLAIN_WANT = "a plain string: letters, digits and _ . : & + -, at most 64 characters"
_SYMBOL_WANT = "a symbol: A-Z, 0-9, &, +, . or -, at most 20 characters"
_GROUP_WANT = "a non-empty list of {exchange, symbols} objects, one scanner config"
_OVER_CAP = f"at most {MAX_COMBINATIONS} combinations across scanner, entry, exit and simulation"


def is_hosted(environ=os.environ):
    return "PIPELINE_CONFIG" in environ


def check(raw):
    """Raise ConfigError for the first part of raw a hosted run refuses, the engine's own checks
    (config_loader.validate_config) included."""
    if not isinstance(raw, dict):
        raise ConfigError("", "an object with sections " + ", ".join(SECTIONS))
    if isinstance(raw.get("static"), dict):
        strategy = raw["static"].get("strategy_type")
        if strategy == "strategy_rule":
            from engine.rule_pipeline import check_request
            check_request(raw)
            return
        if strategy == "python_package":
            from engine.python_pipeline import check_request
            check_request(raw)
            return
    for sec in sorted(raw, key=str):
        if sec not in SECTIONS:
            raise ConfigError(param_name(sec), "one of " + ", ".join(SECTIONS))
        if not isinstance(raw[sec], dict):
            raise ConfigError(sec, "an object of params")
    static = raw.get("static", {})
    strategy = static.get("strategy_type")
    if not isinstance(strategy, str) or strategy not in STRATEGIES:
        raise ConfigError("static.strategy_type", "one of " + ", ".join(STRATEGIES))
    defaults = sections(build_config({"static": {"strategy_type": strategy}}))
    static_defaults = {**UNREAD_STATIC, **defaults["static"]}
    for key in sorted(static, key=str):
        if key not in STATIC:
            raise ConfigError(f"static.{param_name(key)}", "one of " + ", ".join(STATIC))
        _check_value(f"static.{key}", static[key], static_defaults[key])
    for sec in SWEEP_SECTIONS:
        for key in sorted(raw.get(sec, {}), key=str):
            check_param(sec, key, defaults[sec])
            _check_sweep(f"{sec}.{key}", raw[sec][key], defaults[sec][key])
    config = build_config(raw)
    exchange = config["scanner_config_input"]["instruments"][0][0]["exchange"]
    if config["static_config"]["data_provider"] != "cr" and exchange != "NSE":
        raise ConfigError("scanner.instruments[0][0].exchange", "NSE for this data provider")
    if combinations(config) > MAX_COMBINATIONS:
        raise ConfigError("", _OVER_CAP)


def _check_sweep(field, value, default):
    if not isinstance(value, list) or not value:
        raise ConfigError(field, "a list of values, one per sweep step")
    if len(value) > MAX_COMBINATIONS:
        raise ConfigError("", _OVER_CAP)
    if field == "scanner.instruments":
        _check_instruments(field, value)
        return
    for i, item in enumerate(value):
        _check_value(f"{field}[{i}]", item, default[0])


def _check_value(field, value, default):
    if isinstance(default, bool):
        ok, want = isinstance(value, bool), "true or false"
    elif isinstance(default, (int, float)):
        ok, want = is_number(value), "a number"
    elif isinstance(default, str):
        ok, want = isinstance(value, str) and _PLAIN.fullmatch(value), _PLAIN_WANT
    elif isinstance(default, dict):
        _check_dict(field, value, default)
        return
    else:
        ok, want = False, "a value this check knows"
    if not ok:
        raise ConfigError(field, want)
    if isinstance(default, str):
        options = OPTIONS.get(re.sub(r"\[\d+\]", "", field))
        if options and value not in options:
            raise ConfigError(field, "one of " + ", ".join(options))


def _check_dict(field, value, default):
    if not isinstance(value, dict) or set(value) != set(default):
        raise ConfigError(field, "an object with keys " + ", ".join(sorted(default)))
    for key in sorted(default):
        _check_value(f"{field}.{key}", value[key], default[key])


def _check_instruments(field, sweep):
    """Each sweep value is one scanner config's list of {exchange, symbols}; one exchange in all."""
    exchanges = set()
    for i, group in enumerate(sweep):
        if not isinstance(group, list) or not group:
            raise ConfigError(f"{field}[{i}]", _GROUP_WANT)
        for j, inst in enumerate(group):
            at = f"{field}[{i}][{j}]"
            if not isinstance(inst, dict) or set(inst) != {"exchange", "symbols"}:
                raise ConfigError(at, "an object with keys exchange, symbols")
            if not isinstance(inst["exchange"], str) or not _EXCHANGE.fullmatch(inst["exchange"]):
                raise ConfigError(f"{at}.exchange", "an exchange code such as NSE")
            if inst["exchange"] not in EXCHANGES:
                raise ConfigError(f"{at}.exchange", "a supported exchange such as NSE or NASDAQ")
            if not isinstance(inst["symbols"], list):
                raise ConfigError(f"{at}.symbols", "a list of symbols")
            for k, symbol in enumerate(inst["symbols"]):
                if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
                    raise ConfigError(f"{at}.symbols[{k}]", _SYMBOL_WANT)
            exchanges.add(inst["exchange"])
    if len(exchanges) > 1:
        raise ConfigError(field, "one exchange: the engine adds up each exchange's equity in its own currency")
