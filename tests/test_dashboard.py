"""Dashboard API: state snapshot, live event capture from logs, kill switch and resume."""
import asyncio
import logging
import random

from aiohttp.test_utils import TestClient, TestServer

from pmbot.config import RiskLimits
from pmbot.engine import TradingEngine
from pmbot.execution.paper import PaperExchange
from pmbot.models import Side, Signal
from pmbot.portfolio import Portfolio
from pmbot.risk.manager import RiskManager
from pmbot.ui.server import build_app
from pmbot.ui.state import Dashboard

from conftest import NOW, make_book
from test_engine import Scripted, _no_sleep


def test_dashboard_state_events_and_controls():
    async def main():
        logging.disable(logging.NOTSET)          # conftest silences logs; the dashboard reads them
        root = logging.getLogger()
        old_level, root.level = root.level, logging.INFO
        try:
            eng = TradingEngine(Scripted([Signal("T1", Side.BUY, 0.51, 10)]), RiskManager(RiskLimits()),
                                PaperExchange(rng=random.Random(0)), Portfolio(cash=1000),
                                sleep=_no_sleep, run_id="t")
            dash = Dashboard(eng, {"T1": "Test market?"}, RiskLimits(), "TEST")
            dash.attach()
            await eng.on_book(make_book(), NOW)
            dash.sample()

            async with TestClient(TestServer(build_app(dash))) as client:
                html = await (await client.get("/")).text()
                assert "pmbot" in html
                state = await (await client.get("/api/state")).json()
                assert state["kpis"]["fills"] == 1
                assert state["markets"][0]["position"] == 10
                kinds = [e["kind"] for e in state["events"]]
                assert {"signal", "order", "fill"} <= set(kinds)
                assert state["events"][0]["market"] == "Test market?"

                await client.post("/api/kill")
                assert eng.risk.halted
                state = await (await client.get("/api/state")).json()
                assert state["halted"] and "dashboard" in state["halt_reason"]

                await client.post("/api/resume")
                assert not eng.risk.halted
            dash.detach()
        finally:
            root.level = old_level
            logging.disable(logging.CRITICAL)

    asyncio.run(main())
