"""Live market data over Polymarket's market WebSocket channel.

- Subscribes to a set of outcome token IDs.
- Sends the application-level `PING` every 10s (server answers `PONG`).
- Reconnects forever with exponential backoff; the server re-sends full `book`
  snapshots on every (re)subscribe, so local books self-heal after a drop.
- Handles `book`, `price_change`, `tick_size_change`, `last_trade_price`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import websockets

from pmbot.data.book_store import BookStore
from pmbot.data.parsing import parse_book
from pmbot.data.retry import backoff_delays

log = logging.getLogger(__name__)

UpdateCallback = Callable[[str], None]


class MarketFeedHandler:
    """Pure message handler (no I/O) so it can be unit-tested with recorded messages."""

    def __init__(self, store: BookStore, on_update: UpdateCallback | None = None,
                 tracked: set[str] | None = None):
        self.store = store
        self.on_update = on_update
        self.tracked = tracked  # None = track everything we have a snapshot for
        self.stats = {"book": 0, "price_change": 0, "tick_size_change": 0,
                      "last_trade_price": 0, "unknown": 0, "missing_snapshot": 0,
                      "other_outcome": 0, "trimmed": 0, "desync": 0}
        self.needs_resync: set[str] = set()
        self.last_trade: dict[str, float] = {}

    def handle_raw(self, raw: str) -> None:
        if raw == "PONG":
            # The connection is alive and no change events arrived, so every book we hold
            # is still current. Quiet markets must not look "stale" just because nobody traded.
            self.store.touch_all()
            return
        if raw in ("PING", ""):
            return
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("ws_bad_json", extra={"raw": raw[:200]})
            return
        events = data if isinstance(data, list) else [data]
        for event in events:
            if isinstance(event, dict):
                self.handle_event(event)

    def handle_event(self, event: dict[str, Any]) -> None:
        now = time.time()
        etype = event.get("event_type")
        touched: set[str] = set()

        if etype == "book":
            book = parse_book(event, received_at=now)
            self.store.apply_snapshot(book)
            touched.add(book.token_id)
        elif etype == "price_change":
            # Current schema: a list under `price_changes`, each with its own asset_id.
            changes = event.get("price_changes") or event.get("changes") or []
            last_change: dict[str, dict] = {}
            for ch in changes:
                token = str(ch.get("asset_id") or event.get("asset_id") or "")
                if self.tracked is not None and token not in self.tracked:
                    # A binary market's events also carry the complementary outcome's book.
                    self.stats["other_outcome"] += 1
                    continue
                ok = self.store.apply_level_update(
                    token, str(ch.get("side", "")), float(ch["price"]), float(ch["size"]), now)
                if not ok:
                    self.stats["missing_snapshot"] += 1
                    self.needs_resync.add(token)
                    continue
                touched.add(token)
                last_change[token] = ch
            # best_bid/best_ask describe the book after the whole event: verify once per token
            for token, ch in last_change.items():
                self._verify_top(token, ch)
        elif etype == "tick_size_change":
            token = str(event.get("asset_id", ""))
            self.store.set_tick_size(token, float(event.get("new_tick_size", 0.01)))
            touched.add(token)
        elif etype == "last_trade_price":
            token = str(event.get("asset_id", ""))
            self.last_trade[token] = float(event.get("price", 0))
            self.store.touch(token, now)
        else:
            self.stats["unknown"] += 1
            return

        self.stats[etype] += 1
        if self.on_update:
            for token in touched:
                self.on_update(token)


    def _verify_top(self, token: str, ch: dict[str, Any]) -> None:
        """The server reports the best bid/ask after each change and that is authoritative.

        Observed on live data: when an order is matched against the complementary outcome,
        a stale level can survive locally without an explicit size-0 update. Levels better
        than the server's top are therefore trimmed on the spot; only if the books still
        disagree is the token flagged for a full REST resnapshot.
        """
        book = self.store.get(token)
        try:
            srv_bid = float(ch["best_bid"]) if ch.get("best_bid") not in (None, "", "0") else None
            srv_ask = float(ch["best_ask"]) if ch.get("best_ask") not in (None, "", "0") else None
        except (TypeError, ValueError):
            return

        def mismatch() -> bool:
            return ((srv_bid is not None and (book.best_bid is None or abs(book.best_bid - srv_bid) > 1e-9))
                    or (srv_ask is not None and (book.best_ask is None or abs(book.best_ask - srv_ask) > 1e-9)))

        if not mismatch():
            return
        if srv_bid is not None:
            book.bids = [l for l in book.bids if l.price <= srv_bid + 1e-9]
        if srv_ask is not None:
            book.asks = [l for l in book.asks if l.price >= srv_ask - 1e-9]
        if mismatch():
            self.stats["desync"] += 1
            self.needs_resync.add(token)
        else:
            self.stats["trimmed"] += 1


class MarketWebSocket:
    def __init__(self, url: str, token_ids: list[str], handler: MarketFeedHandler,
                 ping_interval: float = 10.0):
        self.url = url
        self.token_ids = token_ids
        self.handler = handler
        self.ping_interval = ping_interval
        self.connected = asyncio.Event()
        self.reconnects = 0
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        delays = backoff_delays()
        while not self._stop.is_set():
            try:
                async with websockets.connect(self.url, ping_interval=None, open_timeout=15) as ws:
                    await ws.send(json.dumps({"assets_ids": self.token_ids, "type": "market"}))
                    log.info("ws_connected", extra={"tokens": len(self.token_ids)})
                    self.connected.set()
                    delays = backoff_delays()  # reset backoff after a good connect
                    pinger = asyncio.create_task(self._ping(ws))
                    try:
                        async for msg in ws:
                            self.handler.handle_raw(msg if isinstance(msg, str) else msg.decode())
                            if self._stop.is_set():
                                break
                    finally:
                        pinger.cancel()
            except (OSError, websockets.WebSocketException, asyncio.TimeoutError) as exc:
                log.warning("ws_disconnected", extra={"error": repr(exc)})
            self.connected.clear()
            if self._stop.is_set():
                break
            self.reconnects += 1
            delay = next(delays)
            log.info("ws_reconnecting", extra={"in_seconds": round(delay, 1), "reconnects": self.reconnects})
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _ping(self, ws) -> None:
        while True:
            await asyncio.sleep(self.ping_interval)
            await ws.send("PING")
