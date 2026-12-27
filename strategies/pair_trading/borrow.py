"""Daily stock loans for the multi-day pairs runner."""

from dataclasses import dataclass, field
from datetime import date, timedelta
from math import fsum, isfinite
from sys import float_info


_EPOCH = date(1970, 1, 1)


def index_quotes(rows):
    """Validate once and share the dated quotes across slippage runs."""
    if not isinstance(rows, list):
        raise ValueError("borrow must be a list of daily quotes")
    quotes = {}
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"borrow[{i}] must be a daily quote")
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not symbol or symbol != symbol.strip():
            raise ValueError(f"borrow[{i}] needs a symbol")
        try:
            day = date.fromisoformat(row.get("date"))
            if day.isoformat() != row["date"]:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError(f"borrow[{i}] needs a date in YYYY-MM-DD format") from None
        key = symbol, (day - _EPOCH).days
        if key in quotes:
            raise ValueError(f"duplicate borrow quote for {symbol} on {day}")
        rate = row.get("annual_rate_pct")
        if rate is not None and (type(rate) not in (int, float) or not 0 <= rate <= float_info.max):
            raise ValueError(f"borrow[{i}].annual_rate_pct must be finite and non-negative")
        quantity = row.get("available_quantity")
        if quantity is not None and (type(quantity) is not int or quantity < 0):
            raise ValueError(f"borrow[{i}].available_quantity must be a non-negative integer")
        quotes[key] = row
    return quotes


@dataclass
class Loan:
    symbol: str
    quantity: float
    accrued: float = 0.0
    missing_rate_dates: list[str] = field(default_factory=list)

    @property
    def cost(self):
        return round(self.accrued, 2)


class BorrowBook:
    def __init__(self, quotes):
        self.quotes = quotes
        self.rejected = []

    def allows(self, loan, pair, day, active):
        """Check total inventory after covers and higher-ranked openings."""
        if self.quotes is None:
            return True
        available = self.quotes.get((loan.symbol, day), {}).get("available_quantity")
        used = fsum(other.quantity for other in active if other.symbol == loan.symbol)
        if available is not None and used + loan.quantity <= available:
            return True
        self.rejected.append({
            "pair": pair, "symbol": loan.symbol, "date": (_EPOCH + timedelta(days=day)).isoformat(),
            "requested_quantity": loan.quantity, "on_loan": used, "available_quantity": available,
            "reason": "missing_availability" if available is None else "insufficient_availability",
        })
        return False

    def accrue(self, loan, start, end, close):
        """The starting session's mark and rate apply until the next session (ACT/365)."""
        if self.quotes is None:
            return
        rate = self.quotes.get((loan.symbol, start), {}).get("annual_rate_pct")
        if rate is None:
            loan.missing_rate_dates.append((_EPOCH + timedelta(days=start)).isoformat())
        else:
            loan.accrued += loan.quantity * close * (rate / (100 * 365)) * (end - start)
            if not isfinite(loan.accrued):
                raise ValueError(f"borrow cost overflow for {loan.symbol}")

    def report(self, trades):
        status = "complete"
        if self.quotes is None:
            status = "not_supplied"
        elif (any(r["available_quantity"] is None for r in self.rejected)
              or any(t["missing_borrow_rate_dates"] for t in trades)):
            status = "missing_data"
        return {
            "status": status,
            "total_cost": round(fsum(t["borrow_cost"] for t in trades), 2),
            "rejected_openings": self.rejected,
        }
