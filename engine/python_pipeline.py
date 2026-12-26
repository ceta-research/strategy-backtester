"""Run a stored Python signal on the closes available at each rebalance."""

import re
import sys
from contextlib import redirect_stderr
from functools import partial
from importlib import metadata
from operator import itemgetter

from engine import python_signal, rebalance_run, rule_signals, strategy_rule
from engine.calendar import get_calendar, session_date_for_epoch, session_date_str
from engine.config_loader import ConfigError, read_config
from engine.python_signal import PackageError, SignalError
from engine.rule_decision import Decision
from engine.signal_contract import AsOfInputs, Observation
from lib import provenance


def _check_dependency(pin, path):
    strategy_rule.fields(pin, path, ("name", "version"))
    name, version = pin["name"], pin["version"]
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", name):
        raise ConfigError(path + ".name", "a package name")
    if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+!-]*", version):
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
    if not isinstance(python, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", python):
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
    _check_environment(package["environment"])
    try:
        return python_signal.validate_package({
            "version": package["schema_version"], "entry_point": package["entry_point"], "source": package["source"],
        })
    except PackageError as exc:
        field = "schema_version" if exc.field == "version" else exc.field
        raise ConfigError("package." + field, str(exc)) from exc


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


def _decision(code, entry_point, at, recent, closes):
    rows = sorted(recent.values(), key=itemgetter("instrument"))
    symbols = {row["instrument"]: row["symbol"] for row in rows}
    observations = tuple(Observation(row["instrument"], closes[row["date_epoch"]], row["close"]) for row in rows)
    inputs = AsOfInputs(closes[at], observations)
    try:
        with redirect_stderr(sys.stdout):
            targets = python_signal.call(code, entry_point, inputs)
    except SignalError as exc:
        date = f" (deciding {session_date_str(at)})"
        raise SignalError(str(exc)[:python_signal.MAX_ERROR_LENGTH - len(date)] + date) from exc
    weights = {symbols[target.instrument]: target.weight for target in targets}
    path = (entry_point,)
    return Decision(weights, {symbol: path for symbol in weights}, path)


def _decisions(code, entry_point, calendar, bars, sessions, due, members):
    closes = {at: _close(calendar, at) for at in sessions}
    rows = bars.select("symbol", "instrument", "date_epoch", "close")
    snapshots = rebalance_run.snapshots(rows, sessions, due, members=set(), carry=members)
    return [(at, _decision(code, entry_point, at, recent, closes)) for at, _, recent in snapshots]


@provenance.finishes_run
def run_python_pipeline(config_path):
    config, profile, code = check_request(read_config(config_path))
    package = config["package"]
    entry_point = package["entry_point"]
    with redirect_stderr(sys.stdout):
        python_signal.load(code, entry_point)

    revision = config.get("revision", {})
    calendar = get_calendar(config["universe"]["exchange"])
    spec = rebalance_run.Strategy(
        kind="python_package", name=entry_point, universe=config["universe"], rebalance=config["rebalance"],
        named=set(), history_days=rule_signals.history_days({}),
        decide=partial(_decisions, code, entry_point, calendar),
        meta_key="python_package", meta={
            "entry_point": entry_point, "schema_version": package["schema_version"],
            "environment": package["environment"], "revision_id": revision.get("id"),
            "source_hash": revision.get("source_hash"), "environment_digest": revision.get("environment_digest"),
        },
        config=config,
    )
    return rebalance_run.run(spec, profile)
