"""Run one validated strategy rule as a single-config daily sweep."""

import re

import polars as pl

from engine import benchmark, rule_signals, run_checks, strategy_rule
from engine.calendar import get_calendar, session_date_str
from engine.config_loader import (DEFAULT_START_MARGIN, ConfigError, benchmark_ref, check_window, read_config,
                                  static_profile)
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.data_provider import CRDataProvider, remove_price_oscillations, resolve_provider
from engine.errors import DataFetchError, reading
from engine.rule_decision import decide
from engine.rule_portfolio import simulate
from engine.rule_schedule import rebalance_epochs
from lib import provenance
from lib.backtest_result import BacktestResult, SweepResult
from lib.equity_curve import Frequency

PROVIDERS = ("cr", "nse_charting", "nse_charting_repaired")
NO_PRICES = "no price data for the rule's instruments and dates"
MAX_EPOCH = 4_102_444_800  # 2100-01-01, so an epoch in milliseconds is refused
MAX_BAR_AGE = 5  # sessions a named symbol's last bar stays good for (docs/STRATEGY_RULES.md)


def check_request(raw):
    """Check all sections before building a provider and resolve defaults for the run."""
    strategy_rule.fields(raw, "", ("static", "rule"), ("parameters", "revision"))
    static, rule = raw["static"], raw["rule"]
    strategy_rule.fields(static, "static", ("strategy_type", "start_epoch", "end_epoch"),
                         ("start_margin", "data_provider", "benchmark", "execution_profile"))
    if static["strategy_type"] != "strategy_rule":
        raise ConfigError("static.strategy_type", "strategy_rule")
    start = strategy_rule.number(static["start_epoch"], "static.start_epoch", integer=True)
    end = strategy_rule.number(static["end_epoch"], "static.end_epoch", integer=True)
    for field, at in (("static.start_epoch", start), ("static.end_epoch", end)):
        if not 0 <= at < MAX_EPOCH:
            raise ConfigError(field, "Unix seconds between 1970 and 2100")
    check_window(start, end)
    capital = strategy_rule.number(static.get("start_margin", DEFAULT_START_MARGIN), "static.start_margin")
    if capital <= 0:
        raise ConfigError("static.start_margin", "a number above 0")
    benchmark_ref(static.get("benchmark", ""))
    profile = static_profile(static)

    strategy_rule.check(rule)
    params = strategy_rule.parameter_values(rule, raw.get("parameters", {}))
    nse = rule["universe"]["exchange"] == "NSE"
    provider = static.get("data_provider", "nse_charting_repaired" if nse else "cr")
    if provider not in PROVIDERS or (not nse and provider != "cr"):
        raise ConfigError("static.data_provider", "one of " + ", ".join(PROVIDERS) if nse else "cr")
    if "revision" in raw:
        revision = raw["revision"]
        strategy_rule.fields(revision, "revision", ("id", "source_hash"))
        if not isinstance(revision["id"], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", revision["id"]):
            raise ConfigError("revision.id", "a revision id of 1 to 64 characters")
        digest = revision["source_hash"]
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ConfigError("revision.source_hash", "a sha256 digest")

    static = {**static, "start_epoch": start, "end_epoch": end, "start_margin": capital, "data_provider": provider}
    return {**raw, "static": static, "parameters": params}, profile


def _fetch(provider, static, universe, named, history):
    """The bars as the provider prints them, on the rule's exchange alone, and the universe's members."""
    exchange = universe["exchange"]
    listed = "US" if exchange in CRDataProvider.US_EXCHANGES else exchange

    def fetch(symbols):
        got = provider.fetch_ohlcv(exchanges=[exchange], symbols=symbols, start_epoch=static["start_epoch"],
                                   end_epoch=static["end_epoch"], prefetch_days=history, drop_bad_bars=False)
        # Bare symbols key everything below, and a fetch by symbol can return another exchange's.
        return got if got.is_empty() else got.filter(pl.col("exchange") == listed)

    if "symbols" in universe:
        members = set(universe["symbols"])
        return fetch(sorted(members | named)), members

    bars = fetch(None)
    if bars.is_empty():
        return bars, set()
    members = set(bars["symbol"].unique())
    # A name can be listed on another US exchange. Only the exchange fetch establishes membership.
    missing = named - members
    if missing and listed == "US":
        more = fetch(sorted(missing))
        if not more.is_empty():
            bars = pl.concat([bars, more.filter(pl.col("symbol").is_in(missing))])
    return bars, members


def _priced(column):
    return pl.col(column).is_finite() & (pl.col(column) > 0)


def _decisions(config, bars, sessions, due, members, named, needed):
    rule, params = config["rule"], config["parameters"]
    if not any(kind == "select" for kind, _ in strategy_rule.nodes(rule)):
        members = set()
        bars = bars.filter(pl.col("symbol").is_in(named))
    keep = pl.col("symbol").is_in(named) | (pl.col("date_epoch").is_in(due) & pl.col("symbol").is_in(members))
    columns = ["symbol", "instrument", "date_epoch", "close", "average_price", "volume"]
    history = bars.select(columns).filter(pl.col("date_epoch").is_in(sessions) & _priced("close"))
    signals = rule_signals.signal_rows(history, needed, keep).sort("date_epoch")

    # Stream one day's members. Only explicitly named symbols can carry a reading across sessions.
    rows = signals.iter_rows(named=True)
    row = next(rows, None)
    dates = set(due)
    last, decisions = {}, []
    for i, at in enumerate(sessions):
        current = {}
        while row is not None and row["date_epoch"] == at:
            symbol = row["symbol"]
            if symbol in named:
                last[symbol] = (i, row)
            if at in dates and symbol in members:
                current[symbol] = row
            row = next(rows, None)
        if at in dates:
            recent = {s: values for s, (seen, values) in last.items() if i - seen <= MAX_BAR_AGE}
            decisions.append((at, decide(rule, params, current, recent)))
    return decisions


def _prices(bars, start):
    prices, instruments = {}, {}
    used = bars.filter(pl.col("date_epoch") >= start).select("date_epoch", "symbol", "instrument", "open", "close")
    for at, symbol, instrument, opening, close in used.iter_rows():
        prices.setdefault(at, {})[symbol] = opening, close
        instruments[symbol] = instrument
    return prices, instruments


def _record(sweep, config, account, instruments, decided, comparison):
    static, rule, params = config["static"], config["rule"], config["parameters"]
    capital = static["start_margin"]
    row = {"config_id": "1_1_1_1"}
    result = BacktestResult("strategy_rule", row, "PORTFOLIO", rule["universe"]["exchange"], capital,
                            slippage_bps=sweep.meta["slippage_bps"], equity_curve_frequency=Frequency.DAILY_TRADING,
                            opens_with_capital=True)
    if "execution_profile" in sweep.meta:
        result.strategy["execution_profile"] = sweep.meta["execution_profile"]
    result.add_equity_point(min(static["start_epoch"], account.curve[0][0] - DAY), capital)
    for at, value in account.curve:
        result.add_equity_point(at, value)
    if comparison is not None:
        comparison.attach(sweep, result)
    for trade in account.trades:
        trade["symbol"] = instruments[trade["symbol"]]
        result.add_trade(**trade)

    revision = config.get("revision", {})
    last = account.curve[-1][0]
    close = rule["rebalance"]["execution"] == "close"
    sweep.meta["rule"] = {
        "name": rule["name"], "schema_version": rule["schema_version"], "parameters": params,
        "revision_id": revision.get("id"), "source_hash": revision.get("source_hash"),
        "rebalances": {
            "due": len(decided),
            "made": sum(d is not None and (close or at < last) for at, d in decided),
            "undecided": [session_date_str(at) for at, d in decided if d is None],
        },
    }
    sweep.add_config(row, result, {"parameters": params})
    return sweep


@provenance.finishes_run
def run_rule_pipeline(config_path):
    config, profile = check_request(read_config(config_path))
    static, rule = config["static"], config["rule"]
    exchange = rule["universe"]["exchange"]
    start, end = static["start_epoch"], static["end_epoch"]
    capital = static["start_margin"]
    sweep = SweepResult("strategy_rule", "PORTFOLIO", exchange, capital, description=rule["name"])
    sweep.record_profile(profile)

    named = set(strategy_rule.named_symbols(rule))
    needed = rule_signals.needed(rule, config["parameters"])
    history = rule_signals.history_days(needed)
    provider, data_provider = resolve_provider(static)
    sweep.provenance = provenance.Run(config, type(data_provider).__name__)
    bars, members = _fetch(data_provider, static, rule["universe"], named, history)
    if bars.is_empty():
        return sweep.stop(NO_PRICES)
    # Read from the whole exchange, so one suspended symbol never closes a day.
    with reading("the session query"):
        sessions = benchmark.fetch_sessions(provider, exchange, start - history * DAY, end, centered=False)
    if not sessions:  # the history alone spans months, so this is never a window with no trading day
        raise DataFetchError("the session query returned no sessions")

    # The rule never reads a day that is no session, so a stray bar there is nothing to report.
    run_checks.check_prices(bars.filter(pl.col("date_epoch").is_in(sessions)), provider, [exchange],
                            rule["universe"].get("symbols"), start, end)
    window = [s for s in sessions if start <= s <= end]
    priced = bars.filter(pl.col("date_epoch").is_in(sessions) & (_priced("close") | _priced("open"))).select(
        "date_epoch", "symbol")
    if priced.filter(pl.col("date_epoch").is_in(window)).is_empty():
        return sweep.stop(NO_PRICES)
    usable = sessions[max(0, sessions.index(window[0]) - MAX_BAR_AGE)]
    missing = named - set(priced.filter(pl.col("date_epoch") >= usable)["symbol"].unique())
    if missing:
        return sweep.stop("no price data for " + ", ".join(sorted(missing)))
    due = rebalance_epochs(sessions, rule["rebalance"], get_calendar(exchange), start, end)
    if not due:
        return sweep.stop("no rebalance falls in the requested window")
    decided = _decisions(config, bars, sessions, due, members, named, needed)
    if all(d is None for _, d in decided):
        return sweep.stop("no rebalance could be decided, the rule needs more price history")

    # Judging a bar bad takes later closes, so decisions never do it; fills, marks and the benchmark do.
    held = {s for _, decision in decided if decision is not None for s in decision.weights}
    prices, instruments = _prices(remove_price_oscillations(
        bars.filter(pl.col("symbol").is_in(held) & pl.col("date_epoch").is_in(sessions))), start)
    account = simulate(decided, prices, window, exchange=exchange, execution=rule["rebalance"]["execution"],
                       capital=capital, profile=profile)
    # The benchmark has sessions of its own, so it gets its symbol's bars from every day.
    _, compared = benchmark_ref(static.get("benchmark", "")) or (None, "")
    comparison = benchmark.Benchmark.fetch(static.get("benchmark", ""), provider, data_provider,
                                          remove_price_oscillations(bars.filter(pl.col("symbol") == compared)),
                                          [exchange], start, end)
    return _record(sweep, config, account, instruments, decided, comparison)
