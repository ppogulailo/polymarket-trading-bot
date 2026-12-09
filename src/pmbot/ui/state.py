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

# log event name -> (UI kind, formatter)
_EVENTS: dict[str, tuple[str, Callable[[dict], str]]] = {
    "signal": ("signal", lambda e: f"{e.get('side')} {e.get('size')} @ {e.get('price')} · {e.get('reason', '')}"),
    "order_placed": ("order", lambda e: f"order {e.get('side')} {e.get('size')} @ {e.get('price')}"
                     + (f" (attempt {e['attempt']})" if e.get("attempt", 1) > 1 else "")),
    "fill": ("fill", lambda e: f"FILL {e.get('side')} {e.get('size'):g} @ {e.get('price')}"),
    "risk_reject": ("reject", lambda e: f"risk rejected: {e.get('reason')}"),
    "order_rejected": ("reject", lambda e: f"exchange rejected: {e.get('error')}"),
    "place_retry": ("warn", lambda e: f"retry #{e.get('attempt')}: {e.get('error')}"),
    "order_reconciled": ("warn", lambda e: f"order reconciled after lost ack ({e.get('status')})"),
    "order_place_failed": ("error", lambda e: "order placement failed after retries"),
    "order_expired_cancelled": ("info", lambda e: "order expired, cancelled"),
    "stale_book_skip": ("warn", lambda e: f"stale data ({e.get('age')}s): orders pulled, trading paused"),
    "kill_switch_tripped": ("halt", lambda e: f"KILL SWITCH: {e.get('reason')}"),
    "trading_halted": ("halt", lambda e: "trading halted, working orders cancelled"),
    "kill_switch_reset": ("info", lambda e: "kill switch reset by operator"),
    "ws_connected": ("feed", lambda e: f"WebSocket connected ({e.get('tokens')} markets)"),
    "ws_disconnected": ("error", lambda e: f"WebSocket disconnected: {e.get('error')}"),
    "ws_reconnecting": ("warn", lambda e: f"reconnecting in {e.get('in_seconds')}s"),
    "book_resynced": ("warn", lambda e: "order book resynced from REST"),
    "scenario": ("info", lambda e: e.get("text", "")),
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

    def add_event(self, kind: str, text: str, market: str = "", ts: float | None = None) -> None:
        self.events.appendleft({"ts": ts or time.time(), "kind": kind, "text": text, "market": market})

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
                "rejections": dict(sorted(eng.risk.rejections.items(), key=lambda kv: -kv[1])),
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
            kind, fmt = spec
            token = fields.get("token_id")
            if token is None and (cid := fields.get("client_order_id")):
                order = self.dash.engine.orders.get(cid)
                token = order.request.token_id if order else None
            self.dash.add_event(kind, fmt(fields), self.dash.label_for(token), record.created)
        except Exception:  # noqa: BLE001 - the UI must never break trading
            pass
