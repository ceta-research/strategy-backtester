"""Point-in-time inputs and long-only target weights for authored strategies."""

import math
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import NamedTuple

MAX_HISTORY = 64  # 63 close-to-close returns, about one trading quarter


class HistoryPoint(NamedTuple):
    available_epoch: int
    value: float


@dataclass(frozen=True)
class Observation:
    instrument: str
    available_epoch: int
    value: float
    # Existing signals compare observations by instrument and latest reading.
    history: tuple[HistoryPoint, ...] = field(default=(), compare=False, repr=False)

    @classmethod
    def from_history(cls, instrument: str, points: Iterable[HistoryPoint]) -> "Observation":
        history = tuple(points)
        latest = history[-1]
        return cls(instrument, latest.available_epoch, latest.value, history)


@dataclass(frozen=True)
class AsOfInputs:
    as_of_epoch: int
    observations: tuple[Observation, ...]


@dataclass(frozen=True)
class TargetWeight:
    instrument: str
    weight: float


def is_finite_number(value) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def build_snapshot(data: dict) -> AsOfInputs:
    """Group visible readings by instrument and keep each window in time order."""
    if not isinstance(data, dict) or type(data.get("as_of_epoch")) is not int:
        raise ValueError("as_of_epoch must be an integer Unix timestamp in seconds")
    cutoff = data["as_of_epoch"]
    if not isinstance(data.get("observations"), list):
        raise ValueError("observations must be a list")
    readings = defaultdict(dict)
    for index, row in enumerate(data["observations"]):
        field = f"observations[{index}]"
        if not isinstance(row, dict) or type(row.get("available_epoch")) is not int:
            raise ValueError(f"{field}.available_epoch must be an integer Unix timestamp in seconds")
        available = row["available_epoch"]
        if available > cutoff:
            continue
        instrument = row.get("instrument")
        if not isinstance(instrument, str) or not instrument.strip():
            raise ValueError(f"{field}.instrument must be a nonempty string")
        if not is_finite_number(row.get("value")):
            raise ValueError(f"{field}.value must be a finite number")
        if available in readings[instrument]:
            raise ValueError(f"{field} duplicates {instrument} at available_epoch {available}")
        readings[instrument][available] = row["value"]

    observations = []
    for instrument, values in sorted(readings.items()):
        points = (HistoryPoint(at, values[at]) for at in sorted(values)[-MAX_HISTORY:])
        observations.append(Observation.from_history(instrument, points))
    return AsOfInputs(cutoff, tuple(observations))


def validate_weights(targets: list[TargetWeight]) -> None:
    if not isinstance(targets, list):
        raise ValueError("Expected a list[TargetWeight], e.g. return [] for cash")
    seen = set()
    for index, target in enumerate(targets):
        if not isinstance(target, TargetWeight):
            raise ValueError(f"targets[{index}] must be a TargetWeight(instrument, weight)")
        if not isinstance(target.instrument, str) or not target.instrument.strip():
            raise ValueError(f"targets[{index}].instrument must be a nonempty string")
        if target.instrument in seen:
            raise ValueError(f"Duplicate target for {target.instrument}")
        seen.add(target.instrument)
        if not is_finite_number(target.weight) or not 0 <= target.weight <= 1:
            raise ValueError(f"targets[{index}].weight must be a finite number between 0 and 1")
    if math.fsum(target.weight for target in targets) > 1 + 1e-12:
        raise ValueError("Total target weight must be at most 1")


def check_availability(
    targets: list[TargetWeight], available: Collection[str], *, path: str = "targets",
) -> None:
    for index, target in enumerate(targets):
        if target.instrument not in available:
            raise ValueError(f"{path}[{index}].instrument {target.instrument!r} isn't in the as-of inputs")
