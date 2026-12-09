"""Trading engine: the single code path shared by simulation, paper and live modes.

On every order book update:
  1. let the exchange match working orders -> apply fills to the portfolio
  2. mark-to-market, update daily P&L, trip the kill switch if the loss limit is hit
  3. cancel orders older than their TTL
  4. ask the strategy for signals
  5. each signal -> OrderRequest -> RiskManager.check -> Exchange.place_order (with retries)
"""
from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from pmbot.execution.base import Exchange, ExchangeError, OrderRejected
from pmbot.models import Fill, Order, OrderBook, OrderRequest, OrderStatus, Signal
from pmbot.portfolio import Portfolio
from pmbot.risk.manager import RiskManager
from pmbot.strategy.base import Strategy, StrategyContext

log = logging.getLogger(__name__)


@dataclass
class EngineStats:
    book_updates: int = 0
    signals: int = 0
    risk_rejected: int = 0
    orders_placed: int = 0
    exchange_retries: int = 0
    exchange_rejected: int = 0
    ambiguous_recovered: int = 0
    place_failed: int = 0
    fills: int = 0
    filled_shares: float = 0.0
    cancels: int = 0
    stale_skips: int = 0
    events: list[str] = field(default_factory=list)


class TradingEngine:
    def __init__(self, strategy: Strategy, risk: RiskManager, exchange: Exchange,
                 portfolio: Portfolio, order_ttl_seconds: float = 60.0, place_attempts: int = 4,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, run_id: str = "pm"):
        self.strategy = strategy
        self.risk = risk
        self.exchange = exchange
        self.portfolio = portfolio
        self.order_ttl = order_ttl_seconds
        self.place_attempts = place_attempts
        self._sleep = sleep
        self._seq = itertools.count(1)
        self.run_id = run_id
        self.orders: dict[str, Order] = {}
        self.books: dict[str, OrderBook] = {}
        self.marks: dict[str, float] = {}
        self.stats = EngineStats()
        self._halt_handled = False

    # ---- queries -----------------------------------------------------------
    def open_orders(self) -> list[Order]:
        return [o for o in self.orders.values() if not o.status.is_terminal]

    def has_open_order(self, token_id: str) -> bool:
        return any(o.request.token_id == token_id for o in self.open_orders())

    # ---- main entry point --------------------------------------------------
    async def on_book(self, book: OrderBook, now: float) -> None:
        self.stats.book_updates += 1
        self.books[book.token_id] = book
        if book.mid is not None:
            self.marks[book.token_id] = book.mid

        self._apply_fills(await self.exchange.on_book(book, now))

        self.risk.update_pnl(self.portfolio, self.marks)
        if self.risk.halted:
            await self._handle_halt(now)
            return

        await self._cancel_stale(now)

        # Blind-market guard: if this token's data is stale, pull working orders and do nothing.
        if book.age(now) > self.risk.limits.max_book_age_seconds:
            self.stats.stale_skips += 1
            for order in self.open_orders():
                if order.request.token_id == book.token_id:
                    await self.exchange.cancel_order(order.request.client_order_id, now)
                    self.stats.cancels += 1
            if self.stats.stale_skips == 1 or self.stats.stale_skips % 50 == 0:
                log.warning("stale_book_skip", extra={"token_id": book.token_id,
                                                      "age": round(book.age(now), 1)})
            return

        ctx = StrategyContext(position=self.portfolio.qty(book.token_id),
                              has_open_order=self.has_open_order(book.token_id), now=now)
        for signal in self.strategy.on_book(book, ctx):
            await self.submit(signal, now)

    async def submit(self, signal: Signal, now: float) -> Order | None:
        self.stats.signals += 1
        log.info("signal", extra={"token_id": signal.token_id[:12], "side": signal.side.value,
                                  "price": signal.price, "size": signal.size, "reason": signal.reason})
        req = OrderRequest(
            client_order_id=f"{self.run_id}-{self.strategy.name}-{next(self._seq):06d}",
            token_id=signal.token_id, side=signal.side,
            price=round(signal.price, 6), size=round(signal.size, 6),
        )
        decision = self.risk.check(req, self.books.get(req.token_id), self.portfolio,
                                   self.open_orders(), self.marks, now)
        if not decision.approved:
            self.stats.risk_rejected += 1
            return None

        order = await self._place_with_retry(req, now)
        self._apply_fills(self.exchange.drain_fills())
        return order

    # ---- internals ---------------------------------------------------------
    async def _place_with_retry(self, req: OrderRequest, now: float) -> Order | None:
        for attempt in range(1, self.place_attempts + 1):
            try:
                order = await self.exchange.place_order(req, now)  # same client id every time
                self.orders[req.client_order_id] = order
                self.stats.orders_placed += 1
                log.info("order_placed", extra={"client_order_id": req.client_order_id,
                                                "side": req.side.value, "price": req.price,
                                                "size": req.size, "attempt": attempt})
                return order
            except OrderRejected as exc:
                self.stats.exchange_rejected += 1
                self.orders[req.client_order_id] = Order(req, OrderStatus.REJECTED, reject_reason=str(exc),
                                                         created_at=now, updated_at=now)
                log.warning("order_rejected", extra={"client_order_id": req.client_order_id,
                                                     "error": str(exc)})
                return None
            except ExchangeError as exc:
                self.stats.exchange_retries += 1
                log.warning("place_retry", extra={"client_order_id": req.client_order_id,
                                                  "attempt": attempt, "error": str(exc)})
                await self._sleep(min(2.0, 0.1 * 2 ** attempt))

        # Ambiguous: we never got an ack. Reconcile with the exchange before giving up,
        # otherwise we might believe we have no order while one is actually working.
        if (order := self.exchange.get_order(req.client_order_id)) is not None:
            self.orders[req.client_order_id] = order
            self.stats.ambiguous_recovered += 1
            log.warning("order_reconciled", extra={"client_order_id": req.client_order_id,
                                                   "status": order.status.value})
            return order
        self.stats.place_failed += 1
        log.error("order_place_failed", extra={"client_order_id": req.client_order_id})
        return None

    def _apply_fills(self, fills: list[Fill]) -> None:
        for fill in fills:
            self.portfolio.apply_fill(fill)
            self.stats.fills += 1
            self.stats.filled_shares += fill.size
            # Adopt orders the exchange knows about but we lost track of (lost-ack case).
            if fill.client_order_id not in self.orders:
                if (order := self.exchange.get_order(fill.client_order_id)) is not None:
                    self.orders[fill.client_order_id] = order
            log.info("fill", extra={"client_order_id": fill.client_order_id, "side": fill.side.value,
                                    "price": fill.price, "size": fill.size, "fee": fill.fee})

    async def _cancel_stale(self, now: float) -> None:
        for order in self.open_orders():
            if now - order.created_at > self.order_ttl:
                await self.exchange.cancel_order(order.request.client_order_id, now)
                self.stats.cancels += 1
                log.info("order_expired_cancelled", extra={"client_order_id": order.request.client_order_id})

    async def cancel_all(self, now: float) -> None:
        for order in self.open_orders():
            await self.exchange.cancel_order(order.request.client_order_id, now)
            self.stats.cancels += 1

    async def _handle_halt(self, now: float) -> None:
        if not self._halt_handled:
            self._halt_handled = True
            self.stats.events.append(f"kill_switch: {self.risk.kill_switch_reason}")
            await self.cancel_all(now)
            log.error("trading_halted", extra={"reason": self.risk.kill_switch_reason,
                                               "portfolio": self.portfolio.snapshot(self.marks)})

    def resume(self) -> None:
        """Operator reset after a halt. The daily-loss baseline is rebased to current
        equity (the operator has acknowledged the loss); otherwise it would re-trip instantly."""
        if not self.risk.halted:
            return
        self.portfolio.starting_equity = self.portfolio.equity(self.marks)
        self.risk.reset_kill_switch()
        self._halt_handled = False

    def status(self) -> dict:
        return {
            "halted": self.risk.halted,
            "halt_reason": self.risk.kill_switch_reason,
            "open_orders": len(self.open_orders()),
            "portfolio": self.portfolio.snapshot(self.marks),
            "risk_rejections": dict(self.risk.rejections),
            "stats": {k: v for k, v in vars(self.stats).items() if k != "events"},
        }
