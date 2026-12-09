"""Strategy interface.

A strategy is pure decision logic: it receives market state and returns
Signals. It never places orders, never sees API keys, and cannot bypass
risk checks. This is the seam where a client's existing trading logic
plugs in unchanged: wrap it in a class implementing `on_book`.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from pmbot.models import OrderBook, Signal


@dataclass(frozen=True)
class StrategyContext:
    position: float            # shares currently held in this token
    has_open_order: bool       # an order for this token is already working
    now: float                 # current time (simulated or wall clock)


class Strategy(ABC):
    name: str = "base"

    @abstractmethod
    def on_book(self, book: OrderBook, ctx: StrategyContext) -> list[Signal]:
        """Called on every order book update for a subscribed token."""

    def reset(self) -> None:  # optional
        """Clear internal state (used between simulation runs)."""
