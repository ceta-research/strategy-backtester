"""Run a stored Python signal on the closes available at each rebalance."""

import re
import sys
from collections import defaultdict, deque
from contextlib import redirect_stderr
from functools import partial
from importlib import metadata

import polars as pl

from engine import python_signal, rebalance_run, strategy_rule
from engine.calendar import get_calendar, session_date_for_epoch, session_date_str
from engine.config_loader import ConfigError, read_config
from engine.errors import DataFetchError
from engine.python_signal import PackageError, SignalError
from engine.rule_decision import Decision
from engine.rule_schedule import HISTORY_DAYS
from engine.signal_contract import MAX_HISTORY, AsOfInputs, HistoryPoint, Observation
from engine.strategy_rule import matches
from lib import provenance

PACKAGE_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
PACKAGE_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+!-]*")
PYTHON_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+")


def _check_dependency(pin, path):
    strategy_rule.fields(pin, path, ("name", "version"))
    name, version = pin["name"], pin["version"]
    if not matches(PACKAGE_NAME, name):
        raise ConfigError(path + ".name", "a package name")
    if not matches(PACKAGE_VERSION, version):
        raise ConfigError(path + ".version", "an exact version")
    try:
        here = metadata.version(name)
    except metadata.PackageNotFoundError as exc:
        raise ConfigError(path, f"{name} {version} was requested but {name} is not installed here") from exc
    if here != version:
        raise ConfigError(path, f"{name} {here} is installed here, not {version}")


def _check_environment(environment):
    path = "package.environment"
    strategy_rule.fields(environment, path, ("python", "dependencies"))
    python = environment["python"]
    here = f"{sys.version_info.major}.{sys.version_info.minor}"
    if not matches(PYTHON_VERSION, python):
        raise ConfigError(path + ".python", f"a Python minor version such as {here}")
    if python != here:
        raise ConfigError(path + ".python", f"Python {here}, which runs here, not {python}")
    dependencies = environment["dependencies"]
    if not isinstance(dependencies, list):
        raise ConfigError(path + ".dependencies", "an array of dependencies")
    for i, pin in enumerate(dependencies):
        _check_dependency(pin, f"{path}.dependencies[{i}]")


def _check_package(package):
    strategy_rule.fields(package, "package", ("format", "schema_version", "entry_point", "source", "environment"))
    if package["format"] != "python_package":
        raise ConfigError("package.format", "python_package")
    if type(package["schema_version"]) is not int or package["schema_version"] != 1:
        raise ConfigError("package.schema_version", "version 1")
    _check_environment(package["environment"])
    try:
        return python_signal.compile_source(package["source"], package["entry_point"])
    except PackageError as exc:
        raise ConfigError("package." + exc.field, str(exc)) from exc


def check_request(raw):
    """Compile without executing and keep the source out of the config recorded with the result."""
    strategy_rule.fields(raw, "", ("static", "package", "universe", "rebalance"), ("revision",))
    static, profile = rebalance_run.check_static(raw["static"], "python_package")
    strategy_rule.check_universe(raw["universe"], "universe")
    strategy_rule.check_rebalance(raw["rebalance"], "rebalance")
    static["data_provider"] = rebalance_run.check_provider(static, raw["universe"]["exchange"])
    rebalance_run.check_revision(raw, "environment_digest")
    code = _check_package(raw["package"])
    package = {k: v for k, v in raw["package"].items() if k != "source"}
    return {**raw, "static": static, "package": package}, profile, code


def _close(calendar, at):
    """The session's close, or the regular one for a session the calendar doesn't know."""
    day = session_date_for_epoch(at)
    close = calendar.session_close_epoch(day)
    if close is None:
        _, regular = calendar.regular_session.on_date(day, calendar.tz)
        return int(regular.timestamp())
    return close


def _decision(code, entry_point, at, recent, as_of, windows):
    symbols = {row["instrument"]: row["symbol"] for row in recent.values()}
    observations = tuple(Observation.from_history(name, windows[name]) for name in sorted(symbols))
    inputs = AsOfInputs(as_of, observations)
    try:
        targets = python_signal.call(code, entry_point, inputs)
    except SignalError as exc:
        date = f" (deciding {session_date_str(at)})"
        raise SignalError(str(exc)[:python_signal.MAX_ERROR_LENGTH - len(date)] + date) from exc
    # A symbol left out is sold just the same, and one kept here has its whole price history loaded.
    weights = {symbols[target.instrument]: target.weight for target in targets if target.weight}
    path = (entry_point,)
    return Decision(weights, {symbol: path for symbol in weights}, path)


def _refuse_duplicates(bars):
    """The NSE table holds its last day twice while it is updated, and a signal must not get either by chance."""
    twice = bars.select("date_epoch", "instrument").filter(pl.struct("date_epoch", "instrument").is_duplicated())
    if not twice.is_empty():
        at, instrument = twice.row(0)
        raise DataFetchError(f"the price query returned more than one bar for {instrument} on {session_date_str(at)}")


def _decisions(code, entry_point, calendar, bars, sessions, due, members, history=None):
    _refuse_duplicates(bars)
    closes = {at: _close(calendar, at) for at in sessions}
    windows = defaultdict(lambda: deque(maxlen=MAX_HISTORY))

    def remember(row):
        windows[row["instrument"]].append(HistoryPoint(closes[row["date_epoch"]], row["close"]))

    snapshots = rebalance_run.snapshots(bars, sessions, due, members=set(), carry=members, on_reading=remember)
    decided = []
    for at, _, recent in snapshots:
        if history is not None:
            history.record(at, recent, "no_recent_close")
        decided.append((at, _decision(code, entry_point, at, recent, closes[at], windows)))
    return decided


@provenance.finishes_run
def run_python_pipeline(config_path):
    # The platform takes a run's reason from stderr, so nothing the user's code prints may reach it.
    with redirect_stderr(sys.stdout):
        return _run(*check_request(read_config(config_path)))


def _run(config, profile, code):
    package = config["package"]
    entry_point = package["entry_point"]
    python_signal.load(code, entry_point)

    calendar = get_calendar(config["universe"]["exchange"])
    spec = rebalance_run.Strategy(
        name=entry_point, universe=config["universe"], rebalance=config["rebalance"],
        named=set(), history_days=HISTORY_DAYS,
        decide=partial(_decisions, code, entry_point, calendar),
        meta_key="python_package", meta={
            "entry_point": entry_point, "schema_version": package["schema_version"],
            "environment": package["environment"], **rebalance_run.revision_meta(config, "environment_digest"),
        },
        config=config,
    )
    return rebalance_run.run(spec, profile)
