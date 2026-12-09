"""HTTP clients for Polymarket's public, read-only endpoints (no auth needed)."""
from __future__ import annotations

import logging
import time

import httpx

from pmbot.config import ApiConfig
from pmbot.data.parsing import parse_book, parse_market
from pmbot.data.retry import retry_async
from pmbot.models import Market, OrderBook

log = logging.getLogger(__name__)



class RetryableHttpError(Exception):
    """5xx or 429: worth retrying. Other 4xx errors are bugs/bad input and fail fast."""


RETRYABLE = (httpx.TransportError, RetryableHttpError)


def _check(resp: httpx.Response) -> None:
    if resp.status_code == 429 or resp.status_code >= 500:
        raise RetryableHttpError(f"HTTP {resp.status_code} from {resp.url}")
    resp.raise_for_status()


class GammaClient:
    """Market discovery: questions, outcomes, token IDs, liquidity."""

    def __init__(self, cfg: ApiConfig, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self._client = client or httpx.AsyncClient(base_url=cfg.gamma_url, timeout=cfg.request_timeout)

    async def list_markets(self, limit: int = 20, order: str = "liquidityNum") -> list[Market]:
        async def call():
            resp = await self._client.get(
                "/markets",
                params={"active": "true", "closed": "false", "limit": limit,
                        "order": order, "ascending": "false"},
            )
            _check(resp)
            return resp.json()

        raw = await retry_async(call, attempts=self.cfg.max_retries, retry_on=RETRYABLE, op="gamma.markets")
        markets = [parse_market(m) for m in raw]
        tradable = [m for m in markets if m.active and m.accepting_orders and len(m.token_ids) == 2]
        key = (lambda m: m.volume_24h) if order == "volume24hr" else (lambda m: m.liquidity)
        return sorted(tradable, key=key, reverse=True)

    async def aclose(self) -> None:
        await self._client.aclose()


class ClobRestClient:
    """Order book snapshots from the CLOB REST API."""

    def __init__(self, cfg: ApiConfig, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self._client = client or httpx.AsyncClient(base_url=cfg.clob_url, timeout=cfg.request_timeout)

    async def get_book(self, token_id: str) -> OrderBook:
        async def call():
            resp = await self._client.get("/book", params={"token_id": token_id})
            _check(resp)
            return resp.json()

        raw = await retry_async(call, attempts=self.cfg.max_retries, retry_on=RETRYABLE, op="clob.book")
        raw.setdefault("asset_id", token_id)
        return parse_book(raw, received_at=time.time())

    async def aclose(self) -> None:
        await self._client.aclose()
