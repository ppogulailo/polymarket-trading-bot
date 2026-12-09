"""Example strategy: midpoint mean reversion.

THIS IS A PLACEHOLDER TO EXERCISE THE PIPELINE, NOT A PROFITABLE STRATEGY.
It buys when the midpoint drops sharply below its EMA and exits when
price reverts, hits a take-profit, or hits a stop-loss.
"""
from __future__ import annotations

import math

from pmbot.models import OrderBook, Side, Signal
from pmbot.strategy.base import Strategy, StrategyContext


def _round_to_tick(price: float, tick: float, side: Side) -> float:
    steps = price / tick
    steps = math.floor(steps + 1e-9) if side == Side.BUY else math.ceil(steps - 1e-9)
    return round(steps * tick, 6)


class MeanReversionStrategy(Strategy):
    name = "mean_reversion"

    def __init__(self, ema_alpha: float = 0.1, entry_threshold: float = 0.015,
                 take_profit: float = 0.02, stop_loss: float = 0.04, order_size: float = 20.0,
                 max_position: float = 100.0, warmup: int = 20, cooldown_seconds: float = 5.0,
                 aggressive: bool = True):
        self.ema_alpha = ema_alpha
        self.entry_threshold = entry_threshold
        self.take_profit = take_profit
        self.stop_loss = stop_loss
        self.order_size = order_size
        self.max_position = max_position
        self.warmup = warmup
        self.cooldown_seconds = cooldown_seconds
        self.aggressive = aggressive
        self.reset()

    def reset(self) -> None:
        self._ema: dict[str, float] = {}
        self._count: dict[str, int] = {}
        self._entry: dict[str, float] = {}
        self._last_signal_at: dict[str, float] = {}

    def on_book(self, book: OrderBook, ctx: StrategyContext) -> list[Signal]:
        mid = book.mid
        if mid is None or book.best_bid is None or book.best_ask is None:
            return []
        token = book.token_id
        ema = self._ema.get(token, mid)
        ema = self.ema_alpha * mid + (1 - self.ema_alpha) * ema
        self._ema[token] = ema
        self._count[token] = self._count.get(token, 0) + 1

        if self._count[token] < self.warmup or ctx.has_open_order:
            return []
        if ctx.now - self._last_signal_at.get(token, -math.inf) < self.cooldown_seconds:
            return []

        signal: Signal | None = None
        if ctx.position > 0:
            entry = self._entry.get(token, mid)
            exit_px = book.best_bid if self.aggressive else _round_to_tick(mid, book.tick_size, Side.SELL)
            exit_size = min(ctx.position, self.order_size)  # exit in clips, like entries
            if mid >= ema or mid >= entry + self.take_profit:
                signal = Signal(token, Side.SELL, exit_px, exit_size, "revert/take_profit")
            elif mid <= entry - self.stop_loss:
                signal = Signal(token, Side.SELL, exit_px, exit_size, "stop_loss")
        if signal is None and mid < ema - self.entry_threshold and ctx.position < self.max_position:
            size = min(self.order_size, self.max_position - ctx.position)
            px = book.best_ask if self.aggressive else _round_to_tick(mid, book.tick_size, Side.BUY)
            signal = Signal(token, Side.BUY, px, size, f"mid {mid:.3f} < ema {ema:.3f}")
            self._entry[token] = px

        if signal:
            self._last_signal_at[token] = ctx.now
            return [signal]
        return []
