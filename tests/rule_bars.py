"""Bars, rules and requests for the strategy_rule tests: no API, no network."""

import copy
import json
from datetime import date, datetime, timezone
from pathlib import Path

import polars as pl

from engine.constants import SECONDS_IN_ONE_DAY as DAY

RULES = Path(__file__).resolve().parent / "fixtures" / "rules"


def epoch(text):
    """00:00 UTC of a YYYY-MM-DD date, a daily bar's stamp."""
    d = date.fromisoformat(text)
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def weekdays(first, count):
    """count weekday epochs from the date first on."""
    out, at = [], epoch(first)
    while len(out) < count:
        if datetime.fromtimestamp(at, tz=timezone.utc).weekday() < 5:
            out.append(at)
        at += DAY
    return out


def frame(series, exchange="NSE"):
    """Bars from {symbol: [(epoch, open, close) or (epoch, open, close, volume)]}."""
    rows = []
    for symbol, bars in series.items():
        for at, open_, close, *volume in bars:
            seen = [p for p in (open_, close) if p is not None]
            rows.append({"date_epoch": at, "open": open_, "high": max(seen, default=None), "low": min(seen, default=None),
                         "close": close, "average_price": close, "volume": float(volume[0]) if volume else 1000.0,
                         "symbol": symbol, "instrument": f"{exchange}:{symbol}", "exchange": exchange})
    types = {"date_epoch": pl.Int64, "volume": pl.Float64, "symbol": pl.String, "instrument": pl.String,
             "exchange": pl.String}
    names = ["date_epoch", "open", "high", "low", "close", "average_price", "volume", "symbol", "instrument", "exchange"]
    return pl.DataFrame(rows, schema={n: types.get(n, pl.Float64) for n in names})


def closes(symbol, values, first="2025-01-01", exchange="NSE"):
    """One symbol's bars on consecutive weekdays, opening at each close."""
    return frame({symbol: [(at, v, v) for at, v in zip(weekdays(first, len(values)), values)]}, exchange)


def tripled_after(df, cut):
    """The same bars with every price after the cut tripled."""
    late = pl.when(pl.col("date_epoch") > cut).then(3.0).otherwise(1.0)
    return df.with_columns([(pl.col(c) * late).alias(c) for c in ("open", "high", "low", "close", "average_price")])


def guide_request(name):
    """The first JSON request in a guide under docs/."""
    guide = (Path(__file__).resolve().parents[1] / "docs" / name).read_text()
    return json.loads(guide.split("```json\n")[1].split("```")[0])


def example(name):
    return json.loads((RULES / f"{name}.json").read_text())


def momentum():
    return example("nse_momentum_trend_switch")


def rotation():
    return example("nyse_low_volatility_rotation")


def cash_rule(**changes):
    return {"format": "strategy_rule", "schema_version": 1, "name": "Cash reserve", "universe": {"exchange": "NSE"},
            "allocation": {"cash": {"id": "reserve"}}, "rebalance": {"frequency": "daily", "execution": "close"},
            **changes}


DELETE = object()


def edited(rule, path, value):
    """A copy of rule with the value at a dotted path set, or removed for DELETE; "a.b[0].c" steps into lists."""
    out = copy.deepcopy(rule)
    *steps, last = [int(s) if s.isdigit() else s for s in path.replace("[", ".").replace("]", "").split(".")]
    owner = out
    for step in steps:
        owner = owner[step]
    if value is DELETE:
        del owner[last]
    else:
        owner[last] = value
    return out


def request(rule, start, end, parameters=None, **static):
    cfg = {"static": {"strategy_type": "strategy_rule", "start_epoch": epoch(start), "end_epoch": epoch(end), **static},
           "rule": rule}
    if parameters is not None:
        cfg["parameters"] = parameters
    return cfg
