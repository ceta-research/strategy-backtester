"""Deterministic, per-order execution for long equity delivery and paper orders."""

from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType

from engine.charges import calculate_charges

DEFAULT_SLIPPAGE_RATE = 0.0005


@dataclass(frozen=True, slots=True)
class Fill:
    requested_quantity: int
    quantity: int
    price: float
    charges: float
    slippage: float


@dataclass(frozen=True, slots=True)
class ExecutionProfile:
    name: str
    extra_fee_bps: int
    spread_bps: int
    slippage_rate: float
    entry_fill_pct: int
    fee_schedule: str = "DELIVERY"

    def fill(self, exchange: str, side: str, price: float, quantity: int) -> Fill:
        """Fill a sized order at a reference quote. Cancel unfilled buys and liquidate sells in full.

        Slippage includes half the spread. It's reported separately from the reference
        price for the result builder, which deducts it once when computing net P&L.
        """
        if side not in ("BUY_SIDE", "SELL_SIDE"):
            raise ValueError("side must be BUY_SIDE or SELL_SIDE")
        if type(quantity) is not int or quantity < 0:
            raise ValueError("quantity must be a non-negative whole number")
        buy = side == "BUY_SIDE"
        if type(price) not in (int, float) or not isfinite(price) or price < 0 or (buy and price == 0):
            raise ValueError("invalid reference price")
        filled = quantity * self.entry_fill_pct // 100 if buy else quantity
        if not filled:
            return Fill(quantity, 0, 0.0, 0.0, 0.0)

        rate = self.slippage_rate + self.spread_bps / 20_000
        fill_price = price * (1 + rate if buy else 1 - rate)
        # Legacy runs assessed fees on the reference notional before slippage.
        notional = filled * (fill_price if self.name else price)
        charges = calculate_charges(exchange, notional, trade_type=self.fee_schedule, which_side=side)
        if self.extra_fee_bps:
            charges = round(charges + notional * self.extra_fee_bps / 10_000, 2)
        return Fill(quantity, filled, fill_price, charges, filled * price * rate)


# Give changed assumptions a new name so a saved config keeps its meaning.
PROFILES = MappingProxyType({
    p.name: p for p in (
        ExecutionProfile("delivery_v1", extra_fee_bps=0, spread_bps=0, slippage_rate=0.0005, entry_fill_pct=100),
        ExecutionProfile("stress_v1", extra_fee_bps=2, spread_bps=10, slippage_rate=0.001, entry_fill_pct=50),
    )
})


def execution_profile(name: str, *, slippage_rate=DEFAULT_SLIPPAGE_RATE) -> ExecutionProfile:
    """Only unprofiled runs take a caller-supplied slippage rate."""
    if name == "":
        return ExecutionProfile("", extra_fee_bps=0, spread_bps=0, slippage_rate=slippage_rate, entry_fill_pct=100)
    if not isinstance(name, str) or name not in PROFILES:
        raise ValueError("an empty string or one of " + ", ".join(PROFILES))
    return PROFILES[name]
