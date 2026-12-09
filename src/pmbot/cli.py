"""Command line entry point: `pmbot <command>`."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from pmbot.config import load_config
from pmbot.logging_setup import setup_logging


def _cmd_markets(args, cfg) -> int:
    from pmbot.data.clients import GammaClient

    async def go():
        gamma = GammaClient(cfg.api)
        try:
            markets = await gamma.list_markets(limit=max(args.limit * 3, 30))
        finally:
            await gamma.aclose()
        print(f"{'liquidity':>12}  {'volume':>14}  question / token ids")
        for m in markets[: args.limit]:
            print(f"{m.liquidity:>12,.0f}  {m.volume:>14,.0f}  {m.question[:70]}")
            for outcome, token in zip(m.outcomes, m.token_ids):
                print(f"{'':>30}{outcome:>6}: {token}")
    asyncio.run(go())
    return 0


def _cmd_book(args, cfg) -> int:
    from pmbot.data.clients import ClobRestClient

    async def go():
        rest = ClobRestClient(cfg.api)
        try:
            book = await rest.get_book(args.token_id)
        finally:
            await rest.aclose()
        print(f"token {book.token_id}  tick {book.tick_size}  min size {book.min_order_size}")
        print(f"{'BID size':>10} {'price':>6} | {'price':<6} {'ASK size':<10}")
        for i in range(args.depth):
            b = book.bids[i] if i < len(book.bids) else None
            a = book.asks[i] if i < len(book.asks) else None
            print(f"{(f'{b.size:,.1f}' if b else ''):>10} {(f'{b.price:.3f}' if b else ''):>6} | "
                  f"{(f'{a.price:.3f}' if a else ''):<6} {(f'{a.size:,.1f}' if a else ''):<10}")
        if book.mid is not None:
            print(f"mid {book.mid:.4f}  spread {book.spread:.4f}")
    asyncio.run(go())
    return 0


def _open_browser(port: int) -> None:
    import threading
    import webbrowser
    threading.Timer(1.5, lambda: webbrowser.open(f"http://localhost:{port}")).start()


def _cmd_paper(args, cfg) -> int:
    from pmbot.app import run_paper
    if args.tokens:
        cfg.trading.token_ids = args.tokens
    port = None if args.no_ui else args.port
    if port and not args.no_browser:
        _open_browser(port)
    asyncio.run(run_paper(cfg, minutes=args.minutes, ui_port=port, ui_host=args.host))
    return 0


def _cmd_replay(args, cfg) -> int:
    from pmbot.ui.replay import run_replay
    for h in logging.getLogger().handlers:   # dashboard shows the events; keep the console quiet
        h.setLevel(logging.WARNING)
    if not args.no_browser:
        _open_browser(args.port)
    asyncio.run(run_replay(cfg, args.scenario, args.seed, args.speed, args.host, args.port, args.loop))
    return 0


def _cmd_simulate(args, cfg) -> int:
    from pmbot.sim.runner import run_all, write_report
    from pmbot.sim.synthetic import SCENARIOS

    logging.getLogger().setLevel(logging.ERROR)  # keep the console readable; results go to the report
    names = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    results = run_all(args.seed, cfg, names)
    md, js = write_report(results, args.out)

    print(f"\nSimulation seed={args.seed}\n")
    print(f"{'scenario':<16}{'fills':>6}{'orders':>8}{'rejects':>9}{'retries':>9}{'pnl':>9}"
          f"{'kill':>6}  {'invariants':<12}fingerprint")
    for r in results:
        ok = sum(i.passed for i in r.invariants)
        print(f"{r.scenario:<16}{r.fills:>6}{r.orders_accepted:>8}{r.risk_rejected:>9}"
              f"{r.exchange_retries:>9}{r.pnl:>+9.2f}{('yes' if r.kill_switch else 'no'):>6}  "
              f"{('PASS' if r.all_passed else 'FAIL') + f' {ok}/{len(r.invariants)}':<12}{r.fingerprint}")
    print(f"\nReport: {md}\nData:   {js}")
    return 0 if all(r.all_passed for r in results) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pmbot", description="Polymarket CLOB trading framework")
    parser.add_argument("--config", help="path to YAML config (default: $PMBOT_CONFIG)")
    parser.add_argument("--json-logs", action="store_true", help="JSON logs on the console too")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("markets", help="list the most liquid active markets and their token IDs")
    p.add_argument("--limit", type=int, default=10)

    p = sub.add_parser("book", help="print the live order book for a token")
    p.add_argument("token_id")
    p.add_argument("--depth", type=int, default=5)

    p = sub.add_parser("paper", help="paper trade on live Polymarket data (no real orders)")
    p.add_argument("--minutes", type=float, help="stop after N minutes (default: run until Ctrl+C)")
    p.add_argument("--tokens", nargs="*", help="token IDs to trade (default: auto-discover)")
    p.add_argument("--port", type=int, default=8050, help="dashboard port (default 8050)")
    p.add_argument("--host", default="127.0.0.1", help="dashboard bind address (default localhost only)")
    p.add_argument("--no-ui", action="store_true", help="run without the web dashboard")
    p.add_argument("--no-browser", action="store_true", help="do not open the browser automatically")

    p = sub.add_parser("replay", help="watch a stress scenario play out live in the dashboard")
    p.add_argument("--scenario", default="crash", help="scenario name or 'all' (default: crash)")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--speed", type=float, default=8.0, help="simulation steps per second")
    p.add_argument("--loop", action="store_true", help="repeat forever")
    p.add_argument("--port", type=int, default=8050)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--no-browser", action="store_true")

    p = sub.add_parser("simulate", help="run seeded stress scenarios and write a report")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--scenario", default="all")
    p.add_argument("--out", default="reports")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    setup_logging(cfg.log_level, cfg.log_file, console_json=args.json_logs)
    handlers = {"markets": _cmd_markets, "book": _cmd_book, "paper": _cmd_paper,
                "simulate": _cmd_simulate, "replay": _cmd_replay}
    return handlers[args.cmd](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
