"""Tiny local web server for the dashboard. Runs inside the bot's own event loop.

Binds to 127.0.0.1 by default: the control endpoints (kill switch) must not be
exposed to a network without authentication.
"""
from __future__ import annotations

import logging
from importlib import resources

from aiohttp import web

from pmbot.ui.state import Dashboard

log = logging.getLogger(__name__)


def build_app(dash: Dashboard) -> web.Application:
    html = resources.files("pmbot.ui").joinpath("static/index.html").read_text(encoding="utf-8")
    holder = {"dash": dash}  # swappable, e.g. when a replay moves to the next scenario

    async def index(_: web.Request) -> web.Response:
        return web.Response(text=html, content_type="text/html")

    async def state(_: web.Request) -> web.Response:
        return web.json_response(holder["dash"].state())

    async def kill(_: web.Request) -> web.Response:
        holder["dash"].engine.risk.trip("manual kill switch (dashboard)")
        return web.json_response({"halted": True})

    async def resume(_: web.Request) -> web.Response:
        holder["dash"].engine.resume()
        return web.json_response({"halted": holder["dash"].engine.risk.halted})

    app = web.Application()
    app["dash_swap"] = lambda new: holder.__setitem__("dash", new)
    app.router.add_get("/", index)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/kill", kill)
    app.router.add_post("/api/resume", resume)
    return app


async def start_dashboard(dash: Dashboard, host: str = "127.0.0.1", port: int = 8050) -> web.AppRunner:
    runner = web.AppRunner(build_app(dash), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    url = f"http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}"
    log.info("dashboard_ready", extra={"url": url})
    print(f"\n  Dashboard: {url}\n", flush=True)
    return runner
