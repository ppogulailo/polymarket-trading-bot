"""Paper exchange: simulates order matching against a REAL (or synthetic) order book.

Matching model (deliberately conservative):
- A marketable limit order takes liquidity immediately, walking the book level
  by level up to its limit price and the displayed size. Anything left rests.
- A resting order fills (at its own limit price) only once the opposite side
  reaches it, limited by the displayed size there. Another order joining our
  side at the same price is NOT a fill: queue position is unknown.
- Liquidity we consume is remembered until the book at that level changes, so
  the same displayed size cannot be "filled" twice.

Failure injection hooks make it possible to test retries, lost acks and
partial fills deterministically.
"""
from __future__ import annotations

import itertools
import logging
import random
from dataclasses import dataclass, replace

from pmbot.execution.base import Exchange, ExchangeError, OrderRejected
from pmbot.models import Fill, Level, Order, OrderBook, OrderRequest, OrderStatus, Side

log = logging.getLogger(__name__)


@dataclass
class FailureModel:
    place_error_rate: float = 0.0      # raise ExchangeError BEFORE the order is accepted
    lost_ack_rate: float = 0.0         # accept the order, then raise (ambiguous outcome)
    reject_rate: float = 0.0           # definitive rejection
    max_fill_per_match: float | None = None  # cap per match -> forces partial fills


class PaperExchange(Exchange):
    def __init__(self, fee_rate: float = 0.0, failures: FailureModel | None = None,
                 rng: random.Random | None = None):
        self.fee_rate = fee_rate
        self.failures = failures or FailureModel()
        self.rng = rng or random.Random(0)
        self.orders: dict[str, Order] = {}
        self.fills: list[Fill] = []
        self.books: dict[str, OrderBook] = {}
        self._consumed: dict[tuple[str, str, float], float] = {}
        self._ids = itertools.count(1)
        self.place_calls = 0
        self.duplicates_absorbed = 0   # retries of already-accepted orders (lost acks)
        self._fill_cursor = 0

    def drain_fills(self) -> list[Fill]:
        new = self.fills[self._fill_cursor:]
        self._fill_cursor = len(self.fills)
        return new

    def get_order(self, client_order_id: str) -> Order | None:
        return self.orders.get(client_order_id)

    async def place_order(self, req: OrderRequest, now: float) -> Order:
        self.place_calls += 1
        # Idempotency: a retry of an order we already accepted returns the original.
        if (existing := self.orders.get(req.client_order_id)) is not None:
            self.duplicates_absorbed += 1
            return existing

        f = self.failures
        roll = self.rng.random()
        if roll < f.place_error_rate:
            raise ExchangeError("simulated network error (order NOT accepted)")
        if roll < f.place_error_rate + f.reject_rate:
            raise OrderRejected("simulated exchange rejection")

        order = Order(request=req, status=OrderStatus.OPEN,
                      exchange_order_id=f"paper-{next(self._ids)}", created_at=now, updated_at=now)
        self.orders[req.client_order_id] = order
        if (book := self.books.get(req.token_id)) is not None:
            self._take(order, book, now)

        if self.rng.random() < f.lost_ack_rate:
            raise ExchangeError("simulated lost ack (order WAS accepted)")
        return order

    async def cancel_order(self, client_order_id: str, now: float) -> Order | None:
        order = self.orders.get(client_order_id)
        if order is None or order.status.is_terminal:
            return order
        order.status = OrderStatus.CANCELLED
        order.updated_at = now
        return order

    async def on_book(self, book: OrderBook, now: float) -> list[Fill]:
        prev = self.books.get(book.token_id)
        self.books[book.token_id] = book
        self._refresh_consumed(prev, book)
        for order in list(self.orders.values()):
            if order.request.token_id == book.token_id and not order.status.is_terminal:
                self._rest_match(order, book, now)
        return self.drain_fills()

    # ---- matching ----------------------------------------------------------
    def _available(self, token: str, side: str, level: Level) -> float:
        return max(0.0, level.size - self._consumed.get((token, side, level.price), 0.0))

    def _consume(self, token: str, side: str, price: float, size: float) -> None:
        key = (token, side, price)
        self._consumed[key] = self._consumed.get(key, 0.0) + size

    def _refresh_consumed(self, prev: OrderBook | None, book: OrderBook) -> None:
        """Forget consumption at a level once the displayed size there changes."""
        if prev is None:
            return
        for side, old_levels, new_levels in (("ask", prev.asks, book.asks), ("bid", prev.bids, book.bids)):
            old = {l.price: l.size for l in old_levels}
            new = {l.price: l.size for l in new_levels}
            for price in set(old) | set(new):
                if old.get(price) != new.get(price):
                    self._consumed.pop((book.token_id, side, price), None)

    def _fill(self, order: Order, price: float, size: float, now: float) -> None:
        cap = self.failures.max_fill_per_match
        if cap is not None:
            size = min(size, cap)
        size = min(size, order.remaining)
        if size <= 1e-9:
            return
        fee = round(price * size * self.fee_rate, 9)
        total = order.avg_fill_price * order.filled_size + price * size
        order.filled_size += size
        order.avg_fill_price = total / order.filled_size
        order.status = OrderStatus.FILLED if order.remaining <= 1e-9 else OrderStatus.PARTIALLY_FILLED
        order.updated_at = now
        req = order.request
        self.fills.append(Fill(req.client_order_id, req.token_id, req.side, price, size, fee, now))

    def _take(self, order: Order, book: OrderBook, now: float) -> None:
        req = order.request
        if req.side == Side.BUY:
            levels, side_key = book.asks, "ask"
            crosses = lambda p: p <= req.price + 1e-9  # noqa: E731
        else:
            levels, side_key = book.bids, "bid"
            crosses = lambda p: p >= req.price - 1e-9  # noqa: E731
        for level in levels:
            if order.remaining <= 1e-9 or not crosses(level.price):
                break
            avail = self._available(req.token_id, side_key, level)
            if avail <= 0:
                continue
            before = order.filled_size
            self._fill(order, level.price, min(avail, order.remaining), now)
            self._consume(req.token_id, side_key, level.price, order.filled_size - before)
            if self.failures.max_fill_per_match is not None:
                break  # one partial per event when capping

    def _rest_match(self, order: Order, book: OrderBook, now: float) -> None:
        """A resting order fills at ITS limit price once the opposite side reaches it."""
        req = order.request
        if req.side == Side.BUY:
            crossing = [l for l in book.asks if l.price <= req.price + 1e-9]
            side_key = "ask"
        else:
            crossing = [l for l in book.bids if l.price >= req.price - 1e-9]
            side_key = "bid"
        for level in crossing:
            if order.remaining <= 1e-9:
                break
            avail = self._available(req.token_id, side_key, level)
            if avail <= 0:
                continue
            before = order.filled_size
            self._fill(order, req.price, min(avail, order.remaining), now)
            self._consume(req.token_id, side_key, level.price, order.filled_size - before)
            if self.failures.max_fill_per_match is not None:
                break


def clone_book(book: OrderBook) -> OrderBook:
    return replace(book, bids=list(book.bids), asks=list(book.asks))
