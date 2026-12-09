"""Pure functions that turn raw Polymarket JSON into domain models.

Kept separate from the network clients so they can be unit-tested with fixtures.
"""
from __future__ import annotations

import json
import time
from typing import Any

from pmbot.models import Level, Market, OrderBook


def _as_list(value: Any) -> list:
    """Gamma returns some arrays as JSON-encoded strings, e.g. '["Yes", "No"]'."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_market(raw: dict[str, Any]) -> Market:
    return Market(
        condition_id=raw.get("conditionId") or raw.get("condition_id") or "",
        question=raw.get("question", ""),
        slug=raw.get("slug", ""),
        outcomes=[str(o) for o in _as_list(raw.get("outcomes"))],
        token_ids=[str(t) for t in _as_list(raw.get("clobTokenIds"))],
        liquidity=_as_float(raw.get("liquidityNum", raw.get("liquidity"))),
        volume=_as_float(raw.get("volumeNum", raw.get("volume"))),
        end_date=raw.get("endDate"),
        active=bool(raw.get("active")) and not bool(raw.get("closed")),
        accepting_orders=bool(raw.get("acceptingOrders", raw.get("enableOrderBook", False))),
        volume_24h=_as_float(raw.get("volume24hr")),
        best_bid=_as_float(raw["bestBid"]) if raw.get("bestBid") is not None else None,
        best_ask=_as_float(raw["bestAsk"]) if raw.get("bestAsk") is not None else None,
    )


def parse_levels(raw_levels: list[dict[str, Any]] | None) -> list[Level]:
    levels = []
    for lvl in raw_levels or []:
        price, size = _as_float(lvl.get("price"), -1), _as_float(lvl.get("size"), -1)
        if 0 <= price <= 1 and size >= 0:
            levels.append(Level(price=price, size=size))
    return levels


def parse_book(raw: dict[str, Any], received_at: float | None = None) -> OrderBook:
    """Parse a CLOB REST `/book` response or a WebSocket `book` event.

    The API does not guarantee level ordering, so we always sort locally.
    """
    book = OrderBook(
        token_id=str(raw.get("asset_id", "")),
        bids=parse_levels(raw.get("bids") or raw.get("buys")),
        asks=parse_levels(raw.get("asks") or raw.get("sells")),
        timestamp=received_at if received_at is not None else time.time(),
        tick_size=_as_float(raw.get("tick_size"), 0.01) or 0.01,
        min_order_size=_as_float(raw.get("min_order_size"), 5.0) or 5.0,
    )
    book.sort()
    return book
