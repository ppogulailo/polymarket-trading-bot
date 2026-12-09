"""Local in-memory order books kept in sync from snapshots and incremental updates."""
from __future__ import annotations

import time

from pmbot.models import Level, OrderBook


class BookStore:
    def __init__(self) -> None:
        self._books: dict[str, OrderBook] = {}

    def get(self, token_id: str) -> OrderBook | None:
        return self._books.get(token_id)

    def all(self) -> dict[str, OrderBook]:
        return dict(self._books)

    def apply_snapshot(self, book: OrderBook) -> None:
        book.sort()
        self._books[book.token_id] = book

    def apply_level_update(self, token_id: str, side: str, price: float, size: float,
                           received_at: float | None = None) -> bool:
        """Apply a `price_change` entry: `size` is the NEW total size at `price` (0 removes it).

        Returns False if we have no snapshot yet for this token (caller should resync).
        """
        book = self._books.get(token_id)
        if book is None:
            return False
        levels = book.bids if side.upper() == "BUY" else book.asks
        levels = [l for l in levels if abs(l.price - price) > 1e-9]
        if size > 0:
            levels.append(Level(price=price, size=size))
        if side.upper() == "BUY":
            book.bids = levels
        else:
            book.asks = levels
        book.sort()
        book.timestamp = received_at if received_at is not None else time.time()
        return True

    def touch(self, token_id: str, received_at: float | None = None) -> None:
        """Mark a book as fresh (e.g. on a heartbeat-like event that confirms the feed is alive)."""
        if book := self._books.get(token_id):
            book.timestamp = received_at if received_at is not None else time.time()

    def touch_all(self, received_at: float | None = None) -> None:
        now = received_at if received_at is not None else time.time()
        for book in self._books.values():
            book.timestamp = now

    def set_tick_size(self, token_id: str, tick_size: float) -> None:
        if book := self._books.get(token_id):
            book.tick_size = tick_size
