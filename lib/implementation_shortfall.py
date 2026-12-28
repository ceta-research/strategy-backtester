"""What a participation ceiling and per-side costs imply for recorded round trips."""

from decimal import Decimal
from math import fsum, isfinite


def _amount(value, name):
    if type(value) not in (int, float) or value < 0 or (isinstance(value, float) and not isfinite(value)):
        raise ValueError(f"{name} must be a finite non-negative number")
    return Decimal(str(value))


def _capacities(volumes, participation):
    remaining = {}
    for row in volumes:
        if not isinstance(row, dict):
            raise ValueError("expected a volume record")
        symbol, epoch = row.get("symbol"), row.get("epoch")
        if not isinstance(symbol, str) or not symbol.strip() or type(epoch) is not int:
            raise ValueError("volume needs a symbol and integer epoch")
        key = (symbol, epoch)
        if key in remaining:
            raise ValueError(f"duplicate volume for {symbol} at {epoch}")
        shares = row.get("volume")
        remaining[key] = None if shares is None else int(_amount(shares, "volume") * participation)
    return remaining


def _allocate(trade, quantity, remaining):
    symbol = trade.get("symbol", "")
    if not isinstance(symbol, str):
        raise ValueError("symbol must be a string")
    start, end = trade.get("entry_epoch"), trade.get("exit_epoch")
    if type(start) is not int or type(end) is not int or end < start:
        raise ValueError("entry_epoch and exit_epoch must be integers in chronological order")

    keys = {"entry": (symbol, start), "exit": (symbol, end)}
    # Both legs of a same-bar round trip draw from the same pool.
    legs_per_bar = 2 if start == end else 1
    filled = quantity
    missing = []
    capacities = {}
    for leg, key in keys.items():
        available = remaining.get(key)
        if available is None:
            missing.append(leg)
        else:
            if "order_value" in trade:
                available = Decimal(available) / legs_per_bar
            else:
                available = int(available // legs_per_bar)
            filled = min(filled, available)
        capacities[f"{leg}_capacity"] = available
    for key in keys.values():
        if remaining.get(key) is not None:
            remaining[key] -= filled

    limited = filled < quantity
    return {
        "symbol": symbol, "entry_epoch": start, "exit_epoch": end, **capacities,
        "quantity": quantity, "filled_quantity": filled, "unfilled_quantity": quantity - filled,
        "missing_volume": missing,
        "liquidity_limited": None if missing and not limited else limited,
    }


def _estimate_trade(trade, remaining, slippage_rate, fee_rate):
    if not isinstance(trade, dict):
        raise ValueError("expected a recorded trade object")
    quantity = trade.get("quantity")
    if "order_value" in trade:
        quantity = _amount(quantity, "quantity")
        if not quantity or not _amount(trade["order_value"], "order_value"):
            raise ValueError("quantity and order_value must be positive")
    elif type(quantity) is not int or quantity <= 0:
        raise ValueError("quantity must be a positive whole number")
    side = trade.get("side", "LONG")
    if side not in ("LONG", "SHORT"):
        raise ValueError("side must be LONG or SHORT")
    entry = _amount(trade.get("entry_price"), "entry_price")
    exit_price = _amount(trade.get("exit_price"), "exit_price")
    if not entry:
        raise ValueError("entry_price must be positive")

    row = _allocate(trade, quantity, remaining)
    filled = row["filled_quantity"]
    turnover = (entry + exit_price) * filled
    if fee_rate is None:
        fees = _amount(trade.get("charges"), "charges") * filled / quantity
    else:
        fees = turnover * fee_rate
    move = exit_price - entry if side == "LONG" else entry - exit_price
    fees = round(fees, 2)
    slippage = round(turnover * slippage_rate, 2)
    opportunity = round(move * (quantity - filled), 2)
    for field, value in row.items():
        if isinstance(value, Decimal):
            row[field] = float(value)
    return {
        **row, "side": side, "turnover": float(round(turnover, 2)),
        "estimated_fees": float(fees), "slippage": float(slippage),
        "opportunity_cost": float(opportunity), "shortfall": float(fees + slippage + opportunity),
    }


def estimate_shortfall(trades, *, participation_pct, slippage_bps, volumes=(), fee_bps=None):
    """Estimate implementation shortfall against the recorded quantities at reference prices.

    Supply BacktestResult trades and optional rows of symbol, epoch and volume in shares.
    Only trades sized by order_value can consume fractional shares. Unknown volume
    leaves that leg uncapped and flagged. Prorate charges unless fee_bps replaces them. Both rates
    apply to filled turnover. Forgone gross P&L can be negative for a losing trade.
    """
    participation = _amount(participation_pct, "participation_pct") / 100
    if not 0 < participation <= 1:
        raise ValueError("participation_pct must be above 0 and at most 100")
    slippage_rate = _amount(slippage_bps, "slippage_bps") / 10_000
    fee_rate = None if fee_bps is None else _amount(fee_bps, "fee_bps") / 10_000
    remaining = _capacities(volumes, participation)
    rows = []
    for index, trade in enumerate(trades):
        try:
            rows.append(_estimate_trade(trade, remaining, slippage_rate, fee_rate))
        except ArithmeticError as exc:
            raise ValueError(f"trades[{index}]: monetary amount overflow") from exc
        except ValueError as exc:
            raise ValueError(f"trades[{index}]: {exc}") from exc

    summary = {
        "trade_count": len(rows),
        "liquidity_limited_trades": sum(row["liquidity_limited"] is True for row in rows),
        "missing_volume_trades": sum(bool(row["missing_volume"]) for row in rows),
    }
    for field in ("quantity", "filled_quantity", "unfilled_quantity"):
        summary[field] = sum(row[field] for row in rows)
    for field in ("turnover", "estimated_fees", "slippage", "opportunity_cost", "shortfall"):
        summary[field] = round(fsum(row[field] for row in rows), 2)
    return {
        "participation_pct": participation_pct, "slippage_bps": slippage_bps, "fee_bps": fee_bps,
        "missing_volume_policy": "uncapped_leg", "summary": summary, "trades": rows,
    }
