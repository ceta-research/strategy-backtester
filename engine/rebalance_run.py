"""Run a scheduled portfolio from raw bars through decisions, fills and reporting."""

import re
from collections.abc import Callable
from dataclasses import dataclass

import polars as pl

from engine import benchmark, run_checks, strategy_rule
from engine.calendar import get_calendar, session_date_str
from engine.config_loader import DEFAULT_START_MARGIN, ConfigError, benchmark_ref, check_window, static_profile
from engine.constants import SECONDS_IN_ONE_DAY as DAY
from engine.data_provider import CRDataProvider, remove_price_oscillations, resolve_provider
from engine.errors import DataFetchError, reading
from engine.rule_decision import Decision
from engine.rule_portfolio import simulate
from engine.rule_schedule import rebalance_epochs
from lib import provenance
from lib.backtest_result import BacktestResult, SweepResult
from lib.equity_curve import Frequency

PROVIDERS = ("cr", "nse_charting", "nse_charting_repaired")
MAX_EPOCH = 4_102_444_800  # 2100-01-01, so an epoch in milliseconds is refused
MAX_BAR_AGE = 5  # sessions a carried close stays good for (docs/STRATEGY_RULES.md, docs/PYTHON_SIGNALS.md)


@dataclass
class Strategy:
    """What differs between a rule and a Python signal. A named symbol with no prices ends the run."""

    kind: str
    name: str
    universe: dict
    rebalance: dict
    named: set[str]
    history_days: int
    decide: Callable[[pl.DataFrame, list[int], list[int], set[str]], list[tuple[int, Decision | None]]]
    meta_key: str
    meta: dict
    config: dict

    @property
    def no_prices(self):
        subject = "rule" if self.kind == "strategy_rule" else "signal"
        return f"no price data for the {subject}'s instruments and dates"


def check_static(static, kind):
    strategy_rule.fields(static, "static", ("strategy_type", "start_epoch", "end_epoch"),
                         ("start_margin", "data_provider", "benchmark", "execution_profile"))
    if static["strategy_type"] != kind:
        raise ConfigError("static.strategy_type", kind)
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
    return {**static, "start_epoch": start, "end_epoch": end, "start_margin": capital}, static_profile(static)


def check_provider(static, exchange):
    nse = exchange == "NSE"
    provider = static.get("data_provider", "nse_charting_repaired" if nse else "cr")
    if provider not in PROVIDERS or (not nse and provider != "cr"):
        raise ConfigError("static.data_provider", "one of " + ", ".join(PROVIDERS) if nse else "cr")
    return provider


