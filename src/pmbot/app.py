"""Paper trading on LIVE Polymarket data.

Real order books in, simulated fills out. Uses the exact same TradingEngine,
RiskManager and strategy code as the simulator; only the data source differs.
"""
from __future__ import annotations

import asyncio
import json
import logging
import signal
import time
from pathlib import Path

from pmbot.config import Config
from pmbot.data.book_store import BookStore
from pmbot.data.clients import ClobRestClient, GammaClient
from pmbot.data.ws_feed import MarketFeedHandler, MarketWebSocket
from pmbot.engine import TradingEngine
from pmbot.execution.live import LiveExchange
from pmbot.execution.paper import PaperExchange, clone_book
from pmbot.portfolio import Portfolio
from pmbot.risk.manager import RiskManager
from pmbot.strategy import build_strategy

log = logging.getLogger(__name__)


async def resolve_tokens(cfg: Config, gamma: GammaClient) -> dict[str, str]:
    """Return {token_id: human label}. Explicit token IDs win; otherwise pick liquid markets."""
    if cfg.trading.token_ids:
        return {t: t[:12] + "…" for t in cfg.trading.token_ids}
    markets = await gamma.list_markets(limit=50)
    chosen = markets[: cfg.trading.auto_discover_markets]
    if not chosen:
        raise RuntimeError("No active markets with an order book found")
    # Trade the first outcome (usually "Yes") of each market.
    return {m.token_ids[0]: f"{m.question[:60]} [{m.outcomes[0] if m.outcomes else '?'}]" for m in chosen}


async def run_paper(cfg: Config, minutes: float | None = None,
                    gamma: GammaClient | None = None, rest: ClobRestClient | None = None,
                    stop: asyncio.Event | None = None) -> dict:
    if cfg.trading.mode == "live":
        LiveExchange(cfg)  # raises: live trading is gated behind explicit approval
    exchange = PaperExchange(fee_rate=cfg.trading.fee_rate)

    gamma, rest = gamma or GammaClient(cfg.api), rest or ClobRestClient(cfg.api)
    labels = await resolve_tokens(cfg, gamma)
    for token, label in labels.items():
        log.info("subscribed_market", extra={"token_id": token, "market": label})

    store = BookStore()
    for token in labels:
        store.apply_snapshot(await rest.get_book(token))

    queue: asyncio.Queue[str] = asyncio.Queue()
    pending: set[str] = set()

    def on_update(token: str) -> None:
        if token in labels and token not in pending:   # coalesce bursts of updates
            pending.add(token)
            queue.put_nowait(token)

    handler = MarketFeedHandler(store, on_update)
    ws = MarketWebSocket(cfg.api.ws_url, list(labels), handler, cfg.api.ws_ping_interval)

    portfolio = Portfolio(cash=cfg.trading.starting_cash)
    risk = RiskManager(cfg.risk)
    strategy = build_strategy(cfg.strategy.name, cfg.strategy.params)
    engine = TradingEngine(strategy, risk, exchange, portfolio,
                           order_ttl_seconds=cfg.trading.order_ttl_seconds,
                           run_id=f"paper{int(time.time())}")

    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    ws_task = asyncio.create_task(ws.run())
    deadline = time.time() + minutes * 60 if minutes else None
    kill_file = Path(cfg.trading.kill_switch_file)
    last_status = 0.0
    log.info("paper_trading_started", extra={"tokens": len(labels), "cash": portfolio.cash,
                                             "strategy": strategy.name})
    try:
        while not stop.is_set():
            if deadline and time.time() >= deadline:
                break
            if kill_file.exists():
                risk.trip(f"kill file '{kill_file}' present")
            try:
                token = await asyncio.wait_for(queue.get(), timeout=cfg.trading.loop_interval_seconds)
                pending.discard(token)
                tokens = [token]
            except asyncio.TimeoutError:
                tokens = list(labels)   # periodic re-evaluation: TTLs, staleness, P&L
            for token in tokens:
                if (book := store.get(token)) is not None:
                    # copy: the store mutates books in place, the paper exchange needs snapshots
                    await engine.on_book(clone_book(book), time.time())
            if time.time() - last_status > 30:
                last_status = time.time()
                _log_status(engine, handler, ws)
    finally:
        ws.stop()
        await engine.cancel_all(time.time())
        ws_task.cancel()
        await asyncio.gather(ws_task, return_exceptions=True)
        await gamma.aclose()
        await rest.aclose()

    summary = engine.status() | {"feed": dict(handler.stats), "ws_reconnects": ws.reconnects,
                                 "markets": labels}
    out = Path("reports") / f"paper_session_{int(time.time())}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    log.info("paper_trading_stopped", extra={"report": str(out)})
    return summary


def _log_status(engine: TradingEngine, handler: MarketFeedHandler, ws: MarketWebSocket) -> None:
    st = engine.status()
    pf = st["portfolio"]
    log.info("status", extra={"equity": pf["equity"], "cash": pf["cash"],
                              "realized": pf["realized_pnl"], "unrealized": pf["unrealized_pnl"],
                              "open_orders": st["open_orders"], "fills": st["stats"]["fills"],
                              "risk_rejects": st["stats"]["risk_rejected"], "halted": st["halted"],
                              "ws_msgs": sum(handler.stats.values()), "ws_reconnects": ws.reconnects})
