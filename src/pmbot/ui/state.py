"""Dashboard state: everything the web UI shows, gathered from the running engine.

Events are captured from the bot's own structured log records, so the UI shows
exactly what the logs record (no second, divergent event path).
"""
from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from pmbot.config import RiskLimits
from pmbot.engine import TradingEngine
from pmbot.models import Side

REASONS = {
    "kill_switch": "trading is stopped",
    "duplicate_client_order_id": "duplicate order",
    "no_book": "no market data yet",
    "stale_book": "market data is stale",
    "one_sided_book": "only one side of the book is quoted",
    "spread_too_wide": "spread is too wide",
    "insufficient_liquidity": "not enough liquidity",
    "non_positive_order": "invalid order size or price",
    "price_out_of_bounds": "price outside the allowed range",
    "price_not_on_tick": "price not on the market's tick",
    "price_collar": "price too far from the market",
    "below_min_order_size": "order below the market minimum",
    "max_order_size": "order size limit",
    "max_order_notional": "order value limit",
    "max_open_orders": "too many open orders",
    "rate_limit": "too many orders per minute",
    "insufficient_position": "not enough shares to sell",
    "insufficient_cash": "not enough cash",
    "max_position_per_token": "position limit per market",
    "max_total_exposure": "total exposure limit",
}


def humanize_reason(reason: str | None) -> str:
    key = (reason or "").split(" ")[0]
    return REASONS.get(key, key.replace("_", " "))


def _verb(side: str | None, past: bool = False) -> str:
    if side == "BUY":
        return "Bought" if past else "buy"
    return "Sold" if past else "sell"


def _n(v) -> str:
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return str(v)


# log event name -> (UI kind, headline, detail)
_EVENTS: dict[str, tuple[str, Callable[[dict], str], Callable[[dict], str]]] = {
    "signal": ("signal", lambda e: f"Strategy wants to {_verb(e.get('side'))} {_n(e.get('size'))} at {_n(e.get('price'))}",
               lambda e: e.get("reason", "")),
    "order_placed": ("order", lambda e: f"Placed {_verb(e.get('side'))} order: {_n(e.get('size'))} at {_n(e.get('price'))}",
                     lambda e: f"accepted on attempt {e['attempt']}" if e.get("attempt", 1) > 1 else ""),
    "fill": ("fill", lambda e: f"{_verb(e.get('side'), True)} {_n(e.get('size'))} at {_n(e.get('price'))}", lambda e: ""),
    "risk_reject": ("reject", lambda e: f"Blocked: {humanize_reason(e.get('reason'))}", lambda e: e.get("reason", "")),
    "order_rejected": ("reject", lambda e: "Exchange refused the order", lambda e: str(e.get("error", ""))),
    "place_retry": ("warn", lambda e: f"Order didn't go through, retrying (attempt {e.get('attempt')})",
                    lambda e: str(e.get("error", ""))),
    "order_reconciled": ("warn", lambda e: "Lost confirmation recovered from the exchange; no duplicate sent",
                         lambda e: f"status {e.get('status')}"),
    "order_place_failed": ("error", lambda e: "Order failed after all retries", lambda e: ""),
    "order_expired_cancelled": ("info", lambda e: "Cancelled an order that rested too long", lambda e: ""),
    "stale_book_skip": ("warn", lambda e: "Market data went stale: pulled orders and paused this market",
                        lambda e: f"last update {e.get('age')}s ago"),
    "kill_switch_tripped": ("halt", lambda e: "Trading stopped", lambda e: str(e.get("reason", ""))),
    "trading_halted": ("halt", lambda e: "Open orders cancelled", lambda e: ""),
    "kill_switch_reset": ("info", lambda e: "Trading resumed by operator", lambda e: ""),
    "ws_connected": ("feed", lambda e: f"Connected to the live feed ({e.get('tokens')} markets)", lambda e: ""),
    "ws_disconnected": ("error", lambda e: "Live feed disconnected", lambda e: str(e.get("error", ""))),
    "ws_reconnecting": ("warn", lambda e: f"Reconnecting in {e.get('in_seconds')}s", lambda e: ""),
    "book_resynced": ("warn", lambda e: "Order book reloaded after a mismatch with the exchange", lambda e: ""),
}