def check_revision(raw, *extra_digests):
    if "revision" not in raw:
        return
    revision = raw["revision"]
    digests = ("source_hash", *extra_digests)
    strategy_rule.fields(revision, "revision", ("id", *digests))
    if not isinstance(revision["id"], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", revision["id"]):
        raise ConfigError("revision.id", "a revision id of 1 to 64 characters")
    for key in digests:
        digest = revision[key]
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ConfigError("revision." + key, "a sha256 digest")


def _fetch(provider, static, universe, named, history):
    """The bars as the provider prints them, on the requested exchange alone, and the universe's members."""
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


def snapshots(signals, sessions, due, members, carry):
    """Stream same-day members and the symbols whose last reading stays usable across sessions."""
    rows = signals.sort("date_epoch").iter_rows(named=True)
    row = next(rows, None)
    dates = set(due)
    last = {}
    for i, at in enumerate(sessions):
        current = {}
        while row is not None and row["date_epoch"] == at:
            symbol = row["symbol"]
            if symbol in carry:
                last[symbol] = (i, row)
            if at in dates and symbol in members:
                current[symbol] = row
            row = next(rows, None)
        if at in dates:
            recent = {s: values for s, (seen, values) in last.items() if i - seen <= MAX_BAR_AGE}
            yield at, current, recent


def _prices(bars, start):
    prices, instruments = {}, {}
    used = bars.filter(pl.col("date_epoch") >= start).select("date_epoch", "symbol", "instrument", "open", "close")
    for at, symbol, instrument, opening, close in used.iter_rows():
        prices.setdefault(at, {})[symbol] = opening, close
        instruments[symbol] = instrument
    return prices, instruments


def _record(sweep, spec, account, instruments, decided, comparison):
    static = spec.config["static"]
    capital = static["start_margin"]
    row = {"config_id": "1_1_1_1"}
    result = BacktestResult(spec.kind, row, "PORTFOLIO", spec.universe["exchange"], capital,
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

    last = account.curve[-1][0]
    close = spec.rebalance["execution"] == "close"
    sweep.meta[spec.meta_key] = {
        **spec.meta,
        "rebalances": {
            "due": len(decided),
            "made": sum(d is not None and (close or at < last) for at, d in decided),
            "undecided": [session_date_str(at) for at, d in decided if d is None],
        },
    }
    values = {"parameters": spec.config["parameters"]} if "parameters" in spec.config else None
    sweep.add_config(row, result, values)
    return sweep


def _sessions(provider, exchange, start, end):
    # Read from the whole exchange, so one suspended symbol never closes a day.
    with reading("the session query"):
        sessions = benchmark.fetch_sessions(provider, exchange, start, end, centered=False)
    if not sessions:  # the history alone spans months, so this is never a window with no trading day
        raise DataFetchError("the session query returned no sessions")
    return sessions


def _price_error(bars, sessions, window, spec):
    priced = bars.filter(_priced("close") | _priced("open")).select("date_epoch", "symbol")
    if priced.filter(pl.col("date_epoch").is_in(window)).is_empty():
        return spec.no_prices
    if spec.named:
        usable = sessions[max(0, sessions.index(window[0]) - MAX_BAR_AGE)]
        missing = spec.named - set(priced.filter(pl.col("date_epoch") >= usable)["symbol"].unique())
        if missing:
            return "no price data for " + ", ".join(sorted(missing))


def _benchmark(static, provider, data_provider, exchange, bars):
    # The benchmark has sessions of its own, so it gets its symbol's bars from every day.
    ref = static.get("benchmark", "")
    _, compared = benchmark_ref(ref) or (None, "")
    prices = remove_price_oscillations(bars.filter(pl.col("symbol") == compared))
    return benchmark.Benchmark.fetch(ref, provider, data_provider, prices, [exchange],
                                     static["start_epoch"], static["end_epoch"])


def run(spec, profile):
    static = spec.config["static"]
    exchange = spec.universe["exchange"]
    start, end = static["start_epoch"], static["end_epoch"]
    capital = static["start_margin"]
    sweep = SweepResult(spec.kind, "PORTFOLIO", exchange, capital, description=spec.name)
    sweep.record_profile(profile)
    provider, data_provider = resolve_provider(static)
    sweep.provenance = provenance.Run(spec.config, type(data_provider).__name__)
    bars, members = _fetch(data_provider, static, spec.universe, spec.named, spec.history_days)
    if bars.is_empty():
        return sweep.stop(spec.no_prices)
    sessions = _sessions(provider, exchange, start - spec.history_days * DAY, end)
    # Nothing reads a day that is no session, so a stray bar there is nothing to report.
    traded = bars.filter(pl.col("date_epoch").is_in(sessions))
    run_checks.check_prices(traded, provider, [exchange], spec.universe.get("symbols"), start, end)
    window = [s for s in sessions if start <= s <= end]
    reason = _price_error(traded, sessions, window, spec)
    if reason:
        return sweep.stop(reason)

    due = rebalance_epochs(sessions, spec.rebalance, get_calendar(exchange), start, end)
    if not due:
        return sweep.stop("no rebalance falls in the requested window")
    decided = spec.decide(traded.filter(_priced("close")), sessions, due, members)
    if all(d is None for _, d in decided):
        return sweep.stop("no rebalance could be decided, the rule needs more price history")

    # Judging a bar bad takes later closes, so only fills, marks and the benchmark use filtered bars.
    held = {s for _, decision in decided if decision is not None for s in decision.weights}
    prices, instruments = _prices(remove_price_oscillations(traded.filter(pl.col("symbol").is_in(held))), start)
    account = simulate(decided, prices, window, exchange=exchange, execution=spec.rebalance["execution"],
                       capital=capital, profile=profile)
    comparison = _benchmark(static, provider, data_provider, exchange, bars)
    return _record(sweep, spec, account, instruments, decided, comparison)
