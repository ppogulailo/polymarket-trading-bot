"""Integration test of the live paper-trading path against local fakes:
mocked Gamma + CLOB REST (httpx.MockTransport) and a real local WebSocket server
that speaks Polymarket's market-channel protocol (book, price_change, PING/PONG)
and drops the connection once to exercise reconnects.
"""
import asyncio
import json

import httpx
import websockets

from pmbot.app import run_paper
from pmbot.config import Config
from pmbot.data.clients import ClobRestClient, GammaClient

TOKEN = "111"
GAMMA = [{"conditionId": "0xabc", "question": "Test market?", "slug": "t", "outcomes": "[\"Yes\",\"No\"]",
          "clobTokenIds": f"[\"{TOKEN}\",\"222\"]", "liquidityNum": 5000, "volumeNum": 1,
          "active": True, "closed": False, "acceptingOrders": True,
          "volume24hr": 1000, "bestBid": 0.49, "bestAsk": 0.51}]


def book(bid, ask):
    return {"event_type": "book", "asset_id": TOKEN, "market": "0xabc", "tick_size": "0.01",
            "min_order_size": "5",
            "bids": [{"price": f"{bid - i / 100:.2f}", "size": "200"} for i in range(5)],
            "asks": [{"price": f"{ask + i / 100:.2f}", "size": "200"} for i in range(5)]}


def mock_transport(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/markets":
        return httpx.Response(200, json=GAMMA)
    if request.url.path == "/book":
        return httpx.Response(200, json=book(0.49, 0.51))
    return httpx.Response(404)


def test_paper_pipeline_end_to_end(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    connections = []

    async def server(ws):
        connections.append(ws)
        sub = json.loads(await ws.recv())
        assert sub == {"assets_ids": [TOKEN], "type": "market"}
        await ws.send(json.dumps([book(0.49, 0.51)]))
        if len(connections) == 1:
            await ws.close()              # force one reconnect
            return
        # walk the price down then back up so the example strategy trades
        mids = [0.50] * 25 + [0.47, 0.45, 0.43, 0.42] + [0.47, 0.50, 0.52] * 4
        for mid in mids:
            await ws.send(json.dumps(book(round(mid - 0.01, 2), round(mid + 0.01, 2))))
            await asyncio.sleep(0.02)
        async for msg in ws:              # answer heartbeats until the client goes away
            if msg == "PING":
                await ws.send("PONG")

    async def main():
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            cfg = Config()
            cfg.log_file = None
            cfg.api.ws_url = f"ws://127.0.0.1:{port}"
            cfg.trading.auto_discover_markets = 1
            cfg.trading.loop_interval_seconds = 0.05
            cfg.strategy.params = {"warmup": 10, "cooldown_seconds": 0.0, "order_size": 20}
            gamma = GammaClient(cfg.api, httpx.AsyncClient(base_url="http://g", transport=httpx.MockTransport(mock_transport)))
            rest = ClobRestClient(cfg.api, httpx.AsyncClient(base_url="http://c", transport=httpx.MockTransport(mock_transport)))
            return await asyncio.wait_for(run_paper(cfg, minutes=0.08, gamma=gamma, rest=rest), timeout=30)

    summary = asyncio.run(main())
    assert summary["ws_reconnects"] >= 1
    assert summary["feed"]["book"] > 10
    assert summary["stats"]["fills"] >= 1, summary
    assert summary["open_orders"] == 0           # everything cancelled on shutdown
    assert list((tmp_path / "reports").glob("paper_session_*.json"))
