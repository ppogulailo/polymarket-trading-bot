"""Pre-trade risk checks. Every order passes through `RiskManager.check` before
it can reach an exchange. Rules are independent, ordered cheapest-first, and
every rejection carries a machine-readable reason for logs and reports.

The kill switch is sticky: once tripped (manually, by file, or by the
daily-loss limit) no new orders are allowed until an operator resets it.
"""
from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass

from pmbot.config import RiskLimits
from pmbot.models import Order, OrderBook, OrderRequest, Side
from pmbot.portfolio import Portfolio

log = logging.getLogger(__name__)

EPS = 1e-9


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reason: str = "ok"

    @classmethod
    def reject(cls, reason: str) -> "RiskDecision":
        return cls(False, reason)


class RiskManager:
    def __init__(self, limits: RiskLimits):
        self.limits = limits
        self.kill_switch_reason: str | None = None
        self._seen_client_ids: set[str] = set()
        self._order_times: deque[float] = deque()
        self.rejections: dict[str, int] = {}

    # ---- kill switch -------------------------------------------------------
    @property
    def halted(self) -> bool:
        return self.kill_switch_reason is not None

    def trip(self, reason: str) -> None:
        if not self.halted:
            self.kill_switch_reason = reason
            log.error("kill_switch_tripped", extra={"reason": reason})

    def reset_kill_switch(self) -> None:
        log.warning("kill_switch_reset", extra={"previous_reason": self.kill_switch_reason})
        self.kill_switch_reason = None

    def update_pnl(self, portfolio: Portfolio, marks: dict[str, float]) -> None:
        loss = portfolio.loss_today(marks)
        if loss > self.limits.max_daily_loss:
            self.trip(f"daily_loss {loss:.2f} > {self.limits.max_daily_loss}")

    # ---- pre-trade check ---------------------------------------------------
    def check(self, req: OrderRequest, book: OrderBook | None, portfolio: Portfolio,
              open_orders: list[Order], marks: dict[str, float], now: float) -> RiskDecision:
        decision = self._check(req, book, portfolio, open_orders, marks, now)
        if decision.approved:
            self._seen_client_ids.add(req.client_order_id)
            self._order_times.append(now)
        else:
            key = decision.reason.split(" ")[0]
            self.rejections[key] = self.rejections.get(key, 0) + 1
            log.info("risk_reject", extra={"client_order_id": req.client_order_id,
                                           "token_id": req.token_id, "reason": decision.reason})
        return decision

    def _check(self, req: OrderRequest, book: OrderBook | None, portfolio: Portfolio,
               open_orders: list[Order], marks: dict[str, float], now: float) -> RiskDecision:
        L = self.limits

        if self.halted:
            return RiskDecision.reject(f"kill_switch ({self.kill_switch_reason})")
        if req.client_order_id in self._seen_client_ids:
            return RiskDecision.reject("duplicate_client_order_id")

        # Market data quality
        if book is None:
            return RiskDecision.reject("no_book")
        if book.age(now) > L.max_book_age_seconds:
            return RiskDecision.reject(f"stale_book age={book.age(now):.1f}s")
        if book.mid is None or book.spread is None:
            return RiskDecision.reject("one_sided_book")
        # Spread/liquidity guards only gate NEW risk; exits must stay possible in bad markets.
        if req.side == Side.BUY:
            if book.spread > L.max_spread + EPS:
                return RiskDecision.reject(f"spread_too_wide {book.spread:.3f}")
            if book.depth(req.side) < L.min_top_depth:
                return RiskDecision.reject(f"insufficient_liquidity {book.depth(req.side):.1f}")

        # Order sanity
        if req.size <= 0 or req.price <= 0:
            return RiskDecision.reject("non_positive_order")
        if not (0 < req.price < 1):
            return RiskDecision.reject(f"price_out_of_bounds {req.price}")
        if req.side == Side.BUY and not (L.min_price - EPS <= req.price <= L.max_price + EPS):
            return RiskDecision.reject(f"price_out_of_bounds {req.price}")
        ticks = req.price / book.tick_size
        if abs(ticks - round(ticks)) > 1e-6:
            return RiskDecision.reject(f"price_not_on_tick {req.price} tick={book.tick_size}")
        # Fat-finger collar. A sell at/above the best bid is never "giving it away",
        # so exits stay allowed even when a crash blows the spread out.
        if req.side == Side.BUY:
            collar_ok = abs(req.price - book.mid) <= L.price_collar + EPS
        else:
            collar_ok = req.price >= min(book.mid - L.price_collar, book.best_bid) - EPS
        if not collar_ok:
            return RiskDecision.reject(f"price_collar {req.price} vs mid {book.mid:.3f}")
        if req.size < book.min_order_size - EPS:
            return RiskDecision.reject(f"below_min_order_size {req.size}")
        if req.size > L.max_order_size + EPS:
            return RiskDecision.reject(f"max_order_size {req.size}")
        if req.notional > L.max_order_notional + EPS:
            return RiskDecision.reject(f"max_order_notional {req.notional:.2f}")

        # Working orders / throughput
        live = [o for o in open_orders if not o.status.is_terminal]
        if len(live) >= L.max_open_orders:
            return RiskDecision.reject("max_open_orders")
        while self._order_times and now - self._order_times[0] > 60:
            self._order_times.popleft()
        if len(self._order_times) >= L.max_orders_per_minute:
            return RiskDecision.reject("rate_limit")

        same_token = [o for o in live if o.request.token_id == req.token_id]
        held = portfolio.qty(req.token_id)

        if req.side == Side.SELL:
            reserved = sum(o.remaining for o in same_token if o.request.side == Side.SELL)
            if req.size > held - reserved + EPS:
                return RiskDecision.reject(f"insufficient_position held={held} reserved={reserved}")
            return RiskDecision(True)

        # BUY-side limits
        pending_buys = [o for o in live if o.request.side == Side.BUY]
        reserved_cash = sum(o.remaining * o.request.price for o in pending_buys)
        if req.notional > portfolio.cash - reserved_cash + EPS:
            return RiskDecision.reject("insufficient_cash")
        pending_same = sum(o.remaining for o in pending_buys if o.request.token_id == req.token_id)
        if held + pending_same + req.size > L.max_position_per_token + EPS:
            return RiskDecision.reject(f"max_position_per_token {held + pending_same + req.size:.1f}")
        exposure = portfolio.market_value(marks) + reserved_cash + req.notional
        if exposure > L.max_total_exposure + EPS:
            return RiskDecision.reject(f"max_total_exposure {exposure:.2f}")
        return RiskDecision(True)
