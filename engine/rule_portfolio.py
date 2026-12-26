"""Whole-share execution, FIFO lots and close-of-session marks for a rule portfolio."""

import math
from collections import deque
from dataclasses import asdict, dataclass, field

from engine.calendar import session_date_str
from engine.execution import Fill


@dataclass
class Account:
    curve: list[tuple[int, float]]
    cash: list[float]
    trades: list[dict]


@dataclass
class _Lot:
    epoch: int
    price: float
    remaining: int
    fill: Fill
    leg: dict


@dataclass
class _Position:
    close: float
    nodes: tuple[str, ...]
    quantity: int = 0
    lots: deque = field(default_factory=deque)


def _price(bars, symbol, index):
    bar = bars.get(symbol)
    price = bar[index] if bar else None
    return price if price and price > 0 and math.isfinite(price) else None


def _shares(target):
    return math.floor(target + 1e-9)


def _trade(symbol, lot, epoch, price, quantity, sale, leg, profile):
    bought, sold = quantity / lot.fill.quantity, quantity / sale.quantity
    fills = {"entry": asdict(lot.fill), "exit": asdict(sale)} if profile.name else None
    return {
        "symbol": symbol, "quantity": quantity,
        "entry_epoch": lot.epoch, "entry_price": lot.price,
        "exit_epoch": epoch, "exit_price": price,
        "charges": lot.fill.charges * bought + sale.charges * sold,
        "slippage": lot.fill.slippage * bought + sale.slippage * sold,
        "exit_reason": "rebalance" if leg else "end_of_sim",
        "fills": fills,
        "rule": {"entry": lot.leg, "exit": leg},
    }


class _Portfolio:
    def __init__(self, capital, exchange, profile):
        self.cash = capital
        self.exchange = exchange
        self.profile = profile
        self.positions = {}
        self.waiting = {}
        self.trades = []

    def sell(self, symbol, epoch, price, quantity, leg):
        position = self.positions[symbol]
        sale = self.profile.fill(self.exchange, "SELL_SIDE", price, quantity)
        self.cash += price * sale.quantity - sale.charges - sale.slippage
        position.quantity -= sale.quantity
        remaining = sale.quantity
        while remaining:
            lot = position.lots[0]
            count = min(remaining, lot.remaining)
            self.trades.append(_trade(symbol, lot, epoch, price, count, sale, leg, self.profile))
            remaining -= count
            lot.remaining -= count
            if not lot.remaining:
                position.lots.popleft()
        if not position.quantity:
            del self.positions[symbol]

    def sell_pending(self, epoch, bars, index):
        for symbol, (quantity, leg) in list(self.waiting.items()):
            price = _price(bars, symbol, index)
            if price is not None:
                self.sell(symbol, epoch, price, quantity, leg)
                del self.waiting[symbol]

    def buy(self, epoch, orders, date, decision):
        # Fees can be rounded or capped, so price the reduced orders again before spending cash.
        while orders:
            fills = {s: self.profile.fill(self.exchange, "BUY_SIDE", p, q) for s, (p, q) in orders.items()}
            cost = sum(orders[s][0] * f.quantity + f.charges + f.slippage for s, f in fills.items())
            if cost <= self.cash:
                break
            scale = self.cash / cost
            orders = {s: (p, min(q - 1, _shares(q * scale))) for s, (p, q) in orders.items() if q > 1}
        else:
            return

        self.cash -= cost
        for symbol, fill in fills.items():
            if not fill.quantity:
                continue
            price = orders[symbol][0]
            nodes = decision.nodes[symbol]
            leg = {"rebalance_date": date, "nodes": list(nodes)}
            position = self.positions.setdefault(symbol, _Position(price, nodes))
            position.quantity += fill.quantity
            position.lots.append(_Lot(epoch, price, fill.quantity, fill, leg))

    def rebalance(self, epoch, bars, index, at, decision):
        self.waiting.clear()
        date = session_date_str(at)
        symbols = sorted(self.positions.keys() | decision.weights.keys())
        prices = {s: _price(bars, s, index) for s in symbols}
        value = self.cash + sum(p.quantity * (prices[s] or p.close) for s, p in self.positions.items())
        buys = {}
        for symbol in symbols:
            position = self.positions.get(symbol)
            price = prices[symbol]
            if price is None and position is None:
                continue
            target = _shares(value * decision.weights.get(symbol, 0) / (price or position.close))
            held = position.quantity if position else 0
            if position and target:
                position.nodes = decision.nodes[symbol]
            if held > target:
                nodes = [node for node in position.nodes if node in decision.reached]
                self.waiting[symbol] = (held - target, {"rebalance_date": date, "nodes": nodes})
            elif price is not None and held < target:
                buys[symbol] = (price, target - held)
        self.sell_pending(epoch, bars, index)
        self.buy(epoch, buys, date, decision)

    def mark(self, bars):
        value = self.cash
        for symbol, position in self.positions.items():
            position.close = _price(bars, symbol, 1) or position.close
            value += position.quantity * position.close
        return value


def simulate(decided, prices, sessions, *, exchange, execution, capital, profile):
    portfolio = _Portfolio(capital, exchange, profile)
    decisions = dict(decided)
    index = 0 if execution == "next_open" else 1
    curve, cash = [], []
    previous = None
    for epoch in sessions:
        bars = prices.get(epoch, {})
        at = previous if execution == "next_open" else epoch
        decision = decisions.get(at)
        if decision is None:
            portfolio.sell_pending(epoch, bars, index)
        else:
            portfolio.rebalance(epoch, bars, index, at, decision)
        curve.append((epoch, portfolio.mark(bars)))
        cash.append(portfolio.cash)
        previous = epoch

    # The last point includes the costs of selling all remaining positions.
    for symbol, position in list(portfolio.positions.items()):
        portfolio.sell(symbol, sessions[-1], position.close, position.quantity, None)
    if curve:
        curve[-1] = (curve[-1][0], portfolio.cash)
        cash[-1] = portfolio.cash
    return Account(curve, cash, portfolio.trades)
