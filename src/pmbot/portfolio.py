"""Cash, positions and P&L accounting.

Polymarket has no shorting: to bet against an outcome you buy the other
outcome's token. So positions are always >= 0 and a SELL can only reduce
an existing position.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from pmbot.models import Fill, Side


@dataclass
class Position:
    qty: float = 0.0
    avg_price: float = 0.0


class PortfolioError(Exception):
    pass


@dataclass
class Portfolio:
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    realized_pnl: float = 0.0
    fees_paid: float = 0.0
    starting_equity: float | None = None  # baseline for the daily-loss limit

    def __post_init__(self) -> None:
        if self.starting_equity is None:
            self.starting_equity = self.cash

    def qty(self, token_id: str) -> float:
        pos = self.positions.get(token_id)
        return pos.qty if pos else 0.0

    def apply_fill(self, fill: Fill) -> None:
        pos = self.positions.setdefault(fill.token_id, Position())
        notional = fill.price * fill.size
        if fill.side == Side.BUY:
            new_qty = pos.qty + fill.size
            pos.avg_price = (pos.avg_price * pos.qty + notional) / new_qty
            pos.qty = new_qty
            self.cash -= notional + fill.fee
        else:
            if fill.size > pos.qty + 1e-9:
                raise PortfolioError(
                    f"sell {fill.size} > held {pos.qty} for {fill.token_id} (shorting not possible)")
            self.realized_pnl += (fill.price - pos.avg_price) * fill.size
            pos.qty -= fill.size
            self.cash += notional - fill.fee
            if pos.qty <= 1e-9:
                pos.qty, pos.avg_price = 0.0, 0.0
        self.realized_pnl -= fill.fee
        self.fees_paid += fill.fee
        self.cash = round(self.cash, 9)

    def market_value(self, marks: dict[str, float]) -> float:
        total = 0.0
        for token, pos in self.positions.items():
            mark = marks.get(token, pos.avg_price)
            total += pos.qty * mark
        return total

    def equity(self, marks: dict[str, float]) -> float:
        return self.cash + self.market_value(marks)

    def unrealized_pnl(self, marks: dict[str, float]) -> float:
        return sum(pos.qty * (marks.get(t, pos.avg_price) - pos.avg_price)
                   for t, pos in self.positions.items())

    def loss_today(self, marks: dict[str, float]) -> float:
        return max(0.0, (self.starting_equity or 0.0) - self.equity(marks))

    def snapshot(self, marks: dict[str, float]) -> dict:
        return {
            "cash": round(self.cash, 4),
            "equity": round(self.equity(marks), 4),
            "realized_pnl": round(self.realized_pnl, 4),
            "unrealized_pnl": round(self.unrealized_pnl(marks), 4),
            "positions": {t: {"qty": round(p.qty, 4), "avg_price": round(p.avg_price, 4)}
                          for t, p in self.positions.items() if p.qty > 0},
        }
