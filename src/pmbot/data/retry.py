"""Async retry with exponential backoff and jitter."""
from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")
log = logging.getLogger(__name__)


class RetryExhausted(Exception):
    pass


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    attempts: int = 5,
    base_delay: float = 0.5,
    max_delay: float = 15.0,
    retry_on: tuple[type[BaseException], ...] = (Exception,),
    op: str = "operation",
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await fn()
        except retry_on as exc:  # noqa: PERF203
            last_exc = exc
            if attempt == attempts:
                break
            delay = min(max_delay, base_delay * 2 ** (attempt - 1)) * (0.5 + random.random() / 2)
            log.warning("retrying", extra={"op": op, "attempt": attempt, "delay": round(delay, 2),
                                           "error": repr(exc)})
            await sleep(delay)
    raise RetryExhausted(f"{op} failed after {attempts} attempts: {last_exc!r}") from last_exc


def backoff_delays(base: float = 1.0, cap: float = 30.0):
    """Infinite generator of reconnect delays: 1, 2, 4, ... capped, with jitter."""
    attempt = 0
    while True:
        yield min(cap, base * 2 ** attempt) * (0.5 + random.random() / 2)
        attempt += 1
