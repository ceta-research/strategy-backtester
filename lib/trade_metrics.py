"""Lot matching, trade outcomes and portfolio turnover for backtests and forward records."""

from collections import defaultdict, deque
from dataclasses import dataclass
from math import fsum, isfinite


def gross_trade_pnl(entry_price, exit_price, quantity=None, side="LONG", *, order_value=None):
    """Use the simulator's order of operations so half-cent ties round the same way."""
    if (quantity is None) == (order_value is None):
        raise ValueError("supply either quantity or order_value")
    if order_value is not None:
        for value in (order_value, entry_price):
            if type(value) not in (int, float) or not isfinite(value) or value <= 0:
                raise ValueError("order_value and entry_price must be finite and positive")
    move = exit_price - entry_price if side == "LONG" else entry_price - exit_price
    return move * quantity if order_value is None else move / entry_price * order_value


def trade_pnl(entry_price, exit_price, quantity=None, side="LONG", charges=0.0, slippage=0.0, *,
              order_value=None):
    """Return gross profit and the cent-rounded net profit used to classify a trade."""
    gross = gross_trade_pnl(entry_price, exit_price, quantity, side, order_value=order_value)
    return gross, round(gross - charges - slippage, 2)


class TradeOutcomes:
    """Only matched quantities have realized P&L. Kelly uses the unrounded win fraction."""

    def __init__(self, trades):
        self.wins, self.losses = [], []
        for trade in trades:
            pnl = trade["net_pnl"]
            if pnl is None:
                continue
            if pnl > 0:
                self.wins.append(trade)
            else:
                self.losses.append(trade)
        count = len(self.wins) + len(self.losses)
        self.win_fraction = len(self.wins) / count if count else None
        self.win_rate = round(self.win_fraction, 4) if count else None


def _traded_value(trade):
    # Several trades can share an order's fill. Only the matched shares belong to this row.
    fills = trade.get("fills") or {}
    entry = (fills.get("entry") or {}).get("price", trade["entry_price"])
    exit_price = (fills.get("exit") or {}).get("price", trade["exit_price"])
    return trade["quantity"] * (entry if exit_price is None else entry + exit_price)


def portfolio_turnover(values, trades):
    """Gross traded value over mean sampled equity for the entire interval."""
    if len(values) < 2:
        return None
    average = fsum(values) / len(values)
    if average <= 0:
        return None
    return fsum(_traded_value(t) for t in trades) / average


def match_lots(lots, quantity):
    """Consume up to quantity shares from a FIFO queue, yielding each lot and matched size."""
    while lots and quantity:
        lot = lots[0]
        matched = min(quantity, lot.remaining)
        quantity -= matched
        lot.remaining -= matched
        if not lot.remaining:
            lots.popleft()
        yield lot, matched


def matched_cost(quantity, entry_cost, entry_quantity, exit_cost, exit_quantity):
    """Prorate each leg's cost over the shares that closed together."""
    return entry_cost * (quantity / entry_quantity) + exit_cost * (quantity / exit_quantity)


@dataclass
class _Lot:
    side: str
    price: float
    charges: float
    quantity: int
    remaining: int


def trades_from_fills(fills):
    """Yield matched trade rows and any open remainders. Backtest rows are already matched."""
    positions = defaultdict(deque)
    for fill in fills:
        if "entry_price" in fill:
            yield fill
            continue

        side, quantity = fill["side"], fill["quantity"]
        price, charges = fill["price"], fill.get("charges")
        if charges is None:
            charges = 0
        if side not in ("BUY", "SELL") or type(quantity) is not int or quantity < 0:
            raise ValueError("a fill needs a BUY or SELL side and a non-negative whole quantity")
        if type(price) not in (int, float) or not isfinite(price) or price < 0:
            raise ValueError("a fill needs a finite non-negative price")
        if type(charges) not in (int, float) or not isfinite(charges):
            raise ValueError("fill charges must be finite numbers")
        lots = positions[fill["symbol"]]
        remaining = quantity
        if lots and lots[0].side != side:
            for lot, count in match_lots(lots, quantity):
                remaining -= count
                cost = matched_cost(count, lot.charges, lot.quantity, charges, quantity)
                direction = "LONG" if lot.side == "BUY" else "SHORT"
                _, net = trade_pnl(lot.price, price, count, direction, cost, 0)
                yield dict(entry_price=lot.price, exit_price=price, quantity=count, net_pnl=net)
        if remaining:
            lots.append(_Lot(side, price, charges, quantity, remaining))

    for lots in positions.values():
        for lot in lots:
            yield dict(entry_price=lot.price, exit_price=None, quantity=lot.remaining, net_pnl=None)
