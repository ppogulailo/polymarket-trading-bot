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
    # Most actively traded markets whose price is not near-resolved and whose book is tight:
    # that is where a strategy can actually trade (long shots at 0.01 cannot be bought by the
    # risk rules and barely move).
    markets = await gamma.list_markets(limit=100, order="volume24hr")
    lo, hi = cfg.risk.min_price + 0.08, cfg.risk.max_price - 0.08
    chosen = [m for m in markets
              if m.mid is not None and lo <= m.mid <= hi and (m.best_ask - m.best_bid) <= 0.03]
    chosen = chosen[: cfg.trading.auto_discover_markets]
    if not chosen:
        raise RuntimeError("No active markets with a tight book in a tradable price range found")
    # Trade the first outcome (usually "Yes") of each market.
    return {m.token_ids[0]: f"{m.question[:60]} [{m.outcomes[0] if m.outcomes else '?'}]" for m in chosen}


async def run_paper(cfg: Config, minutes: float | None = None,
                    gamma: GammaClient | None = None, rest: ClobRestClient | None = None,
                    stop: asyncio.Event | None = None, ui_port: int | None = None,
                    ui_host: str = "127.0.0.1") -> dict:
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

    handler = MarketFeedHandler(store, on_update, tracked=set(labels))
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

    dash = ui_runner = None
    if ui_port:
        from pmbot.ui.server import start_dashboard
        from pmbot.ui.state import Dashboard

        def feed_state() -> dict:
            msgs = sum(v for k, v in handler.stats.items() if k in ("book", "price_change", "last_trade_price"))
            live = ws.connected.is_set()
            return {"connected": live, "reconnects": ws.reconnects, "desync": handler.stats["desync"],
                    "label": f"Polymarket WS {'live' if live else 'DOWN'} · {msgs} updates"
                             + (f" · {ws.reconnects} reconnects" if ws.reconnects else "")}

        dash = Dashboard(engine, labels, cfg.risk, "PAPER · LIVE POLYMARKET DATA", feed_state)
        dash.attach()
        ui_runner = await start_dashboard(dash, ui_host, ui_port)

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
            for token in list(handler.needs_resync):     # self-heal a desynced local book
                handler.needs_resync.discard(token)
                try:
                    store.apply_snapshot(await rest.get_book(token))
                    log.warning("book_resynced", extra={"token_id": token[:12]})
                except Exception as exc:  # noqa: BLE001 - keep trading loop alive
                    handler.needs_resync.add(token)
                    log.error("book_resync_failed", extra={"token_id": token[:12], "error": repr(exc)})
            for token in tokens:
                if (book := store.get(token)) is not None:
                    # copy: the store mutates books in place, the paper exchange needs snapshots
                    await engine.on_book(clone_book(book), time.time())
            if dash is not None and (not dash.equity or time.time() - dash.equity[-1][0] >= 1):
                dash.sample()
            if time.time() - last_status > 30:
                last_status = time.time()
                _log_status(engine, handler, ws)
                for token, label in labels.items():
                    if (b := store.get(token)) is not None and b.mid is not None:
                        log.info("market", extra={"market": label[:45], "bid": b.best_bid, "ask": b.best_ask,
                                                  "mid": round(b.mid, 4), "position": portfolio.qty(token)})
    finally:
        ws.stop()
        await engine.cancel_all(time.time())
        ws_task.cancel()
        await asyncio.gather(ws_task, return_exceptions=True)
        await gamma.aclose()
        await rest.aclose()
        if ui_runner is not None:
            dash.detach()
            await ui_runner.cleanup()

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