class Dashboard:
    def __init__(self, engine: TradingEngine, labels: dict[str, str], limits: RiskLimits,
                 mode: str, feed: Callable[[], dict] | None = None):
        self.engine = engine
        self.labels = labels
        self.limits = limits
        self.mode = mode
        self.feed = feed or (lambda: {})
        self.started_at = time.time()
        self.events: deque[dict] = deque(maxlen=400)
        self.equity: deque[tuple[float, float]] = deque(maxlen=900)
        self.mids: dict[str, deque[float]] = {t: deque(maxlen=240) for t in labels}
        self.extra: dict[str, Any] = {}
        self._handler = _CaptureHandler(self)

    # ---- lifecycle ---------------------------------------------------------
    def attach(self) -> None:
        logging.getLogger().addHandler(self._handler)

    def detach(self) -> None:
        logging.getLogger().removeHandler(self._handler)

    def label_for(self, token: str | None) -> str:
        if not token:
            return ""
        for full, label in self.labels.items():
            if full.startswith(str(token)):
                return label
        return str(token)[:12]

    def add_event(self, kind: str, text: str, market: str = "", ts: float | None = None,
                  detail: str = "") -> None:
        self.events.appendleft({"ts": ts or time.time(), "kind": kind, "text": text,
                                "detail": detail, "market": market})

    def sample(self) -> None:
        """Called about once a second (or per simulation step) to extend the charts."""
        self.equity.append((time.time(), round(self.engine.portfolio.equity(self.engine.marks), 4)))
        for token in self.labels:
            if (mid := self.engine.marks.get(token)) is not None:
                self.mids[token].append(round(mid, 4))

    # ---- snapshot for the API ----------------------------------------------
    def state(self) -> dict:
        eng, pf, marks = self.engine, self.engine.portfolio, self.engine.marks
        open_orders = eng.open_orders()
        reserved = sum(o.remaining * o.request.price for o in open_orders if o.request.side == Side.BUY)
        equity = pf.equity(marks)
        markets = []
        for token, label in self.labels.items():
            book = eng.books.get(token)
            pos = pf.positions.get(token)
            markets.append({
                "token": token, "label": label,
                "bid": book.best_bid if book else None, "ask": book.best_ask if book else None,
                "mid": round(book.mid, 4) if book and book.mid is not None else None,
                "spread": round(book.spread, 4) if book and book.spread is not None else None,
                "depth_bid": round(sum(l.size for l in book.bids[:5]), 1) if book else 0,
                "depth_ask": round(sum(l.size for l in book.asks[:5]), 1) if book else 0,
                "position": round(pos.qty, 4) if pos else 0.0,
                "avg_price": round(pos.avg_price, 4) if pos and pos.qty else None,
                "upnl": round(pos.qty * (marks.get(token, pos.avg_price) - pos.avg_price), 4) if pos else 0.0,
                "history": list(self.mids.get(token, [])),
            })
        return {
            "mode": self.mode,
            "started_at": self.started_at,
            "now": time.time(),
            "halted": eng.risk.halted,
            "halt_reason": eng.risk.kill_switch_reason,
            "positions": sum(1 for p in pf.positions.values() if p.qty > 0),
            "feed": self.feed(),
            "kpis": {
                "equity": round(equity, 2),
                "starting": round(pf.starting_equity or 0, 2),
                "pnl": round(equity - (pf.starting_equity or 0), 2),
                "cash": round(pf.cash, 2),
                "realized": round(pf.realized_pnl, 2),
                "unrealized": round(pf.unrealized_pnl(marks), 2),
                "fills": eng.stats.fills,
                "orders": eng.stats.orders_placed,
                "signals": eng.stats.signals,
                "risk_rejected": eng.stats.risk_rejected,
                "retries": eng.stats.exchange_retries,
                "stale_skips": eng.stats.stale_skips,
            },
            "risk": {
                "exposure": round(pf.market_value(marks) + reserved, 2),
                "max_exposure": self.limits.max_total_exposure,
                "daily_loss": round(pf.loss_today(marks), 2),
                "max_daily_loss": self.limits.max_daily_loss,
                "open_orders": len(open_orders),
                "max_open_orders": self.limits.max_open_orders,
                "max_position": self.limits.max_position_per_token,
                "rejections": [{"rule": humanize_reason(k), "count": v}
                               for k, v in sorted(eng.risk.rejections.items(), key=lambda kv: -kv[1])],
            },
            "markets": markets,
            "open_orders": [{
                "id": o.request.client_order_id, "market": self.label_for(o.request.token_id),
                "side": o.request.side.value, "price": o.request.price, "size": o.request.size,
                "filled": round(o.filled_size, 4), "status": o.status.value,
            } for o in open_orders],
            "equity": [e for _, e in self.equity],
            "events": list(self.events)[:120],
            "extra": self.extra,
        }


class _CaptureHandler(logging.Handler):
    def __init__(self, dash: Dashboard):
        super().__init__(level=logging.INFO)
        self.dash = dash

    def emit(self, record: logging.LogRecord) -> None:
        spec = _EVENTS.get(record.getMessage())
        if spec is None:
            return
        try:
            fields = vars(record)
            kind, headline, detail = spec
            token = fields.get("token_id")
            if token is None and (cid := fields.get("client_order_id")):
                order = self.dash.engine.orders.get(cid)
                token = order.request.token_id if order else None
            self.dash.add_event(kind, headline(fields), self.dash.label_for(token), record.created,
                                detail(fields))
        except Exception:  # noqa: BLE001 - the UI must never break trading
            pass
