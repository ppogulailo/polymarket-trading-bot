"""Exchange interface shared by the paper and live implementations."""
from __future__ import annotations

from abc import ABC, abstractmethod

from pmbot.models import Fill, Order, OrderBook, OrderRequest


class ExchangeError(Exception):
    """Transient failure talking to the exchange (network, 5xx, timeout).

    The order may or may not have been accepted: callers must retry with the
    SAME client_order_id so the exchange can de-duplicate.
    """


class OrderRejected(Exception):
    """The exchange definitively refused the order (do not retry)."""


class Exchange(ABC):
    @abstractmethod
    async def place_order(self, req: OrderRequest, now: float) -> Order:
        """Submit a GTC limit order. Must be idempotent on req.client_order_id."""

    @abstractmethod
    async def cancel_order(self, client_order_id: str, now: float) -> Order | None:
        """Cancel a working order. Cancelling a terminal/unknown order is a no-op."""

    @abstractmethod
    async def on_book(self, book: OrderBook, now: float) -> list[Fill]:
        """Process a market data update; return all fills not yet reported."""

    @abstractmethod
    def drain_fills(self) -> list[Fill]:
        """Return fills not yet reported (including immediate fills from place_order)."""

    @abstractmethod
    def get_order(self, client_order_id: str) -> Order | None: ...
