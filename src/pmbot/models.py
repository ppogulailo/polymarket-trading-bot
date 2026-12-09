"""Core domain models shared by every layer of the bot.

Prices on Polymarket are probabilities in the range (0, 1); sizes are in
outcome shares. One share pays 1 USDC if the outcome resolves YES.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(str, Enum):
    PENDING = "PENDING"        # created locally, not yet acknowledged
    OPEN = "OPEN"              # resting on the book
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"

    @property
    def is_terminal(self) -> bool:
        return self in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED)


@dataclass(frozen=True)
class Level:
    price: float
    size: float


@dataclass
class OrderBook:
    """L2 order book for one outcome token.

    bids are kept sorted best-first (highest price first),
    asks are kept sorted best-first (lowest price first).
    """

    token_id: str
    bids: list[Level] = field(default_factory=list)
    asks: list[Level] = field(default_factory=list)
    timestamp: float = field(default_factory=time.time)  # seconds, local receive time
    tick_size: float = 0.01
    min_order_size: float = 5.0

    def sort(self) -> None:
        self.bids = sorted((l for l in self.bids if l.size > 0), key=lambda l: -l.price)
        self.asks = sorted((l for l in self.asks if l.size > 0), key=lambda l: l.price)

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    @property
    def spread(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid

    def depth(self, side: Side, levels: int = 5) -> float:
        """Total size of the top N levels a taker on `side` would consume."""
        book_side = self.asks if side == Side.BUY else self.bids
        return sum(l.size for l in book_side[:levels])

    def age(self, now: float | None = None) -> float:
        return (now if now is not None else time.time()) - self.timestamp


@dataclass(frozen=True)
class Signal:
    """What a strategy wants to do. Strategies never talk to the exchange directly."""

    token_id: str
    side: Side
    price: float
    size: float
    reason: str = ""


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str
    token_id: str
    side: Side
    price: float
    size: float

    @property
    def notional(self) -> float:
        return self.price * self.size


@dataclass
class Order:
    request: OrderRequest
    status: OrderStatus = OrderStatus.PENDING
    exchange_order_id: str | None = None
    filled_size: float = 0.0
    avg_fill_price: float = 0.0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    reject_reason: str | None = None

    @property
    def remaining(self) -> float:
        return max(0.0, self.request.size - self.filled_size)


@dataclass(frozen=True)
class Fill:
    client_order_id: str
    token_id: str
    side: Side
    price: float
    size: float
    fee: float = 0.0
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class Market:
    """A Polymarket market (binary question) as returned by the Gamma API."""

    condition_id: str
    question: str
    slug: str
    outcomes: list[str]
    token_ids: list[str]
    liquidity: float
    volume: float
    end_date: str | None
    active: bool
    accepting_orders: bool
    volume_24h: float = 0.0
    best_bid: float | None = None
    best_ask: float | None = None

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2
